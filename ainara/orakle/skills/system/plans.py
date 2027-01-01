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

"""Manage Conductor plan artifacts via the Bureau API.

This skill is a thin, deterministic relay over Bureau's plan-artifact
endpoints — the same shape as the conductor trigger skill. It owns NO
format knowledge: the plan format's single authority is Bureau's schema
endpoint (backed by resources/contracts/bureau.plan.yml via
ainara/bureau/plan_schema.py), and this skill surfaces
it verbatim.

WHAT THIS SKILL DOES NOT DO
---------------------------
It never composes, edits or judges plan YAML beyond what Bureau reports.
Drafting is agent-tier work: a plan-authoring agent fetches the
authoritative format via action='schema' BEFORE composing, validates
drafts with action='check', and persists with action='save' (both landing
in later phases). Any implementation that puts drafting inside this skill
re-creates the skillbuilder anti-pattern.

Growth path (plan-builder proposal): schema/check/save/list/read landed;
next: patch ergonomics and the background authoring routine.
"""

import asyncio
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Annotated, Any, Dict, Literal, Optional

import requests

from ainara.framework.config import config
from ainara.framework.skill import Skill

# Plan identity = filename stem. Strictly a simple identifier: it is also a
# path component, so this refuses traversal ('..', separators) by
# construction.
PLAN_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class SystemPlans(Skill):
    """Serve the authoritative Conductor plan format contract.

    Returns the plan format manual (curated contract, mechanically verified
    against the real parser) so any author of plan YAML — an agent routine,
    the conversation, or a human — grounds itself in exactly the format the
    Bureau Conductor accepts. This skill deliberately contains no format
    knowledge of its own and performs no drafting; composition is agent-tier
    work (see the plan-builder proposal).
    """

    matcher_info = (
        "Use this skill to retrieve the AUTHORITATIVE FORMAT CONTRACT for"
        " Ainara Conductor plans (automation routines) — required grounding"
        " before composing, checking or modifying any plan YAML. It does not"
        " execute plans (that is the conductor skill) and does not draft"
        " plans itself. Keywords: plan format, plan schema, plan contract,"
        " how to write a plan, conductor plan structure."
    )

    def __init__(self):
        super().__init__()
        self.logger = logging.getLogger(__name__)
        self.base_url = config.get(
            "apis.bureau.url", "http://127.0.0.1:8010"
        ).rstrip("/")
        self.timeout = float(config.get("apis.bureau.timeout", 30))

    async def run(
        self,
        action: Annotated[
            Literal["schema", "check", "save", "list", "read"],
            "The artifact operation to perform. 'schema' returns the"
            " authoritative plan format contract: fetch it BEFORE composing"
            " or modifying any plan YAML. 'check' validates a plan draft"
            " without persisting it. 'save' validates and PERSISTS a draft"
            " (refuses to replace an existing plan unless 'overwrite' is"
            " true, which may only be set after stating it to the user),"
            " then reloads Bureau so the plan is runnable. 'list' shows the"
            " plans on disk. 'read' returns one plan's raw YAML.",
        ],
        name: Annotated[
            Optional[str],
            "Plan name (becomes <name>.yaml); snake_case identifier. Used"
            " by 'check' (validation messages), 'save' and 'read'.",
        ] = None,
        yaml_text: Annotated[
            Optional[str],
            "The complete plan YAML document ('check' and 'save'). Must"
            " follow the format from action='schema' exactly.",
            "verbatim",
        ] = None,
        overwrite: Annotated[
            bool,
            "For 'save': replace an existing plan. Only set true after the"
            " user has agreed to replace that specific plan.",
        ] = False,
    ) -> Dict[str, Any]:
        if action == "schema":
            return await asyncio.to_thread(self._fetch_schema)
        if action == "check":
            if not isinstance(yaml_text, str) or not yaml_text.strip():
                return self._missing_draft_error()
            return await asyncio.to_thread(
                self._check_draft, yaml_text, name
            )
        if action == "save":
            if not isinstance(name, str) or not PLAN_NAME_RE.match(name):
                return {
                    "success": False,
                    "error": (
                        "The 'save' action requires 'name': a snake_case"
                        " identifier (letters, digits, underscores) that"
                        " becomes the plan file <name>.yaml."
                    ),
                }
            if not isinstance(yaml_text, str) or not yaml_text.strip():
                return self._missing_draft_error()
            return await asyncio.to_thread(
                self._save_plan, name, yaml_text, bool(overwrite)
            )
        if action == "list":
            return await asyncio.to_thread(self._list_plans)
        if action == "read":
            if not isinstance(name, str) or not PLAN_NAME_RE.match(name):
                return {
                    "success": False,
                    "error": (
                        "The 'read' action requires 'name': the plan's"
                        " snake_case identifier."
                    ),
                }
            return await asyncio.to_thread(self._read_plan, name)
        # Unreachable with the current Literal, but fails closed if the
        # action enum ever grows without its handler.
        return {"success": False, "error": f"Unknown action '{action}'"}

    def _missing_draft_error(self) -> Dict[str, Any]:
        return {
            "success": False,
            "error": (
                "This action requires 'yaml_text' (the complete plan YAML"
                " draft). Fetch the format first with action='schema'."
            ),
        }

    def _plans_dir(self) -> Optional[Path]:
        """The plans directory, derived from the loaded config file — the
        same derivation Bureau's Conductor uses, so AINARA_CONFIG redirects
        both consistently."""
        if not config.config_file_path:
            return None
        return Path(config.config_file_path).parent / "bureau"

    def _allowlisted(self, name: str) -> bool:
        allowlist = config.get("bureau.plan_runner.allowed_plans", []) or []
        return name in allowlist

    def _check_draft(self, yaml_text: str, name: Optional[str]) -> Dict[str, Any]:
        url = f"{self.base_url}/v1/conductor/plans/validate"
        try:
            r = requests.post(
                url,
                json={"text": yaml_text, "name": name},
                timeout=self.timeout,
            )
        except requests.ConnectionError:
            return {
                "success": False,
                "error": (
                    f"Bureau not reachable at {self.base_url}. It hosts plan"
                    " validation; drafts cannot be checked without it."
                ),
            }
        except requests.Timeout:
            return {
                "success": False,
                "error": f"Bureau timed out validating the draft ({url}).",
            }
        if r.status_code != 200:
            return {
                "success": False,
                "error": (
                    f"Bureau returned HTTP {r.status_code} for the draft"
                    f" validation request ({url})."
                ),
            }
        payload = r.json()
        return {"success": True, "result": payload}

    def _fetch_schema(self) -> Dict[str, Any]:
        url = f"{self.base_url}/v1/conductor/plans/schema"
        try:
            r = requests.get(url, timeout=self.timeout)
        except requests.ConnectionError:
            return {
                "success": False,
                "error": (
                    f"Bureau not reachable at {self.base_url}. It hosts the"
                    " authoritative plan format contract; without it no plan"
                    " can be authored or validated."
                ),
            }
        except requests.Timeout:
            return {
                "success": False,
                "error": f"Bureau timed out serving the plan schema ({url}).",
            }
        if r.status_code != 200:
            return {
                "success": False,
                "error": (
                    f"Bureau returned HTTP {r.status_code} for the plan"
                    f" schema request ({url})."
                ),
            }
        payload = r.json()
        return {
            "success": True,
            "result": {
                "contract_version": payload.get("contract_version"),
                # The manual is the LLM-facing projection; the full
                # structured contract stays at the endpoint for programmatic
                # consumers. One copy of the knowledge, two projections.
                "manual": payload.get("manual"),
            },
        }

    def _save_plan(
        self, name: str, yaml_text: str, overwrite: bool
    ) -> Dict[str, Any]:
        """The save transaction: validate -> refuse-if-exists -> atomic
        write -> reload. Fail-closed: nothing reaches disk unless every
        validation layer passes."""
        # 1. Validate through Bureau (all layers).
        checked = self._check_draft(yaml_text, name)
        if not checked.get("success"):
            return checked
        validation = checked["result"]
        if not validation.get("valid"):
            return {
                "success": True,
                "result": {
                    "saved": False,
                    "valid": False,
                    "errors": validation.get("errors", []),
                },
            }

        plans_dir = self._plans_dir()
        if plans_dir is None:
            return {
                "success": False,
                "error": (
                    "Cannot locate the plans directory: no config file path"
                    " is set. Plans persist next to the ainara config"
                    " (as <config dir>/bureau/<name>.yaml)."
                ),
            }
        plans_dir.mkdir(parents=True, exist_ok=True)
        target = plans_dir / f"{name}.yaml"

        # 2. Refuse-if-exists unless overwrite was consented.
        if target.exists() and not overwrite:
            return {
                "success": True,
                "result": {
                    "saved": False,
                    "refused": "exists",
                    "path": str(target),
                    "message": (
                        f"Plan '{name}' already exists at {target}. To"
                        " replace it, state the replacement to the user and"
                        " retry with overwrite=true."
                    ),
                },
            }

        # 3. Atomic write (temp file in the same directory + rename) so a
        # crash or concurrent reload never sees a half-written plan.
        try:
            fd, tmp_path = tempfile.mkstemp(
                dir=str(plans_dir), prefix=f".{name}.", suffix=".tmp"
            )
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(yaml_text)
            os.replace(tmp_path, target)
        except OSError as e:
            return {
                "success": False,
                "error": f"Could not write plan file {target}: {e}",
            }

        # 4. Reload Bureau so the running Conductor picks it up.
        reloaded = False
        reload_receipt = None
        try:
            r = requests.post(
                f"{self.base_url}/v1/conductor/reload-plans",
                timeout=self.timeout,
            )
            if r.status_code == 200:
                reload_receipt = r.json()
                reloaded = True
            else:
                reload_receipt = {
                    "error": f"HTTP {r.status_code} from reload request"
                }
        except (requests.ConnectionError, requests.Timeout) as e:
            reload_receipt = {"error": f"Bureau not reachable: {e}"}

        result = {
            "saved": True,
            "path": str(target),
            "allowlisted": self._allowlisted(name),
            "reloaded": reloaded,
        }
        if not reloaded:
            # Written but not loaded: the receipt says so mechanically rather
            # than claiming success silently. A later reload (or the next
            # Bureau start) picks it up.
            result["warning"] = (
                f"Plan file written but Bureau did not reload it"
                f" ({reload_receipt}). The plan is NOT runnable until a"
                " reload succeeds (restart Bureau, or retry the save)."
            )
        if reload_receipt is not None:
            result["reload"] = reload_receipt
        if not result["allowlisted"]:
            result["allowlist_note"] = (
                "This plan is NOT in bureau.plan_runner.allowed_plans, so it"
                " cannot be triggered yet. Add it to that config list to"
                " enable triggering."
            )
        return {"success": True, "result": result}

    def _list_plans(self) -> Dict[str, Any]:
        plans_dir = self._plans_dir()
        if plans_dir is None or not plans_dir.exists():
            return {
                "success": True,
                "result": {
                    "plans": [],
                    "note": "No plans directory found (no plans saved yet).",
                },
            }
        plans = []
        for filepath in sorted(plans_dir.glob("*.yaml")):
            name = filepath.stem
            plans.append(
                {
                    "name": name,
                    "path": str(filepath),
                    "allowlisted": self._allowlisted(name),
                }
            )
        return {
            "success": True,
            "result": {
                "plans": plans,
                "allowlist_config_key": "bureau.plan_runner.allowed_plans",
            },
        }

    def _read_plan(self, name: str) -> Dict[str, Any]:
        plans_dir = self._plans_dir()
        if plans_dir is None:
            return {
                "success": False,
                "error": "Cannot locate the plans directory (no config file"
                " path set).",
            }
        target = plans_dir / f"{name}.yaml"
        if not target.exists():
            return {
                "success": True,
                "result": {
                    "found": False,
                    "message": (
                        f"No plan file at {target}. Use action='list' to see"
                        " existing plans."
                    ),
                },
            }
        try:
            text = target.read_text(encoding="utf-8")
        except OSError as e:
            return {
                "success": False,
                "error": f"Could not read plan file {target}: {e}",
            }
        return {
            "success": True,
            "result": {
                "found": True,
                "name": name,
                "path": str(target),
                "raw_yaml": text,
            },
        }
