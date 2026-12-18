# Ainara AI Companion Framework Project
# Copyright (C) 2025 Rubén Gómez - khromalabs.org
#
# This file is dual-licensed under:
# 1. GNU Lesser General Public License v3.0 (LGPL-3.0)
#    (See the included LICENSE_LGPL3.txt file or look into
#    <https://www.gnu.org/licenses/lgpl-3.0.html for details)
# 2. Commercial license
#    (Contact: rgomez@khromalabs.org for licensing options)
#
# You may use, distribute and modify this code under the terms of either license.
# This notice must be preserved in all copies or substantial portions of the code.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU
# Lesser General Public License for more details.

"""Deep Recall: deliberative memory investigation for past-event turns.

GREEN provides the reflexive tier: instant, cheap, lossy retrieval that
covers most turns. When the conversation reaches into past events, the
reflex tier routinely returns cherry-picked fragments — and the model
fills the gaps collaboratively, i.e. confabulates. Deep Recall is the
deliberative tier: a bounded, tool-using investigation loop over the two
local corpora (GREEN memories + conversation logs) that returns a
cited digest, so the model words the full picture instead of guessing.

Design notes:
- The conversation model triggers Deep Recall through the ordinary
  ORAKLE channel: it is exposed as a core skill (orakle/skills/memory/
  deep_recall.py) over the PyBridge REST surface, so the existing tag
  contract, selection flow, skill_intention sentence and loading pill
  all apply. No dedicated tag, no pre-turn probe: zero added latency
  on turns that don't need recall.
- The loop is a bespoke mini ReAct here, not the Bureau Agent path: the
  corpus objects live in this process, and the offload-digestion
  transport (Bureau over HTTP) cannot reach them.
- The investigation tools are internal Python callables, deliberately
  OUTSIDE the Orakle skill system: they must never become routing
  candidates (core-bloat doctrine) and only make sense inside a recall
  loop.
- Text-marker protocol (<tool>/<final>) instead of native function
  calling: local/Ollama backends must work identically.
- Fail to silence: every failure path returns None and the turn simply
  proceeds on the reflex tier. Recall is an enhancement, never a gate.
"""

import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Union

from ainara.framework.config import config
from ainara.framework.storage.time_bounds import resolve_date_bound
from ainara.framework.template_manager import TemplateManager

logger = logging.getLogger(__name__)

# --- Tuning constants ---------------------------------------------------
# Expert knobs live in code on purpose (zero user-facing config); the
# single config override is deep_recall.max_turns (0 = disable).
# Sized for the compound case (declared compound scope): ~2 investigation
# turns per recalled topic plus synthesis. The budget guard makes the
# final turn force synthesis, so an unused surplus costs nothing.
DEFAULT_MAX_TURNS = 8
SEARCH_LIMIT = 8

# Windowed memory retrieval (search_memories with start/end): top_k
# follows GREEN's context-window tiers, with a hard ceiling regardless
# of how large the model window is (a 1M-context model still gets 20:
# long observation lists are expensive in latency and cost, and the
# digest only needs the salient facts). The result is also clamped to
# the window's density: a sparse period returns all its memories.
MEMORY_TOP_K_TIERS = ((4096, 6), (8000, 10), (32768, 15), (None, 20))
MEMORY_CLIP_UNWINDOWED = 600
MEMORY_CLIP_WINDOWED = 180

# Chronological log browsing (browse_logs): coverage instrument for
# periods memories do not cover, and verification depth for claims.
LOGS_WINDOW_LIMIT = 25
LOGS_WINDOW_MAX_LIMIT = 40
LOGS_CLIP = 180
MAX_OBS_CHARS = 6000
DIGEST_MAX_CHARS = 8000
MAX_TOPICS = 60
LOG_HIT_CLIP = 400
# Thin-hit floor for the mechanical hint: a windowed search returning
# fewer hits than this is reported as thin (framework-computed data,
# recall-retrieval-lexical-gap proposal C).
THIN_HITS_THRESHOLD = 3
# Date anchoring: memories carry their last-updated dates; the
# conversations that generated them cluster around those dates. The
# suggested log window (min/max hit dates +- this many days) scopes
# search_logs calls so a precise timeframe replaces an unbounded scan.
RECALL_WINDOW_DAYS = 90
# Evidence budget: total chars of tool observation accepted per
# attempt, across all tools. Bounds the attempt's cost by construction
# — the resource that actually exploded in production (broad queries
# over wide windows) is capped mechanically, not left to the model's
# pacing discipline. When it trips, further tool calls are refused and
# the model is told to synthesize from what it has.
MAX_EVIDENCE_CHARS = 24000
# Resent-transcript trim: only the last K tool observations stay in
# full; older ones collapse to their header line (citation handles
# stay valid — they live in the attempt registry). Bounds the
# O(breadth x turns) resend growth.
EVIDENCE_LEDGER_KEEP = 3

