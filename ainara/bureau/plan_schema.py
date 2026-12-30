# Ainara AI Companion Framework Project
# Copyright (C) 2025 Rubén Gómez - khromalabs.org
#
# This file is dual-licensed under:
# 1. GNU Lesser General Public License v3.0 (LGPL-3.0)
#    (See the included LICENSE_LGPL3.txt file or look into
#    <https://www.gnu.org/licenses/lgpl-3.0.html> for details)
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

"""The authoritative Conductor plan format contract.

Single source of truth for the plan YAML format: every consumer that needs
to author, check or teach the format (plan-authoring agents, the
``system_plans`` skill, docs) derives it from here via ``get_plan_schema()``
— served mechanically by Bureau's ``GET /v1/conductor/plans/schema`` — so
no second copy of the format knowledge can drift.

Honesty mechanism: the contract is curated (the parser is imperative code;
full derivation is not feasible without building a second validator), but
``PLAN_EXAMPLE`` exercises every documented feature and is round-tripped
through the real ``Plan`` parser by ``scripts/test_plan_schema.py``. If the
contract and the parser ever disagree, that test fails. Dynamic facts the
parser derives from code (the built-in static roots) are injected here from
their own single source, never restated.

The contract is not just documentation: ``validate_structure()`` derives
the DRAFT-TIME structural checks from the contract dict itself (unknown
keys, types, required fields — rules keyed to what the parser consumes,
verified by the same tests). Layering: the contract is the structural
authority for authored drafts (strict, fail-closed); ``Plan._validate()``
remains the semantic authority (references, cycles, dependency chains) and
the only gate on the file load path — legacy plans keep loading exactly as
they always did.

Every field documented here reflects what the parser ACTUALLY reads —
including permissive/lenient behaviors (unknown keys are ignored,
``avoid_report_if`` is not load-validated). Where reality is surprising
(e.g. ``scratchpad_max_chars`` is read top-level only, never from
``defaults``), the contract states the real behavior.
"""

import logging
from typing import Any, Dict, List

from ainara.framework.template_manager import default_template_context

logger = logging.getLogger(__name__)

CONTRACT_VERSION = "1"

# Built-in static roots, injected from their single source (never restated).
BUILTIN_STATIC_ROOTS = sorted(default_template_context())

PLAN_EXAMPLE = """\
# ======================================================================
# EXAMPLE — Conductor plan format (authoritative contract sample).
# The plan's identity is its .yaml filename stem. Step names must be
# simple identifiers (they are referenced by bindings and gates).
# ======================================================================
on_failure: notify            # on plan failure; any other value suppresses the notification
max_parallel: 3               # steps that may run simultaneously
scratchpad_max_chars: 20000   # TOP-LEVEL ONLY — never read from 'defaults'
language: en                  # seeds {{$language}} and agent user_context

defaults:                     # ONLY max_turns and execution_timeout are consumed
  max_turns: 15
  execution_timeout: 600

variables:                    # scalars only (str/int/float/bool); no {{$...}} chains
  city: Madrid

config_aliases:               # raw config paths, WITHOUT a leading '$'
  temperature_units: skills.orakle.weather.units

steps:
  fetch_weather:
    type: skill
    skill: weather            # capability id; existence checked at validate time
    params:
      location: "{{$city}}"
      units: "{{$temperature_units}}"
    execution_timeout: 120    # per-step override of the default

  summarize:
    type: agent
    goal: >
      Write a short morning briefing for {{$city}} on {{$current_date}},
      in {{$language}}. Use ONLY the forecast data below.
      Forecast: {{fetch_weather.response.forecast}}
    blueprint:
      name: "Morning Briefing Writer"
      system_message: >
        You are a concise briefing writer. Never invent numbers.
      allowed_skills: []      # capability ids this step may use; [] = no tools
      llm_providers: ["gemini/gemini-3.8-flash"]   # failover order; empty/absent = plan default
    max_turns: 8
    depends_on: [fetch_weather]

  save_briefing:
    type: skill
    skill: system_filewrite
    params:
      path: "~/briefings/{{$current_date}}.md"
      content: "{{summarize.response.briefing}}"
    depends_on: [summarize]
    avoid_step_if: "fetch_weather.response.service_unavailable"  # truthy path -> step skipped

avoid_report_if: "save_briefing.response.suppress_report"  # success only; suppresses the forensic report
"""

