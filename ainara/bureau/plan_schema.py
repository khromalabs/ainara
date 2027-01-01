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

"""The authoritative Conductor plan format contract — loader, projection
and draft-time validator.

The contract DATA lives in ``resources/contracts/bureau.plan.yml`` (a
declarative artifact with the standard envelope: ``contract_version`` +
``owner`` — see ``docs/architecture/contracts.md``). This module is the
OWNING CODE for that contract: it loads the file, injects code-derived
facts at the documented ``{builtin_static_roots}`` token (dynamic truth
comes from code at load time — the file never restates it), projects the
LLM-facing manual, and enforces the contract-derived structural checks.
The manual skeleton lives in ``ainara/templates/bureau.plan.manual.mu``
(rendered via TemplateManager with raw tags — the projection's own
data/code split).
Every consumer that needs to author, check or teach the format
(plan-authoring agents, the ``system_plans`` skill, docs) derives it from
here via ``get_plan_schema()`` — served mechanically by Bureau's
``GET /v1/conductor/plans/schema`` — so no second copy of the format
knowledge can drift.

Honesty mechanism: the contract is curated (the parser is imperative
code; full derivation is not feasible without building a second
validator), but the contract's example plan is round-tripped through the
real ``Plan`` parser by ``scripts/test_plan_schema.py``. If the contract
and the parser ever disagree, that test fails.

Layering: the contract is the structural authority for authored drafts
(strict, fail-closed); ``Plan._validate()`` remains the semantic
authority (references, cycles, dependency chains) and the only gate on
the file load path — legacy plans keep loading exactly as they always
did.

Every field documented in the contract reflects what the parser ACTUALLY
reads — including permissive/lenient behaviors (unknown keys are ignored,
``avoid_report_if`` is not load-validated). Where reality is surprising
(e.g. ``scratchpad_max_chars`` is read top-level only, never from
``defaults``), the contract states the real behavior.
"""

import logging
import sys
from pathlib import Path
from typing import Any, Dict, List

import yaml

from ainara.framework.template_manager import (
    TemplateManager,
    default_template_context,
)

logger = logging.getLogger(__name__)

# Built-in static roots, injected from their single source (never restated).
BUILTIN_STATIC_ROOTS = sorted(default_template_context())

# Token the contract file uses where code-derived facts are stamped in.
_BUILTIN_TOKEN = "{builtin_static_roots}"

_CONTRACT_RELPATH = Path("resources") / "contracts" / "bureau.plan.yml"


def _contract_path() -> Path:
    """Locate ``bureau.plan.yml``.

    Packaged builds ship ``resources/`` under ``sys._MEIPASS``; source
    checkouts resolve it from this file's repo root (same anchor Bureau's
    server uses), with cwd variants as a last resort.
    """
    candidates = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(
            Path(sys._MEIPASS) / _CONTRACT_RELPATH
        )
    root = Path(__file__).resolve().parents[2]
    candidates.extend(
        [
            root / _CONTRACT_RELPATH,
            Path.cwd() / _CONTRACT_RELPATH,
            Path.cwd().parent / _CONTRACT_RELPATH,
        ]
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate
    raise FileNotFoundError(
        "plan format contract not found (looked in: "
        + ", ".join(str(c) for c in candidates)
        + ")"
    )


def _stamp_builtins(node: Any) -> Any:
    """Replace the builtins token with code-derived roots, recursively.

    The single dynamic fact this contract needs is injected by the loader
    wherever the documented token appears — the contract file itself
    stays pure static data.
    """
    if isinstance(node, str) and _BUILTIN_TOKEN in node:
        return node.replace(
            _BUILTIN_TOKEN,
            ", ".join("${{{}}}".format(b) for b in BUILTIN_STATIC_ROOTS),
        )
    if isinstance(node, dict):
        return {k: _stamp_builtins(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_stamp_builtins(v) for v in node]
    return node


with open(_contract_path(), encoding="utf-8") as _contract_file:
    _raw_contract = yaml.safe_load(_contract_file)

CONTRACT_VERSION = str(_raw_contract["contract_version"])

# Envelope stays inside the served payload: the contract describes itself.
PLAN_CONTRACT: Dict[str, Any] = _stamp_builtins(_raw_contract)

# Manual skeleton: ainara/templates/bureau.plan.manual.mu — the data/code
# split applies to the projection too; only rendering logic lives here.
_MANUAL_TEMPLATE_MANAGER = None


def _manual_template_manager():
    """Lazily build the TemplateManager (avoids import-time side effects)."""
    global _MANUAL_TEMPLATE_MANAGER
    if _MANUAL_TEMPLATE_MANAGER is None:
        _MANUAL_TEMPLATE_MANAGER = TemplateManager()
    return _MANUAL_TEMPLATE_MANAGER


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
    something the contract does not. The skeleton is
    ainara/templates/bureau.plan.manual.mu (raw Mustache tags).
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

    return _manual_template_manager().render(
        "bureau.plan.manual",
        {
            "version": CONTRACT_VERSION,
            "top_level": top,
            "step_common": common,
            "step_types": step_types,
            "bindings": bindings,
            "includes": includes,
            "builtins": ", ".join(
                f"${{{b}}}" for b in BUILTIN_STATIC_ROOTS
            ),
            "example": c["example"],
        },
    ).lstrip("\n")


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