_TOOL_RE = re.compile(r"<tool>\s*(\{.*?\})\s*</tool>", re.DOTALL)
_FINAL_RE = re.compile(r"<final>(.*)</final>", re.DOTALL)
# Citations in a digest: [M:<handle> @ <date>] / [L:<handle> @
# <timestamp>] — BOTH kinds carry their source's date after expansion
# (memory hits anchor to their created_at origin date, not
# last_updated: GREEN consolidation bumps the latter and would
# misplace old facts; log excerpts carry their timestamp), so a
# digest that leaves the engine can always place each fact on a
# timeline. With comma-separated lists inside one bracket tolerated
# ([L:4, L:5]).
# Production incident 2026-11-30: gemini-3.8-flash writes citation
# lists; the old per-handle regex ([^\]\s@]+) parsed the trailing
# comma into the handle ("4,") and every valid digest was rejected as
# fabricated, burning the provider. The bracket-content regex plus
# _iter_citation_handles check each listed handle individually.
# Handles are the short per-attempt integers the tools advertise; the
# registry expands them to real ids before the digest leaves the
# engine (the optional @ part is tolerated on input, rewritten on
# expansion).
_CITATION_RE = re.compile(r"\[([ML]):([^\]]+)\]")


def _iter_citation_handles(content: str):
    """Yield the individual handles inside one citation bracket,
    tolerating comma-separated lists ([L:4, L:5]) and an optional
    '@ timestamp' suffix per item."""
    for item in content.split(","):
        item = item.strip()
        if not item:
            continue
        # Tolerated '@ timestamp' suffix goes before any kind prefix
        # split ("7 @ 2026-09-17T09:01:00": the timestamp carries
        # colons).
        item = item.split("@", 1)[0].strip()
        # Subsequent list items repeat the kind prefix ("4, L:5").
        if ":" in item:
            item = item.split(":", 1)[1].strip()
        if item:
            yield item


_NUDGE_NOTE = (
    "[System: your last response did not follow the protocol. Respond"
    " with EITHER <tool>{\"name\": ..., \"args\": {...}}</tool> OR"
    " <final>...digest...</final> — nothing else.]"
)

# Marker-less digest salvage: a heading line "# Digest ..." (the
# template pins the digest's first line to this shape) in a response
# with no tool call means the model intended the final — smaller
# models (gpt-oss on Groq, live probes 2026-12-01) drop the <final>
# wrapper. Citation validation stays the real anti-fabrication gate.
_DIGEST_SHAPE_RE = re.compile(r"^\s*#{1,6}\s*Digest\b", re.MULTILINE)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)

_NUDGE_INVESTIGATE_NOTE = (
    "[System: a digest without investigation is not acceptable. You"
    " have gathered no evidence: call a tool first (search_memories or"
    " search_logs), read the results, and only then produce the digest"
    " — citing exclusively what the tool results returned.]"
)

_NUDGE_CITATION_NOTE = (
    "[System: the digest cites handles that were never returned by any"
    " tool. Cite ONLY the valid handles listed below, verbatim. If the"
    " evidence does not cover the topic, say so in the Known gaps"
    " section instead of writing an uncited digest.]"
)

_NUDGE_SURRENDER_NOTE = (
    "[System: an empty answer without retrieval is not acceptable. You"
    " have not run a single semantic search and the digest cites no"
    " evidence: a topic list is an orientation map, not proof of"
    " non-existence. Call search_memories (and/or search_logs) now with"
    " the key terms — rephrase or translate them if needed — read the"
    " results, and only then produce the digest; if the searches return"
    " nothing, say so under 'Known gaps:'.]"
)

# Persistence rule (recall-retrieval-lexical-gap proposal C/D): every
# search ran but ALL came back empty — the 2026-12-16 'peluquero'
# signature. The mechanical counterpart of the template's persistence
# rule: widen the scope once, reformulate with word variants once.
_NUDGE_PERSISTENCE_NOTE = (
    "[System: every semantic search returned zero hits, and zero hits"
    " is NOT evidence of absence. Before concluding anything: (1)"
    " repeat the same searches WITHOUT start_date/end_date — the"
    " stated timeframe may simply be wrong — and (2) reformulate with"
    " word variants of the key terms (peluquero→peluquería,"
    " singular/plural, synonyms, the exact word the user would have"
    " used). Only then produce the digest, reporting honestly what you"
    " searched and did not find.]"
)


class _Attempt:
    """Per-attempt mechanical state: the citation-handle registry and
    the evidence-budget counter.

    Tools register each evidence hit under a short sequential handle
    ([M:1], [L:2], ...) so the model cites trivially-copyable integers
    instead of transcribing long ids — citation fabrication becomes a
    copy error instead of a recall failure (the dominant production
    rejection). The registry expands handles back to real ids before
    the digest leaves the engine, so the trail and the interpretation
    keep real citations. Also owns the evidence-budget accounting
    (MAX_EVIDENCE_CHARS).
    """

    def __init__(self):
        self._by_handle = {}  # handle str -> (kind, real_id, ts)
        self._counter = 0  # one keyspace: handles are globally unique
        self.evidence_chars = 0

    def register(self, kind: str, real_id, ts=None) -> str:
        """Map a real evidence id to (or return its existing) short
        handle."""
        for handle, (k, rid, _) in self._by_handle.items():
            if k == kind and rid == real_id:
                return handle
        self._counter += 1
        handle = str(self._counter)
        self._by_handle[handle] = (kind, real_id, ts)
        return handle

    def _resolve(self, kind: str, handle: str):
        entry = self._by_handle.get(str(handle))
        return entry if entry and entry[0] == kind else None

    def valid_citations(self, found) -> bool:
        """True when every (kind, handle) pair the digest cites was
        actually registered from a tool result. Comma-separated lists
        inside one bracket are expanded before checking."""
        return all(
            self._resolve(kind, handle)
            for kind, content in found
            for handle in _iter_citation_handles(content)
        )

    def handle_list(self) -> str:
        """All registered handles as mechanical text (for repair
        nudges)."""
        def _sort_key(item):
            handle, (kind, _, _) = item
            try:
                return (kind, int(handle))
            except ValueError:
                return (kind, 0)
        return ", ".join(
            f"{kind}:{handle}"
            for handle, (kind, _, _) in sorted(
                self._by_handle.items(), key=_sort_key
            )
        )

    def expand(self, digest: str) -> str:
        """Rewrite handle citations back to real ids (the digest that
        leaves the engine always carries real citations). A list
        bracket expands into one full citation per item."""
        def _repl(match):
            kind = match.group(1)
            parts = []
            for handle in _iter_citation_handles(match.group(2)):
                entry = self._resolve(kind, handle)
                if not entry:
                    parts.append(f"{kind}:{handle}")
                    continue
                _, real_id, ts = entry
                # Both kinds carry their date when one exists: the
                # digest is the interpretation pass's only view of the
                # past, and an undated fact reads as recent.
                if ts:
                    parts.append(f"[{kind}:{real_id} @ {ts}]")
                else:
                    parts.append(f"[{kind}:{real_id}]")
            return " ".join(parts) if parts else match.group(0)
        return _CITATION_RE.sub(_repl, digest)