PLAN_CONTRACT: Dict[str, Any] = {
    "artifact": "conductor_plan",
    "syntax": "YAML single document; top-level mapping. Plan identity is the"
              " .yaml filename stem. Unknown top-level or step keys are"
              " silently ignored by the parser.",
    "top_level": {
        "steps": {
            "required": True,
            "type": "mapping of step_name -> step definition",
            "desc": "The DAG. Step names must be simple identifiers"
                    " (letters, digits, underscores) — they are referenced"
                    " by bindings and gates.",
        },
        "on_failure": {
            "required": False,
            "type": "str",
            "default": "notify",
            "desc": "'notify' sends a failure notification; ANY other value"
                    " suppresses it.",
        },
        "max_parallel": {
            "required": False,
            "type": "int",
            "default": 4,
            "desc": "Maximum steps running simultaneously.",
        },
        "scratchpad_max_chars": {
            "required": False,
            "type": "int",
            "default": 10000,
            "desc": "Per-step result size cap. TOP-LEVEL ONLY — a value"
                    " under 'defaults' is ignored.",
        },
        "language": {
            "required": False,
            "type": "str",
            "default": "en",
            "desc": "Seeds {{$language}} and the agent steps' user context.",
        },
        "defaults": {
            "required": False,
            "type": "mapping",
            "fields": ["max_turns", "execution_timeout"],
            "desc": "Step defaults. ONLY these two keys are consumed;"
                    " anything else under 'defaults' is ignored.",
        },
        "variables": {
            "required": False,
            "type": "mapping name -> scalar (str/int/float/bool)",
            "desc": "Static bindings referenced as {{$name}} or"
                    " {{$name.path}}. No {{$...}} chains inside values."
                    " Names must be simple identifiers and must not collide"
                    " with config_aliases names.",
        },
        "config_aliases": {
            "required": False,
            "type": "mapping name -> config path",
            "desc": "Live skill properties resolved from platform config at"
                    " run start. The target is a RAW config path WITHOUT a"
                    " leading '$' (e.g. skills.nexus.vendor.app.key). An"
                    " unresolvable path aborts the run before any step"
                    " executes.",
        },
        "avoid_report_if": {
            "required": False,
            "type": "str",
            "desc": "Dotted path into a step result (optional 'not ' prefix)."
                    " Evaluated ONLY on success; truthy suppresses the"
                    " forensic report. NOT validated at load time — an"
                    " invalid path degrades to generating the report anyway.",
        },
    },
    "step_common": {
        "depends_on": {
            "required": False,
            "type": "list of step names",
            "default": [],
            "desc": "DAG edges. The step waits for all of them. Referenced"
                    " steps must exist; cycles are rejected.",
        },
        "execution_timeout": {
            "required": False,
            "type": "int (seconds)",
            "default": 300,
            "desc": "Per-step execution bound.",
        },
        "avoid_step_if": {
            "required": False,
            "type": "str or list of str",
            "desc": "Skip gate: dotted path into ANOTHER step's result"
                    " ('<step>.<field>.<path>', optional 'not ' prefix). If"
                    " ANY resolved value is truthy, the step is skipped. The"
                    " referenced step must be in this step's dependency"
                    " chain.",
        },
    },
    "step_types": {
        "agent": {
            "required_fields": ["type", "goal"],
            "goal": {
                "type": "str",
                "desc": "Instruction for the LLM step. May use static and"
                        " dynamic references.",
            },
            "blueprint": {
                "required": False,
                "type": "mapping",
                "fields": {
                    "name": "display name",
                    "system_message": "agent persona; may use references",
                    "allowed_skills": "list of capability ids this step may"
                                      " use; absent/'*' = all, [] = none",
                    "llm_providers": "provider failover order; empty/absent"
                                     " = plan default",
                },
            },
            "max_turns": {
                "required": False,
                "type": "int",
                "default": 20,
                "desc": "Agent conversation-turn bound.",
            },
        },
        "skill": {
            "required_fields": ["type", "skill"],
            "skill": {
                "type": "capability id",
                "desc": "Must exist in the live capability roster (checked"
                        " at validate time).",
            },
            "params": {
                "required": False,
                "type": "mapping",
                "desc": "Capability arguments; scanned recursively for"
                        " references. See the capability's own annotations"
                        " for the accepted parameters.",
            },
        },
    },
    "bindings": {
        "static": {
            "syntax": "{{$name.path.to.key}}",
            "desc": "Resolved ONCE at run start. Root must be: a 'variables'"
                    " name, a 'config_aliases' name, a built-in root ("
                    + ", ".join(f"${{{b}}}" for b in BUILTIN_STATIC_ROOTS)
                    + "), or 'skills' (full config path). Unknown roots are"
                    " rejected at load time.",
            "scan_targets": "agent goals, agent blueprint system_message,"
                            " skill params (recursive).",
        },
        "dynamic": {
            "syntax": "{{step_name.field.path}}",
            "desc": "Path into another step's stored result, resolved at"
                    " execution time. Root must be an existing step AND in"
                    " the referencing step's dependency chain; at least one"
                    " field after the step name is required. Built-in values"
                    " (date/time/language) use the STATIC syntax instead.",
            "scan_targets": "same as static.",
        },
    },
    "includes": {
        "directive": "!include <target>  (own line, resolved before YAML parsing)",
        "relative": "Resolved against the plan file's directory; multi-pass"
                    " (an include may contain includes), depth-capped at 10.",
        "nexus_app": "'@vendor.bundle/relative/path' splices a file from an"
                     " installed or dev-registered Nexus app bundle.",
        "pattern": "Companion .inc files let a plan template keep user"
                   " personalization separate from updatable template bodies.",
    },
    "example": PLAN_EXAMPLE,
}

