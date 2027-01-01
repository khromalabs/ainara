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
process, outside every Orakle timebox. The skill returns a receipt (run id).
Closure is both pull (`status` for per-plan state, plus Bureau's forensic
report files under <logging.directory>/bureau/reports/) and push: the skill
schedules itself (default_schedule) to poll Bureau's status every minute and
reports terminal plan states (completed/failed/stopped) through the regular
scheduler → PyBridge notification pipeline, so a finished run reaches the
user as a profile-evaluated notification instead of relying on someone
asking. The poll diffs Bureau's per-plan `last_run` (which only changes when
a NEW run starts) against a persisted map, so each run notifies exactly once
and idle polls are silent (empty result → discarded by the notification
manager). Gated by bureau.plan_runner.notify: always | failure | never.

Some plans have real-world side effects, so running is OFF by default: a plan
must be named in `bureau.plan_runner.allowed_plans` before it can be triggered.
An unset allowlist refuses everything and says so; `list` and `status` stay
available, and with an empty allowlist the matcher is steered to advertise
only the observe surface (see __init__).
"""

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Annotated, Any, Dict, List, Literal, Optional

import requests

from ainara.framework.config import config, get_data_dir
from ainara.framework.skill import Skill

# Same guard agent_plans.save applies: a plan name can never carry a
# path component, so file access refuses traversal by construction.
PLAN_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class AssistantConductor(Skill):
    """Trigger and inspect Ainara Conductor plans via the Bureau API.

    Assistant-tier by audience (skills/assistant/): launching a plan is a
    user-proxy act — one explicit, user-conscious trigger — so plan
    orchestration is never reachable from agents or plan steps (the
    skill-audiences proposal); the deterministic launch paths outside the
    conversation are scheduler crons. Observation (list/status/read) is
    read-only and always available.
    """

    matcher_info = (
        "Use this skill to RUN a named Ainara automation plan (Conductor plan)"
        " on demand, to CANCEL one that is currently running, to list"
        " which plans exist and which are runnable, or to SHOW what a plan"
        " contains (its raw YAML). This is how"
        " a multi-step routine is executed as a whole rather than by calling its"
        " individual skills one at a time — it preserves the plan's step order and"
        " its safety gates. Keywords: run plan, run the routine, trigger"
        " automation, cancel plan, stop plan, conductor plan, list plans,"
        " what does the plan do, show plan contents."
    )

    def __init__(self):
        super().__init__()
        self.name = "conductor"
        self.logger = logging.getLogger(__name__)
        self.base_url = config.get(
            "apis.bureau.url", "http://127.0.0.1:8010"
        ).rstrip("/")
        self.timeout = float(config.get("apis.bureau.timeout", 30))
        # Scheduled completion watch: state file + one-minute poll so plan
        # completions reach the notification pipeline (see _poll).
        self.default_schedule = {
            "trigger": "interval",
            "minutes": 1,
            "kwargs": {"action": "poll"},
            "default": True,
        }
        self._watch_state_path = (
            Path(get_data_dir()) / "conductor_plan_watch.json"
        )
        self._watch_state: Dict[str, Any] = {}
        self._watch_loaded = False
        # Routing honesty: with an empty allowlist this skill cannot run
        # anything — it is an observe-only surface. Steer the matcher to
        # advertise exactly that instead of a capability whose `run`
        # always refuses (instance attribute shadows the class default).
        if not self._allowed():
            self.matcher_info = (
                "Use this skill to LIST the Ainara automation plans"
                " (Conductor plans) that exist, to CHECK their run status"
                " (idle/running/failed and the last run's result), or to"
                " SHOW what a plan contains (its raw YAML). Triggering"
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

    def _plans_dir(self) -> Optional[Path]:
        """The plans directory, derived from the loaded config file — the
        same derivation Bureau's Conductor and agent_plans use, so
        AINARA_CONFIG redirects all of them consistently."""
        if not config.config_file_path:
            return None
        return Path(config.config_file_path).parent / "bureau"

    def _read_plan(self, name: str) -> Dict[str, Any]:
        """One plan's raw YAML — what the plan actually does. Reads the
        plan file directly: the disk is the source of truth Bureau
        reloads from after every save."""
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
            # NOTE: "poll" is deliberately NOT in this Literal. The annotation
            # is the conversational menu (selection LLM + capability digest);
            # the scheduled watch (see _poll / module docstring) is a
            # framework-facing surface invoked by the scheduler directly, and
            # the scheduler never reads annotations. Advertising "poll" here
            # would only invite the model to route conversations to it.
            Literal["run", "list", "status", "cancel", "read"],
            "'list' the Conductor's plans and which are allowed to be triggered"
            " (read-only, always available); 'status' shows each plan's run"
            " state (idle/running/failed), last run and last failure"
            " (read-only, always available); 'read' returns one plan's raw"
            " YAML — what the plan actually does, step by step"
            " (read-only, always available); 'run' triggers one by name;"
            " 'cancel' stops a currently running plan (same allowlist as"
            " 'run').",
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
        if action == "poll":
            # Framework-facing surface (scheduler only): not in the advertised
            # Literal above — see the note there and the module docstring.
            return self._poll()

        if action == "read":
            # Read-only observation: not allowlist-gated (same tier as
            # list/status). The user asks what a plan does; the YAML is the
            # honest answer.
            if not plan:
                return {
                    "success": False,
                    "error": "action='read' needs a plan name. Use"
                             " action='list' to see existing plans.",
                }
            if not PLAN_NAME_RE.match(plan):
                return {
                    "success": False,
                    "error": (
                        "'plan' must be a snake_case identifier (letters,"
                        " digits, underscores) matching an existing plan"
                        " file."
                    ),
                }
            return await asyncio.to_thread(self._read_plan, plan)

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

        if action == "cancel":
            if not plan:
                return {
                    "cancelled": False,
                    "error": "action='cancel' needs a plan name. Use"
                             " action='status' to see what is running.",
                }
            if plan not in self._allowed():
                return self._refusal(plan)
            url = f"{self.base_url}/v1/conductor/plans/{plan}/cancel"
            try:
                r = requests.post(url, timeout=self.timeout)
            except requests.ConnectionError:
                return {
                    "cancelled": False,
                    "error": f"Bureau not reachable at {self.base_url}",
                    "reachable": False,
                }
            except requests.Timeout:
                return {
                    "cancelled": None,
                    "error": f"Bureau timed out after {self.timeout}s while"
                             " sending the cancel request.",
                }
            try:
                payload = r.json()
            except ValueError:
                payload = {"detail": r.text[:300]}
            if r.status_code == 200:
                return {
                    "cancelled": True,
                    "plan": plan,
                    "run_id": payload.get("run_id"),
                    "result": payload,
                    "note": "Cancel requested — in-flight steps are"
                            " terminated and the plan is marked stopped. The"
                            " stop is confirmed automatically by a"
                            " notification shortly.",
                }
            if r.status_code == 409:
                return {
                    "cancelled": False,
                    "plan": plan,
                    "skipped": "not_running",
                    "detail": payload,
                    "note": "Nothing to cancel — the plan is not currently"
                            " running.",
                }
            if r.status_code == 404:
                return {
                    "cancelled": False,
                    "plan": plan,
                    "error": f"Bureau does not know a plan called '{plan}'."
                             " It must be in the config's bureau/ plans"
                             " directory.",
                }
            return {
                "cancelled": False,
                "plan": plan,
                "status_code": r.status_code,
                "error": payload,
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
                            " in Bureau. Its completion is reported"
                            " automatically as a notification once it reaches a"
                            " terminal state; use action='status' for the live"
                            " state in the meantime."}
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

    # ------------------------------------------------------------------
    # Scheduled completion watch
    #
    # Each scheduled run diffs Bureau's per-plan `last_run` against the
    # persisted map. `last_run` is set when a run STARTS and never changes
    # afterwards, so a terminal state with an unseen last_run means "a run
    # finished and nobody reported it yet". Persisting at observation of a
    # TERMINAL state (never while running) makes each run emit at most one
    # event, and only once it is actually over.
    # ------------------------------------------------------------------
    def _load_watch_state(self) -> Dict[str, Any]:
        try:
            with open(self._watch_state_path) as f:
                state = json.load(f)
            return state if isinstance(state, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_watch_state(self) -> None:
        try:
            tmp = self._watch_state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._watch_state))
            tmp.replace(self._watch_state_path)
        except OSError as e:
            self.logger.error(
                f"Failed to persist conductor watch state: {e}"
            )

    def _poll(self) -> Dict[str, Any]:
        """One scheduled poll: report unseen terminal plan states.

        Mechanical facts only (plan, run start, state, failure detail); the
        notification pipeline's consolidator words them later. Idle/error
        polls return an empty `result` so the notification manager discards
        them and the user hears nothing.
        """
        status = self._get("/v1/conductor/status")
        if isinstance(status, dict) and status.get("error"):
            # Bureau down (or mid-restart): stay silent — pushing an error
            # every minute would be spam, and the next successful poll
            # still reports anything that finished meanwhile.
            return {"success": False, "result": [], "error": status["error"]}

        notify = str(config.get("bureau.plan_runner.notify", "always"))
        if not self._watch_loaded:
            # Load-once: the in-memory map is the source of truth afterwards,
            # so a failed state-file write cannot cause a re-notify storm.
            self._watch_state = self._load_watch_state()
            self._watch_loaded = True
        events: List[Dict[str, Any]] = []
        seen_terminal = False
        for plan, st in sorted(status.items()):
            if not isinstance(st, dict):
                continue
            state = st.get("state")
            last_run = st.get("last_run")
            if state not in ("idle", "failed", "stopped") or not last_run:
                # running/unknown, or never run (None): nothing to report.
                continue
            if self._watch_state.get(plan) == last_run:
                continue
            seen_terminal = True
            self._watch_state[plan] = last_run
            if notify == "never":
                continue
            if st.get("last_result") != "failed" and notify != "always":
                continue
            events.append({
                "id": f"{plan}:{last_run}",
                "plan": plan,
                "state": state,
                "result": st.get("last_result"),
                "run_started": last_run,
                "failure": st.get("last_failure"),
            })

        if seen_terminal:
            self._save_watch_state()
        # Non-empty `result` reaches the notification pipeline; an empty one
        # is discarded by its emptiness filter (silence by construction).
        return {"success": True, "result": events}