class DeepRecallEngine:
    """Bounded investigation loop over GREEN memories + chat logs.

    Runs on the memory-tier LLM (configured for speed over depth —
    ideal for this job) and returns a cited digest, or None on any
    failure (fail to silence).
    """

    def __init__(self, green_memories, chat_memory):
        self.green_memories = green_memories
        self.chat_memory = chat_memory
        self.template_manager = TemplateManager()

    # -- public API ------------------------------------------------------

    def run(
        self,
        query: str,
        history_tail: Optional[List[Dict]] = None,
        timeframe: Union[str, List[str], None] = None,
    ) -> Optional[Dict[str, Any]]:
        """Investigate the corpora for `query` and return
        {"success": True, "digest": str, "turns": int} or None.

        Runs the loop against the memory-tier provider chain in
        failover order (GREEN's _run_with_memory_llm policy): a
        provider that errors or yields no digest hands the whole
        investigation to the next one; the default LLM is the final
        fallback. All exhausted -> None (fail to silence).

        Empty-answer surrenders (a final digest citing nothing, after
        zero semantic retrievals — the model gave up without looking)
        are guarded in-loop first: the provider is nudged to actually
        search (shared 3-strike counter; persistent refusal aborts the
        provider). A surrender that cannot be nudged (evidence budget
        exhausted, no synthesis turn left) is flagged and fails over to
        the next provider, once: a second provider that surrenders too
        has its answer accepted instead of burning the whole chain on
        a genuinely empty topic.

        `timeframe` is the user-stated period(s) extracted by the
        selection LLM (e.g. 'a few days ago', or a list like
        ['last week', 'in March'] for compound requests); each entry
        reaches the loop as a mechanical goal line and is resolved
        against the current date to scope log searches.
        """
        max_turns = self._max_turns()
        if max_turns == 0:
            return None
        timeframes: List[str] = []
        if isinstance(timeframe, str):
            timeframes = [timeframe]
        elif timeframe:
            timeframes = [
                t.strip() for t in timeframe
                if isinstance(t, str) and t.strip()
            ]
        try:
            chain = self.green_memories.get_memory_llm_chain()
        except Exception:
            logger.exception("DEEP_RECALL: could not resolve LLM chain")
            return None
        second_opinion = False
        last_surrender: Optional[Dict[str, Any]] = None
        for llm, reasoning_effort in chain:
            try:
                result = self._run_loop(
                    query, history_tail, max_turns, llm, reasoning_effort,
                    timeframes,
                )
            except Exception:
                logger.exception(
                    "DEEP_RECALL: memory-tier provider failed; trying"
                    " next in chain"
                )
                continue
            if result:
                if result.pop("_surrender", False):
                    last_surrender = result
                    if not second_opinion:
                        second_opinion = True
                        logger.warning(
                            "DEEP_RECALL: provider surrendered without"
                            " retrieval; retrying with the next provider"
                            " for a second opinion."
                        )
                        continue
                    logger.warning(
                        "DEEP_RECALL: second provider also surrendered;"
                        " accepting the empty answer."
                    )
                    return result
                return result
            logger.warning(
                "DEEP_RECALL: memory-tier provider produced no digest;"
                " trying next in chain"
            )
        if last_surrender:
            # Chain exhausted but an earlier provider surrendered:
            # return that "checked, nothing found" answer rather than
            # dropping the outcome entirely (fail to silence applies
            # to framework speech, not to a mechanical retrieval
            # result).
            return last_surrender
        logger.warning(
            "DEEP_RECALL: all memory-tier providers exhausted"
            " without a digest."
        )
        return None

    # -- internals -------------------------------------------------------

    def _max_turns(self) -> int:
        try:
            return int(config.get("deep_recall.max_turns", DEFAULT_MAX_TURNS))
        except (TypeError, ValueError):
            return DEFAULT_MAX_TURNS

    def _run_loop(
        self,
        query: str,
        history_tail: Optional[List[Dict]],
        max_turns: int,
        llm,
        reasoning_effort: Optional[str],
        timeframes: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        system_prompt = self.template_manager.render(
            "framework.deep_recall.investigator_system",
            {"digest_max_chars": DIGEST_MAX_CHARS},
        )
        goal_parts = [
            "Investigate everything the user and you have ever said or"
            " experienced about the following topic, then produce the"
            " cited digest described in your instructions.",
            "",
            f"TOPIC: {query}",
        ]
        if history_tail:
            tail = [
                f"{m.get('role')}: {_clip(m.get('content'), 300)}"
                for m in history_tail[-6:]
                if m.get("role") in ("user", "assistant")
            ]
            if tail:
                goal_parts += ["", "RECENT CONVERSATION (for reference):"]
                goal_parts += tail
        if timeframes:
            goal_parts += [
                "",
                "TIMEFRAME(S): the events are expected around: "
                + "; ".join(timeframes) + ".",
                "Resolve these against today's date and scope search_logs"
                " with start_date/end_date accordingly.",
            ]
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": "\n".join(goal_parts)},
        ]

        nudges = 0
        tool_calls = {"search_memories": 0, "search_logs": 0,
                      "list_topics": 0, "window_overview": 0,
                      "browse_logs": 0}
        # Mechanical retrieval tally (persistence rule, proposal C/D):
        # total hits returned by the semantic tools across the attempt.
        # All-zero semantic output is the signature of the 2026-12-16
        # 'peluquero' miss — the surrender guardrail below treats it
        # like no retrieval at all and nudges once, mechanically.
        retrieval = {"memories": 0, "logs": 0}
        attempt = _Attempt()
        tool_msg_indices: List[int] = []
        evidence_exhausted = False
        # Note for the one grace repair turn (see below): a digest
        # synthesized at the budget boundary and rejected must not die
        # with the loop — production incident 2026-11-25 lost seven
        # providers exactly there.
        pending_repair: Optional[str] = None
        provider_name = "?"
        provider_conf = getattr(llm, "provider", None)
        if isinstance(provider_conf, dict):
            provider_name = provider_conf.get("model", "?")
        # Context window of the investigating provider: drives adaptive
        # top_k for date-scoped memory retrieval (GREEN's tiers).
        self._context_window = 4096
        get_ctx = getattr(llm, "get_context_window", None)
        if callable(get_ctx):
            try:
                self._context_window = get_ctx() or 4096
            except Exception:
                pass
        logger.info(
            "DEEP_RECALL: investigation on %s (reasoning_effort=%s,"
            " context_window=%s)",
            provider_name, reasoning_effort, self._context_window,
        )
        for turn in range(max_turns):
            if turn == max_turns - 2 and any(tool_calls.values()):
                # Budget guard fires one turn BEFORE the end: the
                # synthesis needs its own turn, and a final rejected at
                # the boundary gets the last turn as a grace repair
                # (see pending_repair below). Firing on the very last
                # turn made every rejection unrecoverable.
                messages.append({
                    "role": "user",
                    "content": (
                        "BUDGET NOTE: your next turn is your final"
                        " turn. Do not call more tools after it: emit"
                        " <final> now or on your next turn with the"
                        " best digest the evidence you gathered"
                        " supports, listing what is still missing under"
                        " 'Known gaps:'."
                    ),
                })
            response = llm.chat(
                chat_history=messages,
                stream=False,
                reasoning_effort=reasoning_effort,
            )
            text = (response or "").strip()
            if not text:
                # An empty response is a protocol failure, not a hard
                # abort: with a single-provider chain an instant abort
                # kills the whole recall (groq/gpt-oss returns these
                # sporadically when the analysis channel eats the
                # turn). Bounded by the shared 3-strike counter.
                nudges += 1
                if nudges > 2:
                    logger.warning(
                        "DEEP_RECALL: repeated empty responses;"
                        " aborting."
                    )
                    return None
                logger.warning("DEEP_RECALL: empty LLM response; nudging.")
                messages.append({"role": "user", "content": _NUDGE_NOTE})
                continue
            logger.info(
                "DEEP_RECALL turn %d/%d response: %s",
                turn + 1, max_turns, _clip(text, 200),
            )
            messages.append({"role": "assistant", "content": text})

            digest = None
            # Tool calls take priority over a final marker: the
            # protocol is either/or, and a response carrying both
            # (2026-12-05 incident: gpt-oss wrapped a premature digest
            # around two search_logs calls) means the model still had
            # investigation to do. Executing the requested tools first
            # lets the anti-fabrication nudge offer REAL handles;
            # swallowing the calls forces a fabricated-citation
            # rejection with nothing registered.
            has_tool_call = _TOOL_RE.search(text) is not None
            final_m = None if has_tool_call else _FINAL_RE.search(text)
            if final_m:
                digest = final_m.group(1).strip()
            elif text.startswith("<final>"):
                # Unclosed marker: the intent is unambiguous, and a
                # production incident lost whole providers to the
                # missing closing tag. Salvage mechanically instead of
                # spending a nudge on tag punctuation.
                digest = text[len("<final>"):].strip()
            elif (
                not has_tool_call
                and _DIGEST_SHAPE_RE.search(text)
            ):
                # Marker-less digest: the intent is unambiguous and
                # the citation validator below stays the real gate.
                # Salvage mechanically instead of burning nudges on
                # punctuation.
                digest = text.strip()
            if digest is not None:
                # Mechanical evidence contract: the model words the
                # truth, it never writes without it.
                if not any(tool_calls.values()):
                    # Ungrounded digest: no investigation happened.
                    # Reject and demand evidence (fail over to the next
                    # chain provider if the model keeps refusing).
                    nudges += 1
                    if nudges > 2:
                        logger.warning(
                            "DEEP_RECALL: digest without investigation"
                            " rejected repeatedly; aborting this"
                            " provider."
                        )
                        return None
                    logger.warning(
                        "DEEP_RECALL: rejected ungrounded digest (no"
                        " tool calls); nudging to investigate."
                    )
                    messages.append({
                        "role": "user",
                        "content": _NUDGE_INVESTIGATE_NOTE,
                    })
                    continue
                found = _CITATION_RE.findall(digest)
                if found and not attempt.valid_citations(found):
                    # Fabricated citation: a handle the tools never
                    # registered. Same doctrine as
                    # _scrub_forged_results. The repair nudge carries
                    # the valid handles: the fix is a mechanical copy
                    # task, not a recall task.
                    nudges += 1
                    if nudges > 2:
                        logger.warning(
                            "DEEP_RECALL: fabricated citations rejected"
                            " repeatedly; aborting this provider."
                        )
                        return None
                    pending_repair = (
                        _NUDGE_CITATION_NOTE
                        + f" Valid citation handles:"
                        f" {attempt.handle_list()}."
                    )
                    logger.warning(
                        "DEEP_RECALL: rejected digest citing handles"
                        " never returned by tools; nudging."
                    )
                    messages.append({
                        "role": "user",
                        "content": pending_repair,
                    })
                    continue
                if len(digest) > DIGEST_MAX_CHARS:
                    logger.warning(
                        "DEEP_RECALL: digest (%d chars) exceeds bound"
                        " (%d); failing closed.",
                        len(digest), DIGEST_MAX_CHARS,
                    )
                    return None
                # Empty-answer guardrail: a digest that found nothing
                # must cite nothing, but it must also come AFTER real
                # retrieval. Zero citations plus zero semantic output
                # (orientation tools like list_topics do not count) is
                # the mechanical signature of a model that concluded
                # non-existence without looking, or after every search
                # came back empty (production incidents 2026-12-16: one
                # list_topics call then "unable to retrieve any
                # memories"; and the 1+1-call surrender where both
                # searches ran inside an over-tight window — the
                # 'peluquero' case). First line of defense: nudge THIS
                # provider — with the persistence instruction when
                # searches ran but returned nothing (widen scope once,
                # reformulate with word variants once), with the
                # investigate instruction when nothing was searched at
                # all. Second line: when a nudge cannot fit (evidence
                # budget exhausted, or no synthesis turn left) flag the
                # result for run()'s provider failover instead.
                if (
                    not found
                    and retrieval["memories"] == 0
                    and retrieval["logs"] == 0
                    and tool_calls["browse_logs"] == 0
                ):
                    nudges += 1
                    if nudges > 2:
                        logger.warning(
                            "DEEP_RECALL: empty-answer surrender"
                            " persists after guardrail; aborting this"
                            " provider."
                        )
                        return None
                    if not evidence_exhausted and turn < max_turns - 2:
                        searched = (
                            tool_calls["search_memories"]
                            or tool_calls["search_logs"]
                        )
                        note = (
                            _NUDGE_PERSISTENCE_NOTE if searched
                            else _NUDGE_SURRENDER_NOTE
                        )
                        logger.warning(
                            "DEEP_RECALL: rejected empty-answer digest"
                            " (%s); nudging.",
                            "all searches empty" if searched
                            else "no semantic retrieval",
                        )
                        messages.append({"role": "user", "content": note})
                        continue
                    logger.warning(
                        "DEEP_RECALL: empty-answer digest without any"
                        " semantic retrieval cannot be nudged here;"
                        " flagging for provider failover."
                    )
                    return {
                        "success": True,
                        "digest": attempt.expand(digest),
                        "turns": turn + 1,
                        "_surrender": True,
                    }
                logger.info(
                    "DEEP_RECALL: digest ready in %d turns, tool calls:"
                    " %s", turn + 1, tool_calls,
                )
                # Expand handles to real ids: the digest that leaves
                # the engine always carries real citations (the trail
                # and the interpretation never see handles). The
                # internal _surrender marker is consumed by run() and
                # never leaves the engine.
                return {"success": True, "digest": attempt.expand(digest),
                        "turns": turn + 1}

            # Faithful execution, not salvage: a response may batch
            # several <tool> calls (the atomic-split strategy — one
            # search per fact). Execute ALL of them, in order, each
            # with its own TOOL RESULT message. Keeping only the last
            # call silently discarded real searches (2026-12-10:
            # a batched search_memories was lost while the preceding
            # window_overview executed), and forced the split strategy
            # to cost one turn per element. All calls still pass the
            # same budget gates; malformed JSON per call degrades to
            # the unknown-tool error observation, as before.
            call_payloads = [m.group(1) for m in _TOOL_RE.finditer(text)]
            if not call_payloads:
                salvaged = _bare_tool_json(text)
                if salvaged is not None:
                    call_payloads = [salvaged]
            if not call_payloads:
                nudges += 1
                if nudges > 2:
                    logger.warning(
                        "DEEP_RECALL: protocol not followed after"
                        " nudges; aborting."
                    )
                    return None
                messages.append({"role": "user", "content": _NUDGE_NOTE})
                continue

            for call_payload in call_payloads:
                try:
                    call = json.loads(call_payload)
                    name = call.get("name")
                    args = call.get("args") or {}
                    if not isinstance(args, dict):
                        args = {}
                except json.JSONDecodeError:
                    name, args = None, {}
                observation = self._execute_tool(
                    name, args, tool_calls, attempt, retrieval,
                    budget_exhausted=evidence_exhausted,
                )
                evidence = _clip(observation, MAX_OBS_CHARS)
                attempt.evidence_chars += len(evidence)
                messages.append({
                    "role": "user",
                    "content": "TOOL RESULT:\n" + evidence,
                })
                tool_msg_indices.append(len(messages) - 1)
                # Ledger trim: older evidence collapses to its header
                # line so the resent transcript stays O(evidence
                # budget), not O(breadth x turns). Citation handles
                # remain valid — they live in the attempt registry,
                # not in the messages.
                while len(tool_msg_indices) > EVIDENCE_LEDGER_KEEP:
                    idx = tool_msg_indices.pop(0)
                    messages[idx]["content"] = (
                        messages[idx]["content"].split("\n", 1)[0]
                        + "\n[…collapsed to bound context; evidence"
                        " gathered here remains cited and valid:"
                        f" {attempt.handle_list()}]"
                    )
            evidence_exhausted = (
                attempt.evidence_chars >= MAX_EVIDENCE_CHARS
            )

        # Grace repair turn (once, bounded): a digest synthesized at
        # the budget boundary and rejected for citation handles or
        # missing markers used to be unrecoverable — the loop ended
        # right after the rejection. One extra turn turns the repair
        # into the mechanical copy-fix the nudge asks for.
        if pending_repair is not None:
            if messages[-1]["role"] == "assistant":
                messages.append({
                    "role": "user",
                    "content": pending_repair,
                })
            logger.info(
                "DEEP_RECALL: boundary-rejected digest; granting one"
                " repair turn."
            )
            try:
                response = llm.chat(
                    chat_history=messages,
                    stream=False,
                    reasoning_effort=reasoning_effort,
                )
            except Exception:
                logger.warning("DEEP_RECALL: repair turn failed.")
                response = None
            text = (response or "").strip()
            if text:
                digest = None
                final_m = _FINAL_RE.search(text)
                if final_m:
                    digest = final_m.group(1).strip()
                elif text.startswith("<final>"):
                    digest = text[len("<final>"):].strip()
                if digest is not None:
                    found = _CITATION_RE.findall(digest)
                    if (
                        attempt.valid_citations(found)
                        and len(digest) <= DIGEST_MAX_CHARS
                    ):
                        logger.info(
                            "DEEP_RECALL: digest recovered on the"
                            " repair turn."
                        )
                        return {
                            "success": True,
                            "digest": attempt.expand(digest),
                            "turns": max_turns + 1,
                        }
                    logger.warning(
                        "DEEP_RECALL: repair digest rejected (invalid"
                        " citations or over bound)."
                    )

        logger.warning(
            "DEEP_RECALL: turn budget (%d) exhausted without a digest.",
            max_turns,
        )
        return None

    # -- tools -----------------------------------------------------------

    def _execute_tool(
        self,
        name: Optional[str],
        args: Dict[str, Any],
        tool_calls: Dict[str, int],
        attempt: _Attempt,
        retrieval: Dict[str, int],
        budget_exhausted: bool = False,
    ) -> str:
        """Dispatch an internal retrieval tool; returns the observation
        text (never raises). Once the evidence budget is exhausted, no
        tool executes: the refusal itself is the mechanical synthesis
        instruction."""
        if budget_exhausted:
            return (
                f"EVIDENCE BUDGET EXHAUSTED ({attempt.evidence_chars}"
                f" chars gathered; budget {MAX_EVIDENCE_CHARS}). Do not"
                " call more tools: emit <final> now with the best"
                " digest the evidence you gathered supports, listing"
                " what you could not check under 'Known gaps:'."
            )
        try:
            if name == "list_topics":
                tool_calls[name] += 1
                return self._tool_list_topics(args)
            if name == "search_memories":
                tool_calls[name] += 1
                return self._tool_search_memories(args, attempt, retrieval)
            if name == "search_logs":
                tool_calls[name] += 1
                return self._tool_search_logs(args, attempt, retrieval)
            if name == "window_overview":
                tool_calls[name] += 1
                return self._tool_window_overview(args)
            if name == "browse_logs":
                tool_calls[name] += 1
                return self._tool_browse_logs(args, attempt)
            return (
                f"ERROR: unknown tool {name!r}. Available tools:"
                " list_topics, search_memories, search_logs,"
                " window_overview, browse_logs."
            )
        except Exception as exc:
            logger.exception("DEEP_RECALL: tool %r failed", name)
            return f"ERROR: tool {name!r} failed: {exc}"

    def _tool_list_topics(self, args: Dict[str, Any]) -> str:
        start_date = args.get("start_date")
        end_date = args.get("end_date")
        for bound in (start_date, end_date):
            if bound is not None and resolve_date_bound(bound) is None:
                return (
                    f"ERROR: list_topics received an unparseable date"
                    f" bound: {bound!r}. Use YYYY-MM-DD."
                )
        topics = self.green_memories.get_all_topics(
            start_date=start_date, end_date=end_date
        )
        if not topics:
            scope = (
                " in that period"
                if start_date or end_date
                else " yet (the memory store is empty)"
            )
            return f"No memory topics exist{scope}."
        clipped = topics[:MAX_TOPICS]
        suffix = (
            f" (…and {len(topics) - MAX_TOPICS} more)"
            if len(topics) > MAX_TOPICS else ""
        )
        return "Memory topics:\n" + "\n".join(f"- {t}" for t in clipped) \
            + suffix

    def _tool_search_memories(self, args: Dict[str, Any],
                              attempt: _Attempt,
                              retrieval: Dict[str, int]) -> str:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            return (
                "ERROR: search_memories requires a non-empty \"query\""
                " string arg."
            )
        start_date = args.get("start_date")
        end_date = args.get("end_date")
        for bound in (start_date, end_date):
            if bound is not None and resolve_date_bound(bound) is None:
                return (
                    f"ERROR: search_memories received an unparseable"
                    f" date bound: {bound!r}. Use YYYY-MM-DD."
                )
        windowed = start_date is not None or end_date is not None
        if windowed:
            candidates = self.green_memories.count_memories_in_window(
                start_date=start_date, end_date=end_date
            )
            top_k = _memory_top_k(self._context_window, candidates)
        else:
            candidates = None
            top_k = SEARCH_LIMIT
        hits = self.green_memories.get_relevant_memories(
            query.strip(),
            top_k=top_k,
            start_date=start_date,
            end_date=end_date,
        )
        retrieval["memories"] += len(hits)
        lines = []
        if windowed:
            lines.append(
                f"Window {start_date or 'beginning'}..{end_date or 'today'}:"
                f" {candidates} memories exist; showing top"
                f" {len(hits)} by relevance."
            )
        if not hits:
            if windowed:
                lines.append(
                    "No memories matched inside the period. Memories may"
                    " not cover it at all (see window_overview); if raw"
                    " history is needed, use browse_logs."
                )
                # Mechanical persistence hint (proposal C/D): the
                # 2026-12-16 'peluquero' miss — an over-tight window
                # reads as evidence of absence. The engine offers the
                # options as data; the model still chooses.
                lines.append(
                    "HINT (framework): 0 hits in this window is NOT"
                    " evidence of absence. Widen or drop the date scope"
                    " once, and retry with word variants of the key"
                    " terms (e.g. peluquero→peluquería, singular/plural);"
                    " if memories stay silent, search_logs covers the"
                    " raw history."
                )
            else:
                lines.append(
                    "No memories matched. Try word variants of the key"
                    " terms (e.g. peluquero→peluquería, singular/plural),"
                    " related topics, or search_logs."
                )
            return "\n".join(lines)
        if windowed and len(hits) < THIN_HITS_THRESHOLD:
            lines.append(
                f"HINT (framework): only {len(hits)} hits in this window"
                " — the period may be scoped too tightly; consider"
                " widening the dates."
            )
        clip = MEMORY_CLIP_WINDOWED if windowed else MEMORY_CLIP_UNWINDOWED
        for m in hits:
            # created_at, not last_updated: the origin date is the
            # timeline anchor (see the citation-format comment above).
            handle = attempt.register("M", m.get("id"), m.get("created_at"))
            lines.append(
                f"[M:{handle}] (topic={m.get('topic')},"
                f" relevance={m.get('relevance')},"
                f" status={m.get('status')},"
                f" created={m.get('created_at')},"
                f" updated={m.get('last_updated')})"
                f" {_clip(m.get('memory'), clip)}"
            )
        if not windowed:
            window = _suggested_log_window(hits)
            if window:
                lines.append(window)
        return "Memory hits:\n" + "\n".join(lines)

    def _tool_window_overview(self, args: Dict[str, Any]) -> str:
        """Mechanical, model-computed facts about a period: message
        density, memory coverage, weekly distribution. Lets the agent
        plan a period investigation before spending searches on it —
        the numbers are framework-computed data, never model guesses."""
        start_date = args.get("start_date")
        end_date = args.get("end_date")
        if not start_date or not end_date:
            return (
                "ERROR: window_overview requires start_date and"
                " end_date (YYYY-MM-DD)."
            )
        for bound in (start_date, end_date):
            if resolve_date_bound(bound) is None:
                return (
                    f"ERROR: window_overview received an unparseable"
                    f" date bound: {bound!r}. Use YYYY-MM-DD."
                )
        overview = self.chat_memory.window_overview(
            start_date, end_date, all_contexts=True
        )
        memories = self.green_memories.count_memories_in_window(
            start_date=start_date, end_date=end_date
        )
        lines = [
            f"Period {start_date}..{end_date}:",
            f"- conversation messages: {overview.get('count', 0)}"
            f" (from {overview.get('first') or '—'} to"
            f" {overview.get('last') or '—'})",
            f"- memories created in the period: {memories}",
        ]
        if memories == 0:
            lines.append(
                "- memories do NOT cover this period at all: raw"
                " conversation logs are the only source (browse_logs)."
            )
        weekly = overview.get("weekly") or []
        if weekly:
            bars = ", ".join(f"{label}: {n}" for label, n in weekly)
            lines.append(f"- messages per week: {bars}")
        return "Window overview (mechanical facts):\n" + "\n".join(lines)

    def _tool_browse_logs(self, args: Dict[str, Any],
                          attempt: _Attempt) -> str:
        """Chronological, paged traversal of a period's raw log. The
        coverage instrument when memories are thin or absent, and for
        verifying the day-by-day shape of a period."""
        start_date = args.get("start_date")
        end_date = args.get("end_date")
        if not start_date or not end_date:
            return (
                "ERROR: browse_logs requires start_date and end_date"
                " (YYYY-MM-DD)."
            )
        for bound in (start_date, end_date):
            if resolve_date_bound(bound) is None:
                return (
                    f"ERROR: browse_logs received an unparseable date"
                    f" bound: {bound!r}. Use YYYY-MM-DD."
                )
        try:
            offset = max(0, int(args.get("offset") or 0))
        except (TypeError, ValueError):
            offset = 0
        try:
            limit = int(args.get("limit") or LOGS_WINDOW_LIMIT)
        except (TypeError, ValueError):
            limit = LOGS_WINDOW_LIMIT
        limit = max(1, min(limit, LOGS_WINDOW_MAX_LIMIT))

        overview = self.chat_memory.window_overview(
            start_date, end_date, all_contexts=True
        )
        total = overview.get("count", 0)
        if total == 0:
            return (
                f"Period {start_date}..{end_date}: no conversation"
                " messages recorded at all. If the period is uncertain,"
                " widen the window: a stated timeframe may be wrong."
            )
        messages = self.chat_memory.browse_window(
            start_date, end_date, offset=offset, limit=limit,
            all_contexts=True,
        )
        lines = [
            f"Period {start_date}..{end_date}: {total} messages total;"
            f" showing {offset}-{offset + len(messages)} in"
            " chronological order.",
        ]
        if offset + len(messages) < total:
            lines.append(
                f"More remain: page with offset={offset + len(messages)}."
            )
        for e in messages:
            handle = attempt.register("L", e.get("id"), e.get("timestamp"))
            lines.append(
                f"[L:{handle}]"
                f" ({e.get('timestamp')}, {e.get('role')})"
                f" {_clip(e.get('content'), LOGS_CLIP)}"
            )
        return "Conversation log (chronological):\n" + "\n".join(lines)

    def _tool_search_logs(self, args: Dict[str, Any],
                          attempt: _Attempt,
                          retrieval: Dict[str, int]) -> str:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            return (
                "ERROR: search_logs requires a non-empty \"query\""
                " string arg."
            )
        query = query.strip()
        # Semantic (Chroma embeddings) is the default: it finds related
        # content regardless of exact wording. Exact/FTS mode is opt-in
        # for rare literal terms — and its terms are AND-joined, so it
        # only works with short queries (the prompt teaches this).
        exact = bool(args.get("exact"))
        search_query = query if exact else ("~" + query)
        entries = self.chat_memory.search_entries(
            search_query,
            limit=SEARCH_LIMIT,
            start_date=args.get("start_date"),
            end_date=args.get("end_date"),
            all_contexts=True,
        )
        retrieval["logs"] += len(entries)
        if not entries:
            return (
                "No conversation log entries matched. A miss here is NOT"
                " evidence of absence: widen or drop the date scope once,"
                " retry with word variants of the key terms (e.g."
                " peluquero→peluquería) or exact=true for rare literal"
                " names, and try search_memories too."
            )
        lines = []
        for e in entries:
            context = e.get("context_id")
            if context is None:
                context = (e.get("metadata") or {}).get("context_id")
            handle = attempt.register("L", e.get("id"), e.get("timestamp"))
            lines.append(
                f"[L:{handle}]"
                f" ({e.get('timestamp')}, context={context},"
                f" role={e.get('role')})"
                f" {_clip(e.get('content'), LOG_HIT_CLIP)}"
            )
        return "Conversation log hits:\n" + "\n".join(lines)


