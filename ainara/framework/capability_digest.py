"""Capability digest: the ID-free ability menu the main conversation model sees.

The main chat model never needs capability IDs. It only states intents in
natural language inside ``<orakle query="...">...</orakle>`` tags; the transformer
matcher and the selection LLM (which are ID-native) do the routing and
parameter filling. Handing the main model a list of internal identifiers is
inert inventory at best — and contradicts the ORAKLE POLICY stealth rule
("do not use terms like tools, APIs, or skills") plus the framework doctrine
that the model thinks about WHAT can be done, never HOW.

This module compiles the capability payload into a compact ability menu:

- **Generated once per capability set (the SINGLE menu for every
  consumer).** The payload is hashed; on hash match the cached digest is
  reused, so the LLM compilation pass only runs when skills are installed,
  removed or updated. Both the chat manager and Bureau agents render this
  menu into their system prompts — agents get a digest compiled from their
  blueprint's ``allowed_skills`` subset, so the cache is a map keyed by
  payload hash (one entry per distinct skill combination).
- **LLM-compiled, mechanically validated.** The compiler sees lean
  capability cards and must return JSON entries, each covering explicit
  capability IDs. Validation enforces full coverage, no ID leakage into the
  rendered text, and the fixed-list rule below.
- **Fixed option sets are shown complete and closed.** Where a parameter
  declares a fixed enumeration (``Literal`` in ``run()`` annotations), the
  digest lists EVERY value with ``|`` separators and never uses "…",
  "..." or "etc." — an open-ended rendering would invite the model to
  invent options. Open-ended parameters are described with at most two
  examples phrased as "such as".
- **Required parameters stay visible.** Entries name the parameters a
  consumer must supply data for ("requires: query, date range") — both
  the assistant and agents construct intent+data tags from this menu, so
  the parameter contract cannot be compressed away. Hard limits and
  prohibitions from the semantic contract must be preserved verbatim.
- **Mechanical fallback.** Without the LLM (or on validation failure) a
  deterministic projection is built from first docstring sentences plus
  required parameters and the fixed enumerations. Degraded, never broken.
  Validation is per entry: a compile whose clean entries cover at least
  half of the payload is kept, and only the capabilities of breaching or
  missing entries get mechanical lines (logged with the reason).

Cache location: ``<data dir>/capability_digest.json``, a multi-entry map
(hash → digest) shared by PyBridge (chat) and Bureau; concurrent writers
merge on write so parallel startups cannot drop each other's entries.
"""

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import List, Optional, Tuple

from ainara.framework.config import get_data_dir
from ainara.framework.llm.provider_fallback import (
    ALL_PROVIDERS_FAILED,
    run_with_provider_fallback,
)

# Digest compilation is a mechanical formatting task (render capability
# cards as a JSON menu): a low reasoning effort keeps the compiler fast
# and leaves completion budget for the FULL menu. Reasoning-hungry
# defaults truncate the JSON and breach the coverage/ellipsis contract
# (observed 2026-12-05: repeated digest validation failures + slow
# compilations stalled Polaris boot). Mirrors MEMORY_REASONING_EFFORT
# in green_memories: a per-model configured reasoning_effort wins.
DIGEST_REASONING_EFFORT = "low"


def _digest_reasoning_effort(llm) -> Optional[str]:
    """Reasoning effort for the digest compilation call.

    If the resolved provider entry declares its own `reasoning_effort`,
    the per-model configuration wins and this returns None so it is not
    shadowed. Otherwise fall back to DIGEST_REASONING_EFFORT.
    """
    provider = getattr(llm, "provider", None) or {}
    if provider.get("reasoning_effort"):
        return None
    return DIGEST_REASONING_EFFORT


logger = logging.getLogger(__name__)

