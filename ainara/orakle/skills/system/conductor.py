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

"""Run and observe Ainara Conductor plans — the same plans the scheduler crons.

Why this exists: plans were reachable only from the CLI
(`scheduler.py --run-plan`), so a request for a routine a plan already covers
made the model call the individual skills itself instead. That bypasses the
plan machinery — the deterministic step order, the `avoid_step_if` gates and
the `avoid_if` interlocks between plans. The skills are the parts; the plan is
the assembly.

WHAT THIS DOES AND DOES NOT HAND THE LLM
----------------------------------------
It triggers a plan. It cannot compose one or reorder its steps, and it can only
override variables the plan itself declares. Every gate inside the plan still
applies. So the model chooses WHICH plan and WHICH declared inputs; the plan
itself remains deterministic.

It is a TRIGGER, not an executor: the DAG runs asynchronously in Bureau's own
process, outside every Orakle timebox. The skill returns a receipt (run id)
and nothing is delivered back into the conversation when the plan finishes —
closure is pull-only today: `status` for per-plan state, plus Bureau's
forensic report files (<logging.directory>/bureau/reports/). Push delivery of
job outcomes is a framework gap, tracked in
docs/proposals/conductor-jobs-surface.md.

Some plans have real-world side effects, so running is OFF by default: a plan
must be named in `bureau.plan_runner.allowed_plans` before it can be triggered.
An unset allowlist refuses everything and says so; `list` and `status` stay
available, and with an empty allowlist the matcher is steered to advertise
only the observe surface (see __init__).
"""

import logging
from typing import Annotated, Any, Dict, List, Literal, Optional

import requests

from ainara.framework.config import config
from ainara.framework.skill import Skill


