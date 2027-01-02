"""Capability roster: the ID-FULL projection for artifact authors.

The capability digest (``capability_digest.py``) is deliberately ID-free:
conversational consumers state intents in natural language and the
selection layer routes them. An ARTIFACT AUTHOR has the opposite need —
when composing a Conductor plan (or any artifact that must name
capabilities by id), the model must write real capability ids, and an
ID-free menu would invite hallucinated ones.

This module compiles the SAME capability payload into the artifact
vocabulary: id + description + required parameters + closed enumerations.
It is a pure mechanical projection (no LLM, no compilation pass, no
cache): deterministic string building over the payload, so it can never
drift from what the skills actually advertise — same payload data as the
digest, different projection (plan-builder proposal §3.6).

Selection is by blueprint flag (``capability_view: authoring``) at spawn
in ``run_agent_in_process``: the authoring agent sees the roster over the
FULL payload (vocabulary ≠ permissions — its executable skills stay
restricted by ``allowed_skills``), while every other consumer keeps the
ID-free digest.
"""

import re
from typing import List

from ainara.framework.capability_digest import _fixed_options

# Same gloss capping as the digest's mechanical fallback: first sentence,
# bounded, never dangling mid-clause.
_GLOSS_MAX_CHARS = 160
_SENTENCE_RE = re.compile(r"(.+?[.!?])(\s|$)", re.DOTALL)


def _gloss(skill: dict) -> str:
    description = " ".join((skill.get("description") or "").split())
    match = _SENTENCE_RE.match(description)
    gloss = match.group(1) if match else description
    if len(gloss) > _GLOSS_MAX_CHARS:
        for sep in (". ", "; ", ", "):
            cut = gloss.rfind(sep, 0, _GLOSS_MAX_CHARS)
            if cut > _GLOSS_MAX_CHARS // 2:
                gloss = gloss[:cut]
                break
        else:
            gloss = gloss[:_GLOSS_MAX_CHARS].rsplit(" ", 1)[0]
    return gloss.rstrip(".")


def build_capability_roster(capabilities: List[dict]) -> str:
    """Render the ID-full capability roster for artifact authors.

    Deterministic projection of the capability payload: one line per
    capability with its id, a bounded description gloss, required
    parameters, closed enumerations (complete, ``|``-separated — never
    "etc.") and optional parameter names. Sorted by id for stable
    prompts. Never raises; an empty payload renders an empty roster.
    """
    if not capabilities:
        return ""
    lines = []
    for skill in sorted(capabilities, key=lambda s: s.get("name", "")):
        skill_id = skill.get("name", "unknown")
        params = skill.get("run_info", {}).get("parameters") or skill.get(
            "parameters", {}
        )
        # The payload stores parameters as a name-keyed map (run_info);
        # older shapes used a list — handle both defensively.
        if isinstance(params, dict):
            param_items = list(params.items())
        else:
            param_items = [(p.get("name"), p) for p in params]
        required = [
            name
            for name, p in param_items
            if p and p.get("required") and not p.get("hidden")
        ]
        optional = [
            name
            for name, p in param_items
            if p and not p.get("required") and not p.get("hidden")
        ]
        fixed = [
            opt
            for opt in (_fixed_options(p) for _, p in param_items if p)
            if opt
        ]
        facts = []
        if required:
            facts.append(f"requires: {', '.join(required)}")
        if fixed:
            facts.append("; ".join(fixed))
        if optional:
            facts.append(f"optional: {', '.join(optional)}")
        line = f"- {skill_id}: {_gloss(skill)}"
        if facts:
            line += f" ({'; '.join(facts)})"
        lines.append(line)
    header = (
        "CAPABILITY ROSTER (authoring view): the exact capability ids a"
        " plan step's `skill:` field accepts, with each capability's"
        " required parameters. IDs must be copied exactly as written here."
    )
    return header + "\n" + "\n".join(lines)