_MANUAL_TEMPLATE = """\
# Conductor plan format contract (v{version})

Authoritative format reference for Conductor plans — YAML artifacts the
Bureau Conductor executes as deterministic step DAGs. Compose plans against
this contract exactly; the validator rejects anything it does not accept.

## Top level

{top_level}

## Steps — common fields

{step_common}

## Step types

{step_types}

## Reference (binding) syntax

{bindings}

## !include directives

{includes}

## Built-in static roots

{builtins}

## Complete example

```yaml
{example}```
"""


def _render_field(name, spec, indent="  ") -> str:
    """Render one contract field spec as manual lines."""
    req = "required" if spec.get("required") else "optional"
    typ = spec.get("type", "")
    default = spec.get("default")
    lines = [f"{indent}- `{name}` ({typ}, {req}"
             + (f", default: {default}" if default is not None else "")
             + f"): {spec.get('desc', '')}"]
    fields = spec.get("fields")
    if isinstance(fields, list):
        lines.append(f"{indent}  Consumed keys: {', '.join(fields)}.")
    elif isinstance(fields, dict):
        for sub, sub_desc in fields.items():
            lines.append(f"{indent}  - `{sub}`: {sub_desc}")
    return "\n".join(lines)


def render_manual() -> str:
    """Project the contract into the LLM-facing format manual.

    Mechanical projection of PLAN_CONTRACT: section order and rendering
    live here, content lives in the contract — the manual cannot say
    something the contract does not.
    """
    c = PLAN_CONTRACT
    top = "\n".join(_render_field(k, v) for k, v in c["top_level"].items())
    common = "\n".join(
        _render_field(k, v) for k, v in c["step_common"].items()
    )

    type_lines = []
    for stype, spec in c["step_types"].items():
        req = ", ".join(f"`{f}`" for f in spec["required_fields"])
        type_lines.append(f"  - `type: {stype}` (requires {req}):")
        for fname in spec:
            if fname == "required_fields":
                continue
            type_lines.append(_render_field(fname, spec[fname], indent="    "))
    step_types = "\n".join(type_lines)

    bindings = "\n".join(
        f"  - **{kind}** — `{spec['syntax']}`\n    {spec['desc']}\n"
        f"    Scanned in: {spec['scan_targets']}"
        for kind, spec in c["bindings"].items()
    )

    inc = c["includes"]
    includes = (
        f"  - `{inc['directive']}`\n    Relative: {inc['relative']}\n"
        f"    Nexus apps: {inc['nexus_app']}\n    Pattern: {inc['pattern']}"
    )

    return _MANUAL_TEMPLATE.format(
        version=CONTRACT_VERSION,
        top_level=top,
        step_common=common,
        step_types=step_types,
        bindings=bindings,
        includes=includes,
        builtins=", ".join(f"${{{b}}}" for b in BUILTIN_STATIC_ROOTS),
        example=c["example"],
    )


def get_plan_schema() -> Dict[str, Any]:
    """The full schema payload served by Bureau's schema endpoint."""
    return {
        "contract_version": CONTRACT_VERSION,
        "contract": PLAN_CONTRACT,
        "manual": render_manual(),
    }