def _bare_tool_json(text: str):
    """Salvage a tool call emitted as bare or fenced JSON without the
    <tool> markers. Returns the JSON payload string, or None."""
    candidate = text.strip()
    fence = _JSON_FENCE_RE.search(candidate)
    if fence:
        candidate = fence.group(1).strip()
    if not candidate.startswith("{"):
        return None
    try:
        call = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    if isinstance(call, dict) and "name" in call:
        return candidate
    return None


def _clip(text: Any, limit: int) -> str:
    if text is None:
        return ""
    text = str(text).strip()
    if len(text) <= limit:
        return text
    return text[:limit] + " […truncated]"


def _memory_top_k(context_window: int, candidates: int) -> int:
    """top_k for date-scoped memory retrieval: GREEN's context-window
    tiers with a hard ceiling, clamped to the window's density. The
    density count is a mechanical fact; the model never enlarges the
    list by itself beyond the ceiling."""
    for threshold, tier in MEMORY_TOP_K_TIERS:
        if threshold is None or context_window <= threshold:
            break
    return min(tier, candidates)


def _suggested_log_window(hits: List[Dict]) -> Optional[str]:
    """Mechanical date anchoring for the loop: memories carry their
    last-updated dates, and the conversations that generated them
    cluster around those dates. Returns the suggested search_logs
    date window (min/max hit dates +- RECALL_WINDOW_DAYS) as an
    observation line, or None when no hit carries a usable date."""
    dates = []
    for m in hits:
        raw = m.get("last_updated")
        try:
            dates.append(
                datetime.fromisoformat(
                    str(raw).replace("Z", "+00:00")
                ).date()
            )
        except (ValueError, TypeError):
            continue
    if not dates:
        return None
    lo = min(dates) - timedelta(days=RECALL_WINDOW_DAYS)
    hi = max(dates) + timedelta(days=RECALL_WINDOW_DAYS)
    return (
        f"Suggested log window (scope search_logs with start_date/"
        f"end_date around it): {lo.isoformat()} .. {hi.isoformat()}"
    )