class SystemConductor(Skill):
    """Trigger and inspect Ainara Conductor plans via the Bureau API."""

    matcher_info = (
        "Use this skill to RUN a named Ainara automation plan (Conductor plan) on"
        " demand, or to list which plans exist and which are runnable. This is how"
        " a multi-step routine is executed as a whole rather than by calling its"
        " individual skills one at a time — it preserves the plan's step order and"
        " its safety gates. Keywords: run plan, run the routine, trigger"
        " automation, conductor plan, list plans."
    )

    def __init__(self):
        super().__init__()
        self.name = "conductor"
        self.logger = logging.getLogger(__name__)
        self.base_url = config.get(
            "apis.bureau.url", "http://127.0.0.1:8010"
        ).rstrip("/")
        self.timeout = float(config.get("apis.bureau.timeout", 30))
        # Routing honesty: with an empty allowlist this skill cannot run
        # anything — it is an observe-only surface. Steer the matcher to
        # advertise exactly that instead of a capability whose `run`
        # always refuses (instance attribute shadows the class default).
        if not self._allowed():
            self.matcher_info = (
                "Use this skill to LIST the Ainara automation plans"
                " (Conductor plans) that exist, or to CHECK their run status"
                " (idle/running/failed and the last run's result). Triggering"
                " a plan from a conversation is disabled until plans are"
                " configured in bureau.plan_runner.allowed_plans. Keywords:"
                " list plans, plan status, automation status, conductor."
            )

    # ------------------------------------------------------------------
    def _allowed(self) -> List[str]:
        """Plans this skill may trigger. Empty = refuse everything.

        Deny-by-default on purpose. Some plans act on the outside world, so the operator
        opts each one in by name rather than the model being able to reach anything
        the Conductor happens to have loaded.
        """
        raw = config.get("bureau.plan_runner.allowed_plans", []) or []
        return [str(p) for p in raw]

    def _refusal(self, plan: str) -> Dict[str, Any]:
        allowed = self._allowed()
        if not allowed:
            return {
                "ran": False,
                "refused": "plan_runner_not_configured",
                "detail": (
                    "No plans are allowed to be triggered this way. Add them to"
                    " bureau.plan_runner.allowed_plans in ainara.yaml. Until"
                    " then this skill can only 'list' and 'status'."
                ),
            }
        return {
            "ran": False,
            "refused": "plan_not_allowed",
            "detail": (
                f"'{plan}' is not in bureau.plan_runner.allowed_plans."
                f" Allowed: {', '.join(allowed)}."
            ),
        }

    def _get(self, path: str):
        try:
            r = requests.get(f"{self.base_url}{path}", timeout=self.timeout)
        except requests.ConnectionError:
            return {
                "error": f"Bureau not reachable at {self.base_url}. It hosts the"
                " Conductor; start the scheduler (scripts/scheduler.py) which"
                " brings Bureau up.",
                "reachable": False,
            }
        except requests.Timeout:
            return {"error": f"Bureau timed out after {self.timeout}s"}
        try:
            return r.json()
        except ValueError:
            return {"error": f"Bureau returned non-JSON (HTTP {r.status_code})"}

    # ------------------------------------------------------------------
    async def run(
        self,
        action: Annotated[
            Literal["run", "list", "status"],
            "'list' the Conductor's plans and which are allowed to be triggered"
            " (read-only, always available); 'status' shows each plan's run"
            " state (idle/running/failed), last run and last failure"
            " (read-only, always available); 'run' triggers one by name.",
        ] = "list",
        plan: Annotated[
            Optional[str],
            "Plan name to run, as shown by 'list'. Must be listed in"
            " bureau.plan_runner.allowed_plans.",
        ] = None,
        variables: Annotated[
            Optional[Dict[str, Any]],
            "Overrides for the plan's own declared variables, for this run only"
            " (e.g. {\"city\": \"Bilbao\"}). Bureau refuses names the plan"
            " does not declare. Omit to use the plan's defaults.",
        ] = None,
        avoid_if: Annotated[
            Optional[List[str]],
            "Plan names that block this run if they are already executing.",
        ] = None,
    ) -> Dict[str, Any]:
        """Trigger or inspect a Conductor plan."""
        if action == "list":
            plans = self._get("/v1/conductor/plans")
            if isinstance(plans, dict) and plans.get("error"):
                return plans
            return {
                "plans": plans,
                "allowed_to_run": self._allowed(),
                "note": (
                    "Only plans in 'allowed_to_run' can be triggered from a"
                    " conversation; the rest are CLI/cron only."
                ),
            }

        if action == "status":
            status = self._get("/v1/conductor/status")
            if isinstance(status, dict) and status.get("error"):
                return status
            # Mechanical pass-through of Bureau-computed state facts, plus
            # the allowlist so runnable plans need no inference.
            return {
                "status": status,
                "allowed_to_run": self._allowed(),
                "note": (
                    "state is per plan: idle | running | failed | stopped."
                    " last_failure names the step and reason when the last"
                    " run failed. Full run detail is written to Bureau's"
                    " forensic reports (<logging.directory>/bureau/reports/)."
                ),
            }

        if not plan:
            return {"ran": False, "error": "action='run' needs a plan name."
                                           " Use action='list' to see them."}
        if plan not in self._allowed():
            return self._refusal(plan)

        body: Dict[str, Any] = {}
        if variables:
            body["variables"] = dict(variables)
        if avoid_if:
            body["avoid_if"] = list(avoid_if)

        url = f"{self.base_url}/v1/conductor/plans/{plan}/run"
        try:
            r = requests.post(url, json=body or None, timeout=self.timeout)
        except requests.ConnectionError:
            return {"ran": False, "error": f"Bureau not reachable at"
                                           f" {self.base_url}", "reachable": False}
        except requests.Timeout:
            # The Conductor accepts and runs asynchronously, so a timeout here says
            # nothing about whether the run started. Never imply it did not.
            return {
                "ran": None,
                "error": f"Bureau timed out after {self.timeout}s. The run may have"
                         " STARTED — check the plan's status before retrying, or a"
                         " retry could run it twice.",
            }

        try:
            payload = r.json()
        except ValueError:
            payload = {"detail": r.text[:300]}

        if r.status_code in (200, 202):
            run_id = (payload.get("run_id")
                      if isinstance(payload, dict) else None)
            return {"ran": True, "plan": plan, "variables": variables,
                    "run_id": run_id,
                    "status_code": r.status_code, "result": payload,
                    "note": "Triggered only — the plan now runs asynchronously"
                            " in Bureau and nothing is delivered back into the"
                            " conversation when it finishes. Check with"
                            " action='status'; the full run report lands in"
                            " <logging.directory>/bureau/reports/."}
        if r.status_code == 409:
            # Conflict is the interlock doing its job, not a failure.
            return {"ran": False, "plan": plan, "skipped": "conflict",
                    "detail": payload,
                    "note": "Already running, or blocked by avoid_if. This is the"
                            " overlap guard working — do not retry immediately."}
        if r.status_code == 400:
            return {"ran": False, "plan": plan, "error": payload}
        if r.status_code == 404:
            return {"ran": False, "plan": plan,
                    "error": f"Bureau does not know a plan called '{plan}'. It"
                             " must be in the config's bureau/ plans directory."}
        return {"ran": False, "plan": plan, "status_code": r.status_code,
                "error": payload}