# ---------------------------------------------------------------------
# Contract-derived structural validation (draft-time layer)
# ---------------------------------------------------------------------

def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_type(value, type_desc: str) -> bool:
    """Check a value against a contract 'type' string (prefix-matched).
    None counts as absent (an empty YAML scalar), not a type error."""
    if value is None:
        return True
    if type_desc.startswith("int"):
        return _is_int(value)
    if type_desc.startswith("str") or type_desc.startswith("capability id"):
        return isinstance(value, str)
    if type_desc.startswith("mapping"):
        return isinstance(value, dict)
    if type_desc.startswith("list"):
        return isinstance(value, list)
    logger.warning(
        "Contract type '%s' not machine-checkable; skipping", type_desc
    )
    return True


def validate_structure(raw: Dict[str, Any]) -> List[str]:
    """Structural draft checks, DERIVED from PLAN_CONTRACT.

    Extending the contract extends the checks: unknown keys, field types,
    required fields and the documented key sets are read from the contract
    dict, so the validator cannot drift from what the contract teaches.
    Returns a list of error messages (empty = structurally clean). Value
    semantics (bindings, dependency chains, scalars' content) stay with
    Plan._validate — the semantic layer.
    """
    errors: List[str] = []
    top = PLAN_CONTRACT["top_level"]

    for key in raw:
        if key not in top:
            errors.append(
                f"unknown top-level key '{key}' — not in the plan contract"
                " (the parser would silently ignore it); remove it or fix"
                " the spelling"
            )
    for key, spec in top.items():
        if key not in raw:
            continue
        value = raw[key]
        if not _check_type(value, spec.get("type", "")):
            errors.append(
                f"'{key}' must be {spec['type']}, got"
                f" {type(value).__name__}"
            )

    # 'defaults' consumes only its documented keys
    defaults_spec = top["defaults"]
    known_defaults = set(defaults_spec.get("fields", []))
    if isinstance(raw.get("defaults"), dict):
        for key in raw["defaults"]:
            if key not in known_defaults:
                errors.append(
                    f"unknown key '{key}' under 'defaults' (only"
                    f" {', '.join(sorted(known_defaults))} are consumed);"
                    " if it is a real plan field it belongs at the TOP"
                    " LEVEL"
                )

    # steps: per-type key sets and required fields, derived from contract
    common_keys = {"type"} | set(PLAN_CONTRACT["step_common"].keys())
    type_specs = PLAN_CONTRACT["step_types"]
    type_keys = {
        stype: {f for f in spec if f != "required_fields"}
        for stype, spec in type_specs.items()
    }
    blueprint_keys = set(
        type_specs["agent"]["blueprint"].get("fields", {}).keys()
    )

    steps = raw.get("steps")
    if not isinstance(steps, dict):
        if "steps" in raw:
            errors.append("'steps' must be a mapping of step_name -> step")
        return errors

    for step_name, step in steps.items():
        label = f"step '{step_name}'"
        if not isinstance(step, dict):
            errors.append(f"{label} must be a mapping")
            continue
        stype = step.get("type")
        if stype not in type_keys:
            errors.append(
                f"{label} has unknown type '{stype}' — must be one of:"
                f" {', '.join(sorted(type_keys))}"
            )
            allowed = common_keys | set().union(*type_keys.values())
        else:
            allowed = common_keys | type_keys[stype]
            for req in type_specs[stype]["required_fields"]:
                if req not in step:
                    errors.append(f"{label} is missing required '{req}'")
        for key in step:
            if key not in allowed:
                errors.append(
                    f"{label} has unknown key '{key}' for type '{stype}'"
                    " (the parser would silently ignore it)"
                )
        for key, spec in PLAN_CONTRACT["step_common"].items():
            if key in step and not _check_type(step[key], spec.get("type", "")):
                errors.append(
                    f"{label}: '{key}' must be {spec['type']}"
                )
        for key in type_keys.get(stype, {}):
            spec = type_specs[stype].get(key, {})
            if isinstance(spec, dict) and key in step:
                if not _check_type(step[key], spec.get("type", "")):
                    errors.append(
                        f"{label}: '{key}' must be {spec.get('type')}"
                    )
        blueprint = step.get("blueprint")
        if isinstance(blueprint, dict):
            for key in blueprint:
                if key not in blueprint_keys:
                    errors.append(
                        f"{label}: unknown blueprint key '{key}' (known:"
                        f" {', '.join(sorted(blueprint_keys))})"
                    )
    return errors
