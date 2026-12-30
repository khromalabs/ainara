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

"""Trigger named Bureau agent routines — the detached heavy-work path.

This skill is a thin, deterministic relay over Bureau's named-routine
endpoints. A routine is a code-owned agent blueprint (see
ainara/bureau/routines.py): the conversation states the GOAL and the
routine carries the whole process in its blueprint — the model here
chooses WHICH routine and WHAT it should do, nothing else.

The canonical use is plan authoring: when the user describes a routine
they want automated, the plan_authoring routine is triggered detached —
the conversation stays free while the routine fetches the plan format,
composes, validates, saves and reports back through the notification
pipeline. The skill returns a spawn receipt (agent id) and never waits
for the routine to finish.

Triggering a routine spawns an autonomous agent process, so policy is
per-routine and lives in the CODE registry (ainara/bureau/routines.py):
each routine declares `triggerable_by_default`. The seed plan_authoring
routine is open by default — authoring must work dynamically from the
conversation (that is its whole point), it is not a powerful operation
(writes one plan file; a saved plan is not runnable until the plan
allowlist opts it in, and the direct system_plans path the conversation
already has is ungated). Routines that declare themselves powerful
opt into gating: they refuse until named in
`bureau.routines.allowed_routines`. Unset flag = gated, so a future
routine must consciously declare itself open — the reviewable decision
is the code review adding the entry, not a config edit after the fact.
`list` always works.
"""

import asyncio
import requests
from typing import Annotated, Any, Dict, List, Literal, Optional

from ainara.framework.config import config
from ainara.framework.skill import Skill