CACHE_FILENAME = "capability_digest.json"
# v2: compiler prompt gained the paging-contract anti-merge rule; the
# cache is keyed on payload hash alone, so bumping the version is what
# actually forces the next session to recompile under the new prompt.
# v3: cache became a multi-entry map (hash → digest) shared by chat and
# Bureau (agents compile per allowed_skills subset), the compiler prompt
# gained the required-params and verbatim-hard-limits rules, and
# payload_hash started covering the required/default parameter fields.
# v4: compiler prompt gained the affordance-preservation rule (optional
# modes like JavaScript rendering must survive into rendered entries);
# prompt changes affect every compile, so the version forces recompile.
CACHE_VERSION = 4

# Bound on the cache map: one entry per distinct skill combination
# (blueprint subset or full payload). Superseded entries are evicted
# oldest-first; they can never be served for a changed payload anyway
# (lookup is by the payload's current hash).
CACHE_MAX_ENTRIES = 20

# Fixed option lists must be closed: any ellipsis or "etc." in a rendered
# entry implies unlisted options and fails validation.
_ELLIPSIS_RE = re.compile(r"\.\.\.|…")
_MECHANISM_TALK_RE = re.compile(r"\b(skills?|tools?|APIs?|endpoints?)\b",
                                re.IGNORECASE)
# A rendered entry must not contain any capability id (e.g.
# "memory_deep_recall"): ids are selection-layer vocabulary.
_ENUM_VALUES_RE = re.compile(r"one of:\s*(.+)", re.IGNORECASE)
_QUOTED_VALUE_RE = re.compile(r"'([^']+)'")

MAX_ENTRY_CHARS = 460


