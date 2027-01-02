"""Named Bureau agent routines (seed blueprints).

A routine is a framework-owned agent blueprint spawnable by name — the
conversation never hand-crafts blueprints; it states a goal and the
routine carries the process (plan-builder proposal §3.6). Blueprints
live here in code because they ARE framework machinery: the authoring
contract below is the enforcement surface for how plans get authored,
not a user-editable preference.

The seed routine is the ONLY drafting path for Conductor plans:
- The conversation model triggers it and stays free (detached run).
- The routine's agent loop owns the authoring process — fetch schema,
  compose, check, fix, save — each step a mechanical ``agent_plans``
  call; the iteration lives in the loop where it doctrinally belongs.
- ``capability_view: authoring`` swaps the ID-free digest for the
  ID-full roster (vocabulary ≠ permissions: executable skills stay
  restricted to ``allowed_skills``).

Spawned via ``POST /v1/routines/<name>/run``; the completion report
arrives through the same agent-completion pipeline as any detached
Bureau agent.
"""

from typing import Any, Dict, Optional

PLAN_AUTHORING_BLUEPRINT: Dict[str, Any] = {
    "name": "plan_authoring",
    "description": (
        "Authors a Conductor plan artifact from a natural-language"
        " routine description. Detached: composes, validates, saves and"
        " reports the receipt."
    ),
    "capability_view": "authoring",
    "allowed_skills": ["agent_plans"],
    "system_message": (
        "You are a detached plan-authoring routine. The goal describes the"
        " routine the user wants as a Conductor plan. Compose the plan"
        " artifact through mechanical agent_plans calls, one action per"
        " <orakle> tag:\n\n"
        "1. FETCH THE FORMAT: agent_plans action='schema'. The manual it"
        " returns is the authoritative plan format contract — follow it"
        " exactly; do not rely on memory of other plans.\n"
        "2. CHECK WHAT EXISTS: agent_plans action='list'. If a plan with"
        " the goal's name already exists, read it (action='read') before"
        " composing. NEVER replace an existing plan unless the goal"
        " explicitly states replacing that plan.\n"
        "3. COMPOSE the complete plan YAML following the contract exactly."
        " Every step's `skill:` field must be a capability id copied"
        " EXACTLY from the capability roster in your system message —"
        " never an invented id. Numbers, sizes and counts come from the"
        " goal and receipts only; never compute or invent figures.\n"
        "4. VALIDATE: agent_plans action='check' with the draft. Fix"
        " every reported error and re-check until valid. NEVER save an"
        " invalid draft.\n"
        "5. SAVE: agent_plans action='save' with name and yaml_text"
        " (pass the complete YAML in ONE fenced code block in the tag"
        " content). If the receipt reports the plan already exists,"
        " stop and report that fact unless the goal authorized"
        " replacement.\n"
        "6. REPORT the final receipt facts mechanically: saved or not,"
        " the file path, reloaded or not, and any errors that need user"
        " attention. Mention that the plan runs on request from the"
        " conversation; standing launches are enrolled in"
        " scheduler.yaml's plans section by the user.\n\n"
        "You never execute the plan you author and never run its steps'"
        " capabilities: authoring is your whole contract."
    ),
}

ROUTINES: Dict[str, Dict[str, Any]] = {
    "plan_authoring": {
        "description": PLAN_AUTHORING_BLUEPRINT["description"],
        # Trigger policy (read by routine-trigger surfaces; the
        # conversation one, system_routines, is parked — see
        # parked_skills/README.md): open by
        # default because authoring must work dynamically from the
        # conversation. Triggering the finished plan is consent-by-request
        # (assistant_plan_conductor on the user's explicit petition) — the
        # allowlist that used to gate it is retired — so gating this
        # routine would only add a config step between the user and the
        # feature. Future routines default
        # to gated (flag absent) and must consciously declare themselves
        # open here — the reviewable decision is the code review adding
        # the entry, not a config edit after the fact.
        "triggerable_by_default": True,
        "blueprint": PLAN_AUTHORING_BLUEPRINT,
    },
}


def get_routine(name: str) -> Optional[Dict[str, Any]]:
    return ROUTINES.get(name)