class SystemRoutines(Skill):
    """Trigger named Bureau agent routines via the Bureau API."""

    matcher_info = (
        "Use this skill to START a named background agent routine (for"
        " example, authoring a Conductor plan from the user's description)"
        " and to list which routines exist and which can be triggered."
        " The routine runs detached in Bureau and reports when done — this"
        " skill only triggers it and returns a receipt. NEVER route plan"
        " or routine creation to other capabilities (e.g. skill builders):"
        " a Conductor plan is a Bureau artifact, not a user skill — create"
        " it by triggering the plan_authoring routine here. Keywords:"
        " author a plan, create a plan, create a routine, build a plan,"
        " plan builder, background routine, spawn agent routine, list"
        " routines."
    )

    def __init__(self):
        super().__init__()
        self.base_url = config.get(
            "apis.bureau.url", "http://127.0.0.1:8010"
        )
        self.timeout = float(config.get("apis.bureau.timeout", 30))

    def _allowlist(self) -> List[str]:
        """Extra opt-in for routines NOT open by default.

        Routines declare `triggerable_by_default` in the code registry;
        this config list only ungates the ones that declared themselves
        powerful. It is not a general trigger allowlist — open routines
        (e.g. plan_authoring) need no config at all.
        """
        raw = config.get("bureau.routines.allowed_routines", []) or []
        return [str(r) for r in raw]

    @staticmethod
    def _resolve_triggerable(
        entries: List[Dict[str, Any]], allowlist: List[str]
    ) -> None:
        """Stamp each routine entry with its triggerable verdict, in place.

        Open by default (registry flag truthy) OR explicitly allowlisted.
        Missing flag = gated — a future routine must consciously declare
        itself open in the code registry.
        """
        for entry in entries:
            entry["triggerable"] = bool(
                entry.get("triggerable_by_default")
            ) or entry.get("name") in allowlist

    async def run(
        self,
        action: Annotated[
            Literal["list", "run"],
            "The routine operation. 'list' shows the named routines and"
            " which are triggerable. 'run' triggers one detached — it"
            " returns a receipt (agent id) immediately; the routine's"
            " completion report arrives through the notification pipeline.",
        ],
        routine_name: Annotated[
            Optional[str],
            "For 'run': the routine's name (from action='list', e.g."
            " 'plan_authoring').",
        ] = None,
        goal: Annotated[
            Optional[str],
            "For 'run': what the routine should do — the user's intent,"
            " stated fully (for plan_authoring: the routine the user"
            " wants, its purpose, steps and any constraints they gave).",
        ] = None,
    ) -> Dict[str, Any]:
        if action == "list":
            return await asyncio.to_thread(self._list_routines)

        if action == "run":
            if not routine_name:
                return {
                    "success": False,
                    "error": (
                        "The 'run' action requires 'routine_name' (from"
                        " action='list')."
                    ),
                }
            if not goal or not isinstance(goal, str):
                return {
                    "success": False,
                    "error": (
                        "The 'run' action requires 'goal': a complete"
                        " statement of what the routine should do, based"
                        " on what the user asked for."
                    ),
                }
            allowed = await asyncio.to_thread(self._fetch_routine_entries)
            if not isinstance(allowed, list):
                # Bureau unreachable / error — structured receipt, never
                # an exception escaping to the conversation.
                return allowed
            entry = next(
                (
                    e
                    for e in allowed
                    if e.get("name") == routine_name
                ),
                None,
            )
            if entry is None:
                return {
                    "success": False,
                    "error": (
                        f"Unknown routine '{routine_name}'. Use"
                        " action='list' to see available routines."
                    ),
                }
            self._resolve_triggerable([entry], self._allowlist())
            if not entry["triggerable"]:
                return {
                    "success": True,
                    "result": {
                        "triggered": False,
                        "refused": "not_triggerable",
                        "message": (
                            f"Routine '{routine_name}' declares itself"
                            " gated (not triggerable by default). Add it"
                            " to bureau.routines.allowed_routines in the"
                            " config to enable triggering."
                        ),
                    },
                }
            return await asyncio.to_thread(
                self._run_routine, routine_name, goal
            )

        # Unreachable with the current Literal, but fails closed if the
        # action enum ever grows without its handler.
        return {"success": False, "error": f"Unknown action '{action}'"}

    def _fetch_routine_entries(self):
        """GET the routine registry from Bureau (the code-owned source of
        truth for names, descriptions and per-routine trigger policy)."""
        try:
            r = requests.get(
                f"{self.base_url}/v1/routines", timeout=self.timeout
            )
        except requests.ConnectionError:
            return {
                "success": False,
                "error": f"Bureau not reachable at {self.base_url}. It"
                " hosts the routines; try again once Bureau is running.",
            }
        except requests.Timeout:
            return {
                "success": False,
                "error": f"Bureau timed out after {self.timeout}s",
            }
        if r.status_code != 200:
            return {
                "success": False,
                "error": f"Bureau returned HTTP {r.status_code}",
            }
        return r.json().get("routines", [])

    def _list_routines(self) -> Dict[str, Any]:
        entries = self._fetch_routine_entries()
        if not isinstance(entries, list):
            return entries  # structured Bureau error receipt
        self._resolve_triggerable(entries, self._allowlist())
        return {
            "success": True,
            "result": {
                "routines": entries,
                "gating_note": (
                    "Routines not triggerable by default require being"
                    " named in bureau.routines.allowed_routines."
                ),
            },
        }

    def _run_routine(self, routine_name: str, goal: str) -> Dict[str, Any]:
        try:
            r = requests.post(
                f"{self.base_url}/v1/routines/{routine_name}/run",
                json={"goal": goal},
                timeout=self.timeout,
            )
        except requests.ConnectionError:
            return {
                "error": f"Bureau not reachable at {self.base_url}. It hosts"
                " the routines; try again once Bureau is running."
            }
        except requests.Timeout:
            return {"error": f"Bureau timed out after {self.timeout}s"}
        if r.status_code != 202:
            detail = ""
            try:
                detail = r.json().get("error", "")
            except Exception:
                pass
            return {
                "error": (
                    f"Bureau returned HTTP {r.status_code} for routine"
                    f" '{routine_name}'"
                    + (f": {detail}" if detail else "")
                )
            }
        receipt = r.json()
        return {
            "success": True,
            "result": {
                "triggered": True,
                "routine": routine_name,
                "agent_id": receipt.get("agent_id"),
                "execution_timeout": receipt.get("execution_timeout"),
                "detached": True,
            },
        }
