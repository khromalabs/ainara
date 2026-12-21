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

"""Reflex Recall: the ambient topic-profile layer (proposal
docs/proposals/reflex-recall.md).

The memory system has two retrieval layers at opposite ends of the
cost/depth spectrum: per-turn embedding injection (GREEN, cheap and
pointwise) and Deep Recall (deliberative, exhaustive, user-visible
latency). Reflex Recall is the middle layer: when the background
big-picture topic tracker detects a subject TRANSITION, this engine
profiles what the GREEN memory corpus holds about that subject — one
or two semantic retrievals and one synthesis pass over the memory-tier
LLM chain — and the finished report is injected as advisory context
while the subject stays live. No user wait, no investigation loop.

Triggering is deliberately decoupled from the reactive session-topic
classifier: that label re-words itself on every exchange (its consumer,
GREEN's topic boost, wants exactly that) and triggering profiles on it
fired on ~91% of turns, profiling the same subject once per wording.
The trigger signal is instead the slow big-picture topic track
(ChatManager), and trigger_on_transition fires only on dissimilar
labels — one profile per subject by construction.

Contracts inherited from the Deep Recall sibling (via
framework/citations.py): the citation format, the mechanical
anti-fabrication validator, the memory-tier provider chain, and
fail-to-silence (no report is better than a wrong one; the mechanical
surfaces carry the turn regardless). Deliberately NOT inherited: the
investigation loop, surrender guards, second opinions, timeframe goal
lines — all pull-specific machinery.

Sources: GREEN memories ONLY, hard for v1. Chat-log sourcing was
deliberately excluded — it would mean importing Deep Recall's
expensive machinery (lexical-gap scans, multi-turn search over raw
logs), exactly what this layer exists to avoid. Reconsider only if
the benchmark shows the memories-only profile is insufficient in
practice.

Concurrency: single-flight per subject (one in-flight profile at a
time; a new trigger coalesces into a latest-wins pending slot — never
queued), mechanical staleness gate at apply time, no cancellation of
in-flight runs. Persistence: none — profiles live in the conversation
context and are never written to any corpus ("in context, absent from
corpora" is the layer's permanent contract). Context hygiene: a
mechanical content-relevance floor (gate 3c) refuses to synthesize
when the corpus holds no genuine coverage of the subject (embedding
retrieval is relative and almost never returns zero hits — without
this gate tangential memories compile into hollow reports that
pollute the context window), and an adaptive artifact cap keeps the
number of concurrent in-history reports proportional to the model's
capability, mirroring GREEN's context-window tiers.
"""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional

from ainara.framework.citations import CITATION_RE, CitationRegistry
from ainara.framework.config import config
from ainara.framework.template_manager import TemplateManager

import numpy as np

logger = logging.getLogger(__name__)

# History role of the injected artifact. One entry per applied report,
# carried by chat_history: visible to the conversation, trimmed and
# summarized like any other exchange, but never persisted into the
# memory corpus (chat_memory.add_entry is never called for it). The
# LLM backends sanitize this role to a provider-legal one at call
# time.
ARTIFACT_ROLE = "reflex_profile"

_MAX_EVIDENCE_CHARS_PER_HIT = 600