def payload_hash(capabilities: List[dict]) -> str:
    """Stable hash of everything that can change the digest's wording."""
    canonical = []
    for skill in sorted(capabilities, key=lambda s: s.get("name", "")):
        canonical.append(
            {
                "name": skill.get("name"),
                "description": skill.get("description"),
                "parameters": [
                    {
                        "name": p.get("name"),
                        "type": p.get("type"),
                        "description": p.get("description"),
                        # required/default are visible in the entries
                        # ("requires: x" / phrasing choices) — a flip
                        # without a name/type/description change must
                        # still recompile.
                        "required": bool(p.get("required")),
                        "default": p.get("default"),
                    }
                    for p in skill.get("parameters", [])
                ],
            }
        )
    blob = json.dumps(canonical, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _fixed_options(param: dict) -> Optional[str]:
    """Render a fixed enumeration COMPLETELY, or None for open parameters.

    Only ``one of: ...`` type declarations qualify — they are the closed
    sets declared via ``Literal`` in ``run()``. Everything else (free
    strings, lists, formats like recency) is open-ended and is left to the
    compiler's "such as" phrasing instead of a closed list.
    """
    match = _ENUM_VALUES_RE.search(str(param.get("type", "")))
    if not match:
        return None
    values = _QUOTED_VALUE_RE.findall(match.group(1))
    if not values:
        return None
    return f"{param.get('name')}: {'|'.join(values)}"


def _capability_card(skill: dict) -> str:
    """Lean card for the compiler: id, semantic description, required
    parameters, fixed options."""
    lines = [f"id: {skill.get('name')}"]
    description = " ".join((skill.get("description") or "").split())
    lines.append(f"what: {description}")
    required = [
        p.get("name")
        for p in skill.get("parameters", [])
        if p.get("required")
    ]
    if required:
        lines.append(f"required params: {', '.join(required)}")
    fixed = [
        opt
        for opt in (
            _fixed_options(p) for p in skill.get("parameters", [])
        )
        if opt
    ]
    if fixed:
        lines.append("fixed options (list them COMPLETELY, closed):")
        lines.extend(f"  - {opt}" for opt in fixed)
    return "\n".join(lines)


_GENERATION_SYSTEM_PROMPT = (
    "You compile a compact menu of ABILITIES for an AI assistant's system"
    " prompt, from backend capability cards. The assistant states intents in"
    " natural language; a separate routing layer maps them to backends. The"
    " assistant never sees capability ids and never mentions mechanisms:"
    " the words 'skill', 'tool', 'API' must not appear.\n"
    "\n"
    "Rules:\n"
    "- Group several capabilities into ONE entry only when they clearly"
    " share a domain and fit ~25 words; otherwise one entry per capability.\n"
    "- NEVER merge a capability whose description declares a paging or"
    " continuation contract (offset-based slices, resume from a line or"
    " position): those affordances must stay visible in their own entry.\n"
    "- Phrase entries as what the assistant CAN DO (verb-first, natural).\n"
    "- Where a card lists FIXED options, copy the list COMPLETELY and CLOSED"
    " with | separators (e.g. search_type comprehensive|academic|recent|"
    "exploratory|news|crypto|jobs). NEVER use '...', '…' or 'etc.': the"
    " reader must understand the list is exhaustive.\n"
    "- For open-ended parameters (free text, formats) give at most two"
    " examples phrased as 'such as'.\n"
    "- Where a card lists REQUIRED PARAMS, name them in the entry as"
    " 'requires: x, y' — the reader needs to know what data an intent acts"
    " on. This list is exempt from the word budget, like fixed options.\n"
    "- Preserve any hard limit, cap, prohibition or fails-closed rule from"
    " the card's description VERBATIM — never paraphrase it away or drop"
    " it: the reader must obey the contract exactly as written.\n"
    "- Where a card's description mentions an optional mode or affordance"
    " (e.g. 'optionally rendering JavaScript'), include it in the entry so"
    " the reader can ask for it — never drop an affordance the ability"
    " offers.\n"
    "- Each entry: max 25 words plus any fixed option and requires lists.\n"
    "\n"
    "Respond with ONLY a JSON array:"
    ' [{"text": "ability entry", "covers": ["capability_id", ...]}].'
    " Every capability id must appear in exactly one entry's covers."
)


def _parse_entries(raw: str) -> Optional[List[dict]]:
    """Extract the JSON array from the compiler's response."""
    if not raw:
        return None
    text = raw.strip()
    # Tolerate a fenced block around the JSON.
    fence = re.search(r"```(?:json)?\s*(.+?)\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        entries = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(entries, list) or not entries:
        return None
    return entries


def _entry_breach(text: str, id_token_re) -> Optional[str]:
    """Why a rendered entry text breaks the menu rules, or None if clean."""
    if not text:
        return "empty text"
    if len(text) > MAX_ENTRY_CHARS:
        return f"too long ({len(text)} > {MAX_ENTRY_CHARS} chars)"
    if _ELLIPSIS_RE.search(text):
        return "ellipsis"
    if re.search(r"\betc\.?\b", text, re.IGNORECASE):
        return "'etc.'"
    match = _MECHANISM_TALK_RE.search(text)
    if match:
        return f"mechanism word {match.group(0)!r}"
    if id_token_re:
        match = id_token_re.search(text)
        if match:
            return f"capability id {match.group(0)!r}"
    return None


def _id_token_re(id_set):
    # Longest-first alternation so overlapping ids can't shadow each other.
    if not id_set:
        return None
    return re.compile(
        "|".join(map(re.escape, sorted(id_set, key=len, reverse=True)))
    )


def _validate_entries(
    entries: List[dict], capabilities: List[dict]
) -> Optional[List[str]]:
    """Strict mechanical gate: rendered lines if EVERY entry is clean and
    coverage is complete, else None."""
    ids = [s.get("name") for s in capabilities]
    id_set = set(ids)
    id_token_re = _id_token_re(id_set)

    covered: set = set()
    lines: List[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        text = str(entry.get("text", "")).strip()
        covers = entry.get("covers", [])
        if not text or not isinstance(covers, list) or not covers:
            return None
        if _entry_breach(text, id_token_re):
            return None
        entry_ids = [c for c in covers if c in id_set]
        if not entry_ids:
            return None
        if covered.intersection(entry_ids):
            return None  # an id covered twice
        covered.update(entry_ids)
        lines.append(f"- {text}")
    if covered != id_set:
        return None  # incomplete coverage
    return lines


# A compile is salvaged only when the model's clean entries cover at least
# this share of the capabilities; below it the output is too broken to
# trust and the next provider is tried.
MIN_SALVAGE_COVERAGE = 0.5


def _salvage_entries(
    entries: List[dict], capabilities: List[dict]
) -> Tuple[Optional[List[str]], List[str]]:
    """Per-entry gate: keep every clean entry, render the capabilities of
    rejected (or missing) entries with the mechanical projection.

    One breach among dozens of entries used to discard the whole compile
    (and cost a slow trip down the provider chain); the same rules now
    apply per entry, so a breach degrades only the capabilities it covers.
    Returns ``(lines, rejections)``; ``lines`` is None when the clean
    entries cover less than ``MIN_SALVAGE_COVERAGE`` of the payload.
    """
    id_set = {s.get("name") for s in capabilities}
    id_token_re = _id_token_re(id_set)

    covered: set = set()
    lines: List[str] = []
    rejections: List[str] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            rejections.append(f"entry {index}: not an object")
            continue
        text = str(entry.get("text", "")).strip()
        covers = entry.get("covers", [])
        if not isinstance(covers, list):
            covers = []
        entry_ids = [c for c in covers if c in id_set]
        label = f"entry {index} {entry_ids or covers}"
        if not entry_ids:
            rejections.append(f"{label}: covers no known capability")
            continue
        if covered.intersection(entry_ids):
            rejections.append(
                f"{label}: covers"
                f" {sorted(covered.intersection(entry_ids))} twice"
            )
            continue
        breach = _entry_breach(text, id_token_re)
        if breach:
            rejections.append(f"{label}: {breach}")
            continue
        covered.update(entry_ids)
        lines.append(f"- {text}")

    if len(covered) < MIN_SALVAGE_COVERAGE * len(id_set):
        return None, rejections
    missing = [s for s in capabilities if s.get("name") not in covered]
    if missing:
        rejections.append(
            "mechanical lines for: "
            + ", ".join(sorted(s.get("name") for s in missing))
        )
        lines.extend(_mechanical_menu(missing))
    return lines, rejections


def _mechanical_menu(capabilities: List[dict]) -> List[str]:
    """Deterministic fallback: first sentence + complete fixed options."""
    lines = []
    for skill in sorted(capabilities, key=lambda s: s.get("name", "")):
        description = " ".join((skill.get("description") or "").split())
        match = re.match(r"(.+?[.!?])(\s|$)", description)
        gloss = match.group(1) if match else description
        if len(gloss) > 110:
            # Prefer the last inner sentence or clause boundary over a
            # raw word cut, so the fallback never dangles mid-clause.
            for sep in (". ", "; ", ", "):
                cut = gloss.rfind(sep, 0, 110)
                if cut > 40:
                    gloss = gloss[:cut]
                    break
            else:
                gloss = gloss[:110].rsplit(" ", 1)[0]
            gloss = re.sub(
                r"\s+(and|or|the|a|an|to|for|with|of|that|which|from|into)$", "",
                gloss,
            )
        gloss = gloss.rstrip(".")
        required = [
            p.get("name")
            for p in skill.get("parameters", [])
            if p.get("required")
        ]
        fixed = [
            opt
            for opt in (
                _fixed_options(p) for p in skill.get("parameters", [])
            )
            if opt
        ]
        suffix = ""
        if required:
            suffix += f" (requires: {', '.join(required)})"
        if fixed:
            suffix += f" ({'; '.join(fixed)})"
        lines.append(f"- {gloss}{suffix}")
    return lines


_HEADER = (
    "Through ORAKLE, simply by stating your intent in natural language, you"
    " can do all of the following:"
)


def _read_cache(cache_path: Path) -> dict:
    """Load the cache's entry map; empty dict on any mismatch.

    A version mismatch discards ALL entries: older digests were compiled
    under different compiler rules, so none of them is trustworthy."""
    try:
        with open(cache_path, encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("version") == CACHE_VERSION:
            return data.get("entries") or {}
    except (OSError, json.JSONDecodeError, AttributeError):
        pass
    return {}


def _write_cache(cache_path: Path, digest_hash: str, digest: str) -> None:
    """Merge the new entry into the map and persist atomically.

    PyBridge (chat) and Bureau compile digests in separate processes;
    read-merge-write means a concurrent startup cannot drop entries the
    other process just stored. Newest entry moves last; the oldest are
    evicted past CACHE_MAX_ENTRIES."""
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        entries = _read_cache(cache_path)
        entries.pop(digest_hash, None)  # move to end = newest
        entries[digest_hash] = digest
        while len(entries) > CACHE_MAX_ENTRIES:
            entries.pop(next(iter(entries)))
        tmp = cache_path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(
                {"version": CACHE_VERSION, "entries": entries},
                fh,
                ensure_ascii=False,
            )
        tmp.replace(cache_path)
    except OSError as exc:
        logger.warning("Could not persist capability digest cache: %s", exc)


def build_capability_digest(
    capabilities: List[dict],
    llm,
    cache_path: Optional[Path] = None,
) -> str:
    """Compile the ID-free ability menu for the main conversation model.

    Hash-gated: the LLM compilation pass runs only when the capability
    payload changes; otherwise the cached digest is reused. Falls back to
    the deterministic mechanical menu when the LLM is unavailable or its
    output fails validation. Never raises.
    """
    if not capabilities:
        return ""
    digest_hash = payload_hash(capabilities)
    if cache_path is None:
        cache_path = Path(get_data_dir()) / CACHE_FILENAME
    cache_path = Path(cache_path)

    cached_entries = _read_cache(cache_path)
    cached_digest = cached_entries.get(digest_hash)
    if cached_digest:
        logger.info(
            "Capability digest loaded from cache (hash %s):\n%s",
            digest_hash[:12],
            cached_digest,
        )
        return cached_digest

    lines: Optional[List[str]] = None
    if llm is not None:
        cards = "\n\n".join(_capability_card(s) for s in capabilities)
        user_prompt = (
            "CAPABILITY CARDS:\n\n"
            f"{cards}\n\n"
            "Compile the ability menu now. Respond with ONLY the JSON array."
        )

        def _compile(llm_backend):
            raw = llm_backend.chat(
                chat_history=[
                    {"role": "system", "content": _GENERATION_SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                stream=False,
                reasoning_effort=_digest_reasoning_effort(llm_backend),
            )
            entries = _parse_entries(raw)
            if not entries:
                logger.warning(
                    "Capability digest: unparseable compiler response."
                )
                # Raise, don't return None: None is a legitimate runner
                # result ("nothing to generate") and would end the
                # fallback chain. A failed compile must try the NEXT
                # provider instead.
                raise ValueError("unparseable compiler response")
            compiled = _validate_entries(entries, capabilities)
            if compiled:
                return compiled
            compiled, rejections = _salvage_entries(entries, capabilities)
            if not compiled:
                logger.warning(
                    "Capability digest validation failed: clean entries"
                    " cover too little of the payload. Rejected: %s",
                    "; ".join(rejections),
                )
                raise ValueError("digest validation failed")
            logger.warning(
                "Capability digest: kept the clean entries, rendered the"
                " rest mechanically. %s",
                "; ".join(rejections),
            )
            return compiled

        # Compile against the memories providers first (configured for
        # redundancy precisely for this kind of internal-tier work),
        # main conversation provider as final fallback, then the
        # deterministic mechanical menu if everything fails. Validation
        # breaches blacklist the provider so the next one is tried.
        compiled, provider_used = run_with_provider_fallback(
            _compile, llm
        )
        if compiled is not ALL_PROVIDERS_FAILED:
            lines = compiled
            logger.info(
                "Capability digest compiled via %s (%d entries, hash %s).",
                provider_used,
                len(lines),
                digest_hash[:12],
            )

    if lines is None:
        lines = _mechanical_menu(capabilities)
        logger.info("Capability digest fell back to mechanical projection.")

    digest = _HEADER + "\n" + "\n".join(lines)
    _write_cache(cache_path, digest_hash, digest)
    logger.info(
        "Capability digest compiled for the system prompt"
        " (%d capabilities, hash %s):\n%s",
        len(capabilities),
        digest_hash[:12],
        digest,
    )
    return digest