class TopicProfileEngine:
    """Ambient single-pass profiler over GREEN memories.

    Lifecycle per subject: trigger_on_transition(big-picture label) →
    gates (subject dedupe, topic-vocabulary probe, content probe,
    content-relevance floor) → one synthesis pass on the memory-tier
    chain → report parked in the ready slot. ChatManager takes it at
    the next turn start (take_ready_report), applies the mechanical
    staleness gate against the current big-picture topic, and appends
    the artifact to the conversation history under the artifact-cap
    policy (artifact_cap / plan_artifact_evictions). Every failure
    path returns None / drops silently: fail to silence.
    """

    def __init__(self, green_memories):
        self.green_memories = green_memories
        self.template_manager = TemplateManager()
        self._executor: Optional[ThreadPoolExecutor] = None
        self._lock = threading.Lock()
        self._in_flight: Optional[str] = None
        self._pending: Optional[str] = None
        self._ready: Optional[Dict[str, Any]] = None
        # Provider of the subjects of the reflex artifacts currently
        # present in the conversation history (set by ChatManager).
        # The dedupe gate is DERIVED from this — no registry state:
        # a subject whose report was trimmed out of the history is
        # eligible for re-profiling again, because the background is
        # genuinely missing from context and the corpus may have
        # consolidated since.
        self._artifact_subjects_provider: Optional[
            Callable[[], List[str]]
        ] = None
        if self._enabled():
            self._executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="TopicProfileThread"
            )

    # -- configuration ---------------------------------------------------

    def _enabled(self) -> bool:
        return bool(
            config.get("memory.injection.topic_profile.enabled", True)
        )

    # -- public API ------------------------------------------------------

    def set_artifact_subjects_provider(
        self, provider: Callable[[], List[str]]
    ) -> None:
        """Register the provider of in-history artifact subjects used
        by the dedupe gate (wired by ChatManager)."""
        self._artifact_subjects_provider = provider

    def trigger(self, label: str) -> None:
        """Fire a profile run for a subject label. Called from the
        background big-picture thread (via trigger_on_transition) —
        never blocks, never raises.

        Single-flight per subject: a trigger while one run is in
        flight coalesces into the pending slot (latest-wins overwrite)
        and is picked up when the current run finishes. Never queued:
        at most one waiting subject exists."""
        if not self._executor or not label or not label.strip():
            return
        label = label.strip()
        with self._lock:
            if self._in_flight is not None:
                self._pending = label
                logger.info(
                    f"TOPIC_PROFILE: coalesced trigger into pending"
                    f" slot: {label[:60]}"
                )
                return
            self._in_flight = label
        logger.info(
            f"TOPIC_PROFILE: trigger accepted, submitted: {label[:60]}"
        )
        self._executor.submit(self._worker, label)

    def trigger_on_transition(
        self, label: str, previous_label: Optional[str]
    ) -> None:
        """Transition-gated trigger: fire only when the freshly
        computed big-picture label represents a subject change, not a
        re-wording of the current one. Called from the background
        big-picture thread — never blocks, never raises.

        The gate is mechanical (embedding similarity, no LLM): a label
        similar to the previous big-picture label is the SAME subject
        still live → no trigger. First computation (no previous label)
        is always a transition. Without an embedding model the gate
        fails open to the artifact-dedupe backstop inside trigger():
        the mechanical surface of this layer is advisory context, so a
        rare extra profile beats silencing genuine transitions."""
        if not self._executor or not label or not label.strip():
            return
        if previous_label and previous_label.strip():
            min_sim = config.get(
                "memory.injection.topic_profile.transition.min_similarity",
                0.7,
            )
            label_vec = self._embed(label)
            prev_vec = self._embed(previous_label)
            if label_vec is not None and prev_vec is not None:
                sim = self._cosine(label_vec, prev_vec)
                if sim >= min_sim:
                    logger.info(
                        f"TOPIC_PROFILE: big-picture label matches the"
                        f" current subject (similarity {sim:.2f} >="
                        f" {min_sim}), no transition, skipped:"
                        f" {label[:60]}"
                    )
                    return
            # No embedding model: fall through to trigger(); the
            # artifact-dedupe backstop still limits duplicates.
        # Backstop: never re-profile a subject whose artifact is still
        # in the conversation history (gate 2 also re-checks at run
        # time; this early check avoids submitting doomed runs).
        if self._already_profiled(label):
            logger.info(
                f"TOPIC_PROFILE: subject already profiled, skipped:"
                f" {label[:60]}"
            )
            return
        self.trigger(label)

    def take_ready_report(
        self, current_topic: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        """Atomically take the finished report, if any, and apply the
        mechanical staleness gate: the report injects only if the
        big-picture subject it was profiled for is still the current
        big-picture topic now (embedding similarity, no extra LLM).
        Called once per turn start by ChatManager."""
        with self._lock:
            report = self._ready
            self._ready = None
        if not report:
            logger.debug(
                "TOPIC_PROFILE: apply time: no finished report waiting"
            )
            return None
        if not self._staleness_gate(report["subject"], current_topic):
            logger.info(
                f"TOPIC_PROFILE: report went stale on arrival, dropped:"
                f" {report['subject'][:60]}"
            )
            return None
        return report

    # -- artifact cap policy ---------------------------------------------

    def artifact_cap(self, context_window: Optional[int] = None) -> int:
        """Max reflex_profile artifacts allowed concurrently in the
        conversation history. GREEN-style adaptive sizing (mirrors
        green_memories' context-window tiers): small context windows
        get a tiny allowance, capable models a few more — reports are
        2-4 KB of advisory context and several live subjects compound
        cognitive load and cost. A configured
        memory.injection.topic_profile.artifacts.max >= 1 overrides the
        adaptive tiers; 0/absent means adaptive."""
        override = config.get(
            "memory.injection.topic_profile.artifacts.max", 0
        )
        if override and int(override) >= 1:
            return int(override)
        window = context_window or 4096
        if window <= 8192:
            cap = 1
        elif window <= 32768:
            cap = 2
        else:
            cap = 3
        return cap

    def plan_artifact_evictions(
        self,
        entries: List[Dict[str, Any]],
        cap: int,
        current_topic: Optional[str],
    ) -> List[Dict[str, Any]]:
        """Pure eviction decision for the artifact-cap policy: which
        in-history artifacts must go so the incoming report fits under
        `cap` (entries in history order, oldest first; each carries its
        subject). Eviction is relevance-aware: the artifact whose
        subject is least similar to the CURRENT big-picture topic goes
        first — its subject has drifted, while the incoming report is,
        by the staleness gate, the live subject. Without an embedding
        model or topic the decision degrades to oldest-first. ChatManager
        applies the removal from history; an evicted subject becomes
        re-profileable by design (the dedupe set is derived from
        history)."""
        room_needed = len(entries) - cap + 1  # +1: the incoming report
        if room_needed <= 0:
            return []
        candidates = list(entries)
        topic_vec = self._embed(current_topic) if current_topic else None
        if topic_vec is not None:
            def drift(entry: Dict[str, Any]) -> float:
                vec = self._embed(entry.get("subject") or "")
                if vec is None:
                    return -1.0
                return self._cosine(vec, topic_vec)

            candidates.sort(key=drift)  # least similar first
        return candidates[:room_needed]

    def shutdown(self) -> None:
        if self._executor:
            self._executor.shutdown(wait=True)
            self._executor = None

    # -- internals -------------------------------------------------------

    def _worker(self, label: str) -> None:
        """Single-flight worker: gates → synthesis → park the report,
        then drain the pending slot (gates re-evaluated for the new
        label). At most one worker exists (executor max_workers=1)."""
        while label:
            logger.info(
                f"TOPIC_PROFILE: profile run started: {label[:60]}"
            )
            report = self._profile(label)
            if report:
                with self._lock:
                    # Latest-wins: a newer finished report overwrites
                    # an untaken one (at most one in flight, so this
                    # slot holds at most one report).
                    self._ready = report
            with self._lock:
                nxt, self._pending = self._pending, None
                if nxt:
                    self._in_flight = nxt
                    logger.info(
                        f"TOPIC_PROFILE: draining pending slot:"
                        f" {nxt[:60]}"
                    )
                else:
                    self._in_flight = None
            label = nxt

    def _profile(self, label: str) -> Optional[Dict[str, Any]]:
        """Gates + synthesis for one subject. Returns the report dict
        or None (fail to silence)."""
        started = time.monotonic()
        try:
            # Gate 2 — subject dedupe: is this subject already
            # profiled (its artifact still in the conversation
            # history)?  Similarity-keyed, never string equality: LLM
            # labels drift in wording for the same subject.
            if self._already_profiled(label):
                logger.info(
                    f"TOPIC_PROFILE: subject already profiled, skipped:"
                    f" {label[:60]}"
                )
                return None

            # Gate 3a — topic-vocabulary probe: memories are
            # topic-snapped; if the label maps to no stored topic
            # above threshold, the corpus holds no consolidated
            # history for this subject (brand-new topics: the context
            # window owns the recents). Nearly free; expected to kill
            # the majority of triggers.
            probe_min_sim = config.get(
                "memory.injection.topic_profile.probe.min_similarity", 0.3
            )
            vocab_hits = self.green_memories.get_topics_similar_to_label(
                label, max_topics=1, min_similarity=probe_min_sim
            )
            if not vocab_hits:
                logger.info(
                    f"TOPIC_PROFILE: gate 3a vocabulary probe: no stored"
                    f" topic above threshold ({probe_min_sim}), skipped:"
                    f" {label[:60]}"
                )
                return None
            logger.info(
                f"TOPIC_PROFILE: gate 3a vocabulary probe passed"
                f" (matched stored topic: {vocab_hits[0]})"
            )

            # Gate 3b + retrieval — one semantic retrieval serves both
            # the content probe and the synthesis candidate pool
            # (topic_boost off: the profile must reflect the corpus's
            # own ranking of the subject, not the session-topic
            # boost that this very run will later feed).
            hits = self.green_memories.get_relevant_memories(
                label, top_k=None, topic_boost=False
            )
            if not hits:
                logger.info(
                    f"TOPIC_PROFILE: gate 3b content probe: no memory"
                    f" content for subject, skipped: {label[:60]}"
                )
                return None
            logger.info(
                f"TOPIC_PROFILE: gates passed; retrieved"
                f" {len(hits)} memory candidates for synthesis"
            )

            # Gate 3c — content-relevance floor (mechanical, no LLM):
            # embedding similarity is relative, so retrieval above
            # almost never returns zero hits — a subject the corpus
            # cannot cover still retrieves its tangential neighbors,
            # and synthesizing them yields a hollow "we know nothing
            # about this" report that only pollutes the context
            # window. Require a minimum number of candidates whose
            # consolidated topic (content when untopicked) is genuinely
            # similar to the subject label; skip below it. Without an
            # embedding model the gate fails open (advisory layer: a
            # rare extra profile beats silencing genuine coverage).
            min_relevant = config.get(
                "memory.injection.topic_profile.content_relevance"
                ".min_hits",
                3,
            )
            relevance_min_sim = config.get(
                "memory.injection.topic_profile.content_relevance"
                ".min_similarity",
                0.35,
            )
            subject_vec = self._embed(label)
            if subject_vec is not None:
                relevant = []
                for hit in hits:
                    basis = hit.get("topic") or hit.get("content") or ""
                    vec = self._embed(str(basis))
                    if vec is not None and self._cosine(
                        subject_vec, vec
                    ) >= relevance_min_sim:
                        relevant.append(hit)
                dropped = len(hits) - len(relevant)
                if dropped:
                    logger.info(
                        f"TOPIC_PROFILE: gate 3c relevance floor dropped"
                        f" {dropped}/{len(hits)} candidates below"
                        f" similarity {relevance_min_sim}"
                    )
                hits = relevant
            if len(hits) < min_relevant:
                logger.info(
                    f"TOPIC_PROFILE: gate 3c relevance floor: only"
                    f" {len(hits)} genuinely relevant candidate(s) for"
                    f" {label[:60]} (minimum {min_relevant}), skipped —"
                    f" the corpus holds no real coverage of this subject"
                )
                return None

            report = self._synthesize(label, hits)
            if report:
                report["turnaround_s"] = round(
                    time.monotonic() - started, 1
                )
                logger.info(
                    f"TOPIC_PROFILE: report ready in"
                    f" {report['turnaround_s']}s ({len(report['report'])}"
                    f" chars, {len(report['citations'])} citations):"
                    f" {label[:60]}"
                )
                logger.info(
                    f"TOPIC_PROFILE: report (full): {report}"
                )
            return report
        except Exception:
            logger.exception(
                f"TOPIC_PROFILE: profile run failed (fail to silence):"
                f" {label[:60]}"
            )
            return None

    def _already_profiled(self, label: str) -> bool:
        subjects = []
        if self._artifact_subjects_provider:
            try:
                subjects = self._artifact_subjects_provider() or []
            except Exception:
                logger.exception(
                    "TOPIC_PROFILE: artifact subjects provider failed"
                )
        if not subjects:
            return False
        if label in subjects:
            logger.debug(
                "TOPIC_PROFILE: dedupe exact-match on subject:"
                f" {label[:60]}"
            )
            return True
        label_vec = self._embed(label)
        if label_vec is None:
            # No embedding model: similarity dedupe is impossible;
            # exact match above was the best mechanical gate
            # available.
            return False
        min_sim = config.get(
            "memory.injection.topic_profile.dedupe.min_similarity", 0.75
        )
        best_sim, best_subject = 0.0, None
        for subject in subjects:
            vec = self._embed(subject)
            if vec is None:
                continue
            sim = self._cosine(label_vec, vec)
            if sim > best_sim:
                best_sim, best_subject = sim, subject
        matched = best_sim >= min_sim
        logger.debug(
            f"TOPIC_PROFILE: gate 2 dedupe vs {len(subjects)} in-history"
            f" artifact subject(s): best similarity {best_sim:.3f}"
            f" ({best_subject[:40] if best_subject else 'n/a'})"
            f" vs threshold {min_sim} ->"
            f" {'SKIP (already profiled)' if matched else 'pass'}"
        )
        return matched

    def _staleness_gate(
        self, subject: str, current_topic: Optional[str]
    ) -> bool:
        """Mechanical apply-time check (embedding similarity, no LLM):
        the report's subject must still match the current session
        topic. No current topic (degraded to none/small talk while the
        run was in flight) counts as stale."""
        if not current_topic:
            logger.debug(
                "TOPIC_PROFILE: staleness gate: no current big-picture"
                " topic -> stale"
            )
            return False
        subject_vec = self._embed(subject)
        topic_vec = self._embed(current_topic)
        if subject_vec is None or topic_vec is None:
            # No embedding model — the gate cannot run; fail closed
            # (no report is better than a wrong one).
            logger.debug(
                "TOPIC_PROFILE: staleness gate: no embedding model ->"
                " stale (fail closed)"
            )
            return False
        min_sim = config.get(
            "memory.injection.topic_profile.staleness.min_similarity", 0.5
        )
        sim = self._cosine(subject_vec, topic_vec)
        logger.debug(
            f"TOPIC_PROFILE: staleness gate: '{subject[:40]}' vs current"
            f" topic '{current_topic[:40]}': similarity {sim:.3f} vs"
            f" threshold {min_sim} ->"
            f" {'inject' if sim >= min_sim else 'stale'}"
        )
        return sim >= min_sim

    def _synthesize(
        self, subject: str, hits: List[Dict]
    ) -> Optional[Dict[str, Any]]:
        """One synthesis pass per provider in the memory-tier chain;
        the first provider that produces a citation-valid report wins.
        All fail → None (fail to silence)."""
        try:
            chain = self.green_memories.get_memory_llm_chain()
        except Exception:
            logger.exception(
                "TOPIC_PROFILE: could not resolve memory-tier LLM chain"
            )
            return None
        for llm, reasoning_effort in chain:
            provider_name = "?"
            provider_conf = getattr(llm, "provider", None)
            if isinstance(provider_conf, dict):
                provider_name = provider_conf.get("model", "?")
            logger.info(
                f"TOPIC_PROFILE: synthesis attempt on {provider_name}"
            )
            try:
                report = self._synthesize_on(
                    subject, hits, llm, reasoning_effort
                )
            except Exception:
                logger.exception(
                    "TOPIC_PROFILE: memory-tier provider failed; trying"
                    " next in chain"
                )
                continue
            if report:
                logger.info(
                    f"TOPIC_PROFILE: synthesis succeeded on"
                    f" {provider_name}"
                )
                return report
            logger.warning(
                f"TOPIC_PROFILE: memory-tier provider {provider_name}"
                " produced no valid report; trying next in chain"
            )
        logger.warning(
            "TOPIC_PROFILE: all memory-tier providers exhausted without"
            " a valid report (fail to silence)"
        )
        return None

    def _synthesize_on(
        self, subject, hits, llm, reasoning_effort
    ) -> Optional[Dict[str, Any]]:
        registry = CitationRegistry()
        evidence_lines = []
        topics_by_id: Dict[Any, str] = {}
        for hit in hits:
            memory_id = hit.get("id")
            if memory_id is None:
                continue
            handle = registry.register("M", memory_id, hit.get("created_at"))
            topic = hit.get("topic")
            if topic:
                topics_by_id[memory_id] = topic
            content = " ".join(str(hit.get("content", "")).split())
            if len(content) > _MAX_EVIDENCE_CHARS_PER_HIT:
                content = (
                    content[:_MAX_EVIDENCE_CHARS_PER_HIT].rstrip() + "…"
                )
            evidence_lines.append(
                f"[M:{handle}]"
                f" (topic: {topic or 'none'}"
                f", created: {hit.get('created_at') or 'unknown'})"
                f" {content}"
            )
        if not evidence_lines:
            return None
        max_chars = int(
            config.get(
                "memory.injection.topic_profile.report_max_chars", 4000
            )
        )
        logger.debug(
            f"TOPIC_PROFILE: building synthesis prompt from"
            f" {len(evidence_lines)} evidence lines"
            f" ({sum(len(line) for line in evidence_lines)} chars),"
            f" budget {max_chars}"
        )
        prompt = self.template_manager.render(
            "framework.topic_profile.report",
            {
                "subject": subject,
                "evidence": "\n".join(evidence_lines),
                "max_chars": max_chars,
            },
        )
        temp_history = []
        llm.add_msg(prompt, temp_history, "user")
        raw = llm.chat(
            chat_history=temp_history,
            stream=False,
            reasoning_effort=reasoning_effort,
        )
        if not raw:
            return None
        report_text = raw.strip()
        if not self._citations_valid(report_text, registry):
            logger.warning(
                "TOPIC_PROFILE: synthesis failed citation validation;"
                " sending repair nudge"
            )
            # One mechanical repair nudge, then drop (the mechanical
            # anti-fabrication gate is the real contract).
            nudge = (
                "[System: your response cites handles that were never"
                " provided. Cite ONLY the [M:number] handles listed in"
                " the evidence above, verbatim; facts without a handle"
                " must be omitted.]"
            )
            llm.add_msg(report_text, temp_history, "assistant")
            llm.add_msg(nudge, temp_history, "user")
            raw = llm.chat(
                chat_history=temp_history,
                stream=False,
                reasoning_effort=reasoning_effort,
            )
            report_text = (raw or "").strip()
            if not report_text or not self._citations_valid(
                report_text, registry
            ):
                logger.warning(
                    "TOPIC_PROFILE: fabricated citations persisted after"
                    " nudge; report dropped"
                )
                return None
        # Handles → real ids: the artifact that leaves the engine
        # always carries real citations (the mechanical trail).
        final_text = registry.expand(report_text)
        # Budget semantics: measured on the INJECTED text — expansion
        # rewrites short handles into real ids + timestamps and can
        # inflate a within-budget handle-space draft past the cap
        # (observed live 2026-12-20: 4521 chars injected against a
        # 4000 budget). Condense targets the inflation ratio so the
        # re-expanded text fits; a validated report is never dropped
        # for residual overshoot — it is advisory context, not a wrong
        # claim.
        expanded_len = len(final_text)
        if expanded_len > max_chars:
            inflation = expanded_len / max(len(report_text), 1)
            target = int(max_chars * inflation)
            logger.info(
                f"TOPIC_PROFILE: expanded report over budget"
                f" ({expanded_len} > {max_chars}, inflation"
                f" {inflation:.2f}x); condensing to handle-space target"
                f" {target}"
            )
            condensed = self._condense(
                subject, report_text, target, llm,
                reasoning_effort, registry,
            )
            if condensed:
                final_text = registry.expand(condensed)
            if len(final_text) > max_chars:
                logger.info(
                    f"TOPIC_PROFILE: residual budget overshoot"
                    f" ({len(final_text)} > {max_chars}); injecting"
                    " anyway (validated report, advisory context)"
                )
        citations = []
        for handle, (kind, real_id, ts) in (
            registry._by_handle.items()
        ):
            # Only cites that survived into the final text are the
            # trail; uncited evidence is not claimed by the report.
            if f"[{kind}:{real_id}" in final_text:
                citations.append((kind, real_id, ts))
        return {
            "subject": subject,
            "report": final_text,
            "citations": citations,
            # Citation-derived topics (phase 2: citation_topic_boost):
            # the digest names exactly which stored entries matter;
            # their topics are the mechanical pin set.
            "topics": sorted(
                {
                    topics_by_id[c[1]]
                    for c in citations
                    if c[1] in topics_by_id
                }
            ),
        }

    def _citations_valid(self, text, registry) -> bool:
        """The mechanical anti-fabrication gate, made strict for this
        engine: the report must cite at least one registered handle
        (an uncited report fails the contract — the citation-derived
        topic pinning depends on citations existing) and every cited
        handle must have been registered from a retrieval result."""
        found = CITATION_RE.findall(text)
        if not found:
            return False
        return registry.valid_citations(found)

    def _condense(
        self, subject, text, max_chars, llm, reasoning_effort, registry
    ) -> Optional[str]:
        """One condense pass on the same provider when the report is
        over budget. The [M:number] citations are the anti-fabrication
        trail and must survive any condensing — re-validated after."""
        prompt = (
            f"The following background profile of the subject"
            f" \"{subject}\" is {len(text)} characters long and must"
            f" be at most {max_chars}. Condense it: preserve every"
            f" [M:number] citation verbatim, drop the least important"
            f" facts first, keep the Known gaps line. Reply with ONLY"
            f" the condensed profile.\n\n{text}"
        )
        temp_history = []
        llm.add_msg(prompt, temp_history, "user")
        raw = llm.chat(
            chat_history=temp_history,
            stream=False,
            reasoning_effort=reasoning_effort,
        )
        condensed = (raw or "").strip()
        if (
            not condensed
            or len(condensed) > max_chars
            or not self._citations_valid(condensed, registry)
        ):
            logger.warning(
                "TOPIC_PROFILE: condense pass failed validation or"
                " budget; report dropped"
            )
            return None
        return condensed

    # -- mechanical embedding helpers -----------------------------------

    def _embed(self, text: str):
        """Embed via GREEN's topic-matcher model (shared, cached)."""
        model = getattr(self.green_memories, "topic_matcher_model", None)
        if model is None:
            return None
        try:
            return next(model.embed([text]))
        except Exception:
            logger.exception("TOPIC_PROFILE: embedding failed")
            return None

    @staticmethod
    def _cosine(a, b) -> float:
        a = np.asarray(a, dtype=float)
        b = np.asarray(b, dtype=float)
        denom = (np.linalg.norm(a) * np.linalg.norm(b))
        if denom == 0:
            return 0.0
        return float(np.dot(a, b) / denom)
