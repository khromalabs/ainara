# Copyright (C) 2025 Rubén Gómez - khromalabs.org
#
# This file is part of Ainara.
#
# Ainara is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Ainara is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Ainara.  If not, see <https://www.gnu.org/licenses/>.

"""Meta-skill: authors new Conductor plans from a natural-language description.

The drafting is agent-tier work (docs/proposals/plan-builder.md §3.6): this
skill is a thin deterministic relay that composes Bureau primitives only —

- ``GET /v1/conductor/plans/schema`` — the format contract, fetched live at
  spawn (single-copy authority; this skill carries no format knowledge),
- ``POST /v1/agents`` — a detached authoring agent. Its blueprint declares
  ``capability_view: 'authoring'`` (the ID-full capability roster — the
  vocabulary it must write into plan steps) while ``allowed_skills`` stays
  restricted to ``agent_plans``, whose ``check``/``save`` actions are the
  mechanical loop. Validate-before-write is code-resident in ``save``; the
  prompt only teaches the workflow.

Background by design: ``build`` returns a receipt and completion reaches the
user through the notification pipeline — the same pattern as
assistant_plan_conductor's plan watch (one-minute scheduled poll; idle polls are
silent, terminal states report exactly once). The skill never drafts, never
blocks the conversation waiting, and never launches plans (that is
assistant_plan_conductor, on the user's explicit request).

Ships disabled by default (meta-skill doctrine, the skillbuilder precedent):
enablement is a framework-level concern — ``skills.enabled`` or the wizard.
"""

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Dict, List, Literal, Optional

import requests

from ainara.framework.config import config, get_data_dir
from ainara.framework.skill import Skill

# Same guard agent_plans.save applies: a plan name can never carry a
# path component, so file access refuses traversal by construction.
PLAN_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class AssistantPlanBuilder(Skill):
    """Author new Conductor plans (automation routines) from a plain
    language description, or apply a change to an existing one.

    'build' spawns a background authoring agent that drafts the plan YAML
    against the authoritative format contract, validates it and saves it.
    'edit' does the same over an existing plan file: the agent grounds in
    the current YAML, applies only the requested change, revalidates and
    saves with overwrite. The conversation stays free; the outcome is
    reported automatically as a notification. Launching the finished plan
    is a separate step (assistant_plan_conductor, on the user's explicit
    request) — never part of authoring.

    Assistant-tier by audience (skills/assistant/): spawning an authoring
    agent is a user-proxy act — one explicit, user-conscious trigger — so
    it is never reachable from agents or plan steps (the skill-audiences
    proposal; the recursion hazard it dissolves).

    Behavioral rules:
    - 'build' requires 'description': what the routine should do, in the
      user's own words. It never takes plan YAML — drafts are the
      authoring agent's job.
    - 'edit' requires 'plan_name' (an existing plan) and 'change_request'
      in the user's own words. Requesting the change IS the overwrite
      consent; no separate confirmation gate.
    - 'status' and 'cancel' operate on the 'authoring_id' that 'build'
      or 'edit' returns.
    - Do not poll 'status' in a loop; completion is reported on its own.
    """

    enabled_by_default = False

    matcher_info = (
        "Use this skill when the user asks to CREATE a new automation plan"
        " (Conductor plan) or routine from a description — e.g. 'create a"
        " plan that every morning...' or 'build me an automation that...' —"
        " or to CHANGE an existing plan ('make the morning plan also...')."
        " It starts a background authoring agent that writes and validates"
        " the plan file; the result is reported as a notification when"
        " ready. Not for RUNNING plans (that is the assistant_plan_conductor"
        " skill). Keywords: create plan, build automation, author routine,"
        " change plan, modify plan, plan builder."
    )

    advice = (
        "Starts a background agent that writes and saves plan files to your"
        " plans directory. It does not execute anything: a finished plan"
        " runs only when you ask for it (or enroll it in a schedule)."
    )

    def __init__(self):
        super().__init__()
        self.name = "plan_builder"
        self.logger = logging.getLogger(__name__)
        self.base_url = config.get(
            "apis.bureau.url", "http://127.0.0.1:8010"
        ).rstrip("/")
        self.timeout = float(config.get("apis.bureau.timeout", 30))
        # Scheduled completion watch: state file + one-minute poll so
        # authoring outcomes reach the notification pipeline (see _poll).
        self.default_schedule = {
            "trigger": "interval",
            "minutes": 1,
            "kwargs": {"action": "poll"},
            "default": True,
        }
        self._watch_state_path = (
            Path(get_data_dir()) / "plan_builder_watch.json"
        )
        self._watch_state: Dict[str, Any] = {}
        self._watch_loaded = False

    # ------------------------------------------------------------------
    def _unreachable(self) -> Dict[str, Any]:
        return {
            "error": (
                f"Bureau not reachable at {self.base_url}. It hosts the"
                " authoring agents; ensure the Bureau service is running."
            ),
            "reachable": False,
        }

    def _get(self, path: str) -> Dict[str, Any]:
        try:
            r = requests.get(
                f"{self.base_url}{path}", timeout=self.timeout
            )
        except requests.ConnectionError:
            return self._unreachable()
        except requests.Timeout:
            return {"error": f"Bureau timed out after {self.timeout}s"}
        try:
            return r.json()
        except ValueError:
            return {
                "error": (
                    f"Bureau returned non-JSON (HTTP {r.status_code})"
                )
            }

    def _post(self, path: str, payload: dict):
        """POST JSON; returns (status_code, body-or-error-dict).

        A None status_code means the request never reached Bureau."""
        try:
            r = requests.post(
                f"{self.base_url}{path}", json=payload,
                timeout=self.timeout,
            )
        except requests.ConnectionError:
            return None, self._unreachable()
        except requests.Timeout:
            return None, {"error": f"Bureau timed out after {self.timeout}s"}
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, {
                "error": (
                    f"Bureau returned non-JSON (HTTP {r.status_code})"
                )
            }

    # ------------------------------------------------------------------
    # Plan file access (edit grounding)
    # ------------------------------------------------------------------
    def _plans_dir(self) -> Optional[Path]:
        """The plans directory, derived from the loaded config file — the
        same derivation Bureau's Conductor and agent_plans use, so
        AINARA_CONFIG redirects all of them consistently."""
        if not config.config_file_path:
            return None
        return Path(config.config_file_path).parent / "bureau"

    def _read_plan_text(self, name: str):
        """(found, payload) for edit grounding. ``name`` must match the
        plan-name pattern — the same guard agent_plans.save applies, so a
        name can never carry path components."""
        if not PLAN_NAME_RE.match(name):
            return False, (
                "'name' must be a snake_case identifier (letters, digits,"
                " underscores) that matches an existing plan file."
            )
        plans_dir = self._plans_dir()
        if plans_dir is None:
            return False, (
                "Cannot locate the plans directory (no config file path"
                " set)."
            )
        target = plans_dir / f"{name}.yaml"
        if not target.exists():
            return False, (
                f"No plan file '{name}' (looked at {target}). The"
                " assistant_plan_conductor 'list' action shows existing plans."
            )
        try:
            return True, target.read_text(encoding="utf-8")
        except OSError as e:
            return False, f"Could not read plan file {target}: {e}"

    # ------------------------------------------------------------------
    # Authoring blueprint
    # ------------------------------------------------------------------
    def _authoring_system_message(
        self,
        manual: str,
        plan_name: Optional[str],
        current_yaml: Optional[str] = None,
    ) -> str:
        """Compose the authoring agent's system message.

        Mechanical composition only: the contract manual is fetched live
        from Bureau (never restated here) and the workflow teaches the
        skill calls whose discipline is enforced code-resident in
        agent_plans.save anyway. With ``current_yaml`` the message becomes
        an EDIT session: the agent grounds in the existing file and
        applies only the requested change (overwrite consented by the
        user's explicit change request).
        """
        if plan_name:
            name_rule = (
                f"The plan's file name must be '{plan_name}'"
                " (user-requested)."
            )
        else:
            name_rule = (
                "Derive a concise snake_case plan file name from the"
                " routine's purpose."
            )
        if current_yaml:
            return (
                "You are a Conductor plan editor. Apply the requested"
                " change to the EXISTING plan below and save the updated"
                " file.\n\n"
                "FORMAT CONTRACT (authoritative — compose against exactly"
                " this, invent nothing):\n\n"
                f"{manual}\n\n"
                f"CURRENT PLAN FILE ({plan_name}.yaml) — the source to"
                " edit; keep everything the change does not touch"
                " byte-identical:\n\n"
                f"{current_yaml}\n\n"
                "WORKFLOW (each step is a mechanical skill call):\n"
                "1. Apply ONLY the requested change to the current YAML."
                " If it already satisfies the request, validate and save it"
                " unchanged rather than restructuring.\n"
                "2. Validate every draft with agent_plans action='check'"
                " before saving; fix every reported error and re-check until"
                " valid.\n"
                "3. Save with agent_plans action='save': the plan file name"
                " in the 'name' parameter, the complete YAML in a"
                " ```yaml_text fenced block (it is carried byte-exact to the"
                " validator), and overwrite=true — the user explicitly"
                " requested this change to the existing plan, so that"
                " consent is already given.\n"
                "4. Finish with a short factual summary: plan name,"
                " validation outcome, saved file path, and the reload"
                " outcome from the save receipt.\n\n"
                "RULES:\n"
                "- Never attempt to run the plan: launching is a separate"
                " surface (the assistant_plan_conductor skill, on the user's"
                " explicit request).\n"
            )
        return (
            "You are a Conductor plan author. Turn the goal into one"
            " complete, valid plan YAML file and save it.\n\n"
            "FORMAT CONTRACT (authoritative — compose against exactly"
            " this, invent nothing):\n\n"
            f"{manual}\n\n"
            "WORKFLOW (each step is a mechanical skill call):\n"
            "1. Compose the complete plan YAML against the contract"
            " above. Only use capability ids exactly as written in your"
            " capability roster.\n"
            "2. Validate every draft with agent_plans action='check'"
            " before saving; fix every reported error and re-check until"
            " valid.\n"
            "3. Save with agent_plans action='save': the plan file name"
            " goes in the 'name' parameter and the complete YAML in a"
            " ```yaml_text fenced block (it is carried byte-exact to the"
            " validator).\n"
            "4. Finish with a short factual summary: plan name, validation"
            " outcome, saved file path, and the reload outcome from the"
            " save receipt.\n\n"
            "RULES:\n"
            "- Never attempt to run the plan: launching is a separate"
            " surface (the assistant_plan_conductor skill, on the user's"
            " explicit request).\n"
            f"- {name_rule}\n"
        )

    def _spawn(
        self,
        blueprint: Dict[str, Any],
        goal: str,
        track_description: str,
    ) -> Dict[str, Any]:
        """POST the detached authoring agent and start tracking it.
        Shared by 'build' and 'edit'; returns the spawn receipt or a
        failure dict."""
        max_turns = int(config.get("bureau.plan_builder.max_turns", 12))
        execution_timeout = int(
            config.get("bureau.plan_builder.agent_timeout", 900)
        )
        status_code, body = self._post(
            "/v1/agents",
            {
                "goal": goal,
                "blueprint": blueprint,
                "max_turns": max_turns,
                "execution_timeout": execution_timeout,
            },
        )
        if status_code is None:
            return {"success": False, **body}
        if status_code != 202:
            return {"success": False, "status_code": status_code, **body}
        agent_id = body.get("agent_id")
        if not agent_id:
            return {
                "success": False,
                "error": "Bureau accepted the spawn but returned no"
                         " agent id.",
            }
        self._track(agent_id, track_description)
        return {
            "success": True,
            "authoring_id": agent_id,
            "max_turns": max_turns,
            "execution_timeout": execution_timeout,
        }

    def _fetch_manual(self) -> Dict[str, Any]:
        """The authoritative format manual, fetched live from Bureau.
        Returns {'success', 'manual', 'contract_version'} or a failure
        dict."""
        schema = self._get("/v1/conductor/plans/schema")
        if schema.get("error"):
            return {"success": False, **schema}
        manual = schema.get("manual")
        if not manual:
            return {
                "success": False,
                "error": (
                    "Bureau's schema endpoint returned no manual"
                    " projection; cannot ground the authoring agent."
                ),
            }
        return {
            "success": True,
            "manual": manual,
            "contract_version": schema.get("contract_version"),
        }

    def _build(
        self, description: str, plan_name: Optional[str]
    ) -> Dict[str, Any]:
        fetched = self._fetch_manual()
        if not fetched.get("success"):
            return fetched
        blueprint = {
            "name": "PlanAuthor",
            "capability_view": "authoring",
            "allowed_skills": ["agent_plans"],
            "system_message": self._authoring_system_message(
                fetched["manual"], plan_name
            ),
        }
        goal = (
            "Author a Conductor plan for the following routine"
            f" description:\n\n{description}"
        )
        receipt = self._spawn(blueprint, goal, description)
        if not receipt.get("success"):
            return receipt
        receipt["description"] = description
        receipt["format_contract_version"] = fetched["contract_version"]
        receipt["note"] = (
            "Authoring runs in the background: the agent drafts the"
            " plan against the format contract, validates it and"
            " saves it. Completion is reported automatically as a"
            " notification; 'status' shows the live state in the"
            " meantime."
        )
        return receipt

    def _edit(
        self, name: str, change_request: str
    ) -> Dict[str, Any]:
        """Follow-up authoring: ground in the current plan file, apply
        only the requested change, revalidate, save with overwrite
        (consented by the user's explicit change request)."""
        found, payload = self._read_plan_text(name)
        if not found:
            return {"success": False, "error": payload}
        fetched = self._fetch_manual()
        if not fetched.get("success"):
            return fetched
        blueprint = {
            "name": "PlanEditor",
            "capability_view": "authoring",
            "allowed_skills": ["agent_plans"],
            "system_message": self._authoring_system_message(
                fetched["manual"], name, current_yaml=payload
            ),
        }
        goal = (
            f"Apply this change to the Conductor plan '{name}':"
            f"\n\n{change_request}"
        )
        receipt = self._spawn(
            blueprint, goal, f"[edit {name}] {change_request}"
        )
        if not receipt.get("success"):
            return receipt
        receipt["plan_name"] = name
        receipt["change_request"] = change_request
        receipt["format_contract_version"] = fetched["contract_version"]
        receipt["note"] = (
            "Editing runs in the background: the agent grounds in the"
            " current plan file, applies only the requested change and"
            " revalidates before overwriting. Completion is reported"
            " automatically as a notification; 'status' shows the live"
            " state in the meantime."
        )
        return receipt

    # ------------------------------------------------------------------
    # Status / cancel
    # ------------------------------------------------------------------
    def _status(self, authoring_id: Optional[str]) -> Dict[str, Any]:
        if authoring_id:
            st = self._get(f"/v1/agents/{authoring_id}")
            # Transport failures never carry a `status` key; agent task
            # dicts always do (and may carry their own `error` field,
            # e.g. 'UserAbort' — not a transport failure).
            if st.get("error") and "status" not in st:
                # Distinguish a live agent from an unknown id.
                if "not found" in str(st.get("error", "")).lower():
                    return {
                        "success": False,
                        "error": (
                            f"Bureau does not know authoring id"
                            f" '{authoring_id}' (wrong id, or Bureau was"
                            " restarted since it was spawned)."
                        ),
                        "reachable": st.get("reachable", True),
                    }
                return {"success": False, **st}
            return {
                "success": True,
                "authoring_id": authoring_id,
                "state": st.get("status"),
                "goal": st.get("goal"),
                "turns_used": st.get("turns_used"),
                "skills_executed": st.get("skills_executed"),
                "failure_reason": st.get("failure_reason"),
                "response": self._trim(st.get("response")),
            }
        # No id: list tracked authorings (recent first).
        if not self._watch_loaded:
            self._watch_state = self._load_watch_state()
            self._watch_loaded = True
        agents = self._watch_state.get("agents", {})
        tracked = sorted(
            (
                {
                    "authoring_id": aid,
                    "description": e.get("description"),
                    "spawned_at": e.get("spawned_at"),
                    "state": e.get("last_state"),
                }
                for aid, e in agents.items()
            ),
            key=lambda a: a.get("spawned_at") or "",
            reverse=True,
        )
        return {
            "success": True,
            "authorings": tracked,
            "note": (
                "Tracked authorings only; pass an authoring_id for the"
                " live state."
            ),
        }

    def _cancel(self, authoring_id: str) -> Dict[str, Any]:
        status_code, body = self._post(
            f"/v1/agents/{authoring_id}/cancel", {}
        )
        if status_code is None:
            return {"success": False, **body}
        if status_code == 404:
            return {
                "success": False,
                "error": (
                    f"Bureau does not know authoring id '{authoring_id}'."
                ),
            }
        if status_code != 200:
            return {
                "success": False,
                "status_code": status_code,
                **body,
            }
        result = {
            "success": True,
            "authoring_id": authoring_id,
            # Relay Bureau's verdict mechanically: cancelling an authoring
            # that already finished is a no-op that reports so.
            "cancelled": body.get("cancelled"),
            "status": body.get("status"),
        }
        if body.get("cancelled"):
            result["note"] = (
                "Cancellation requested; the authoring stops at its next"
                " turn boundary."
            )
        return result

    # ------------------------------------------------------------------
    # Scheduled completion watch
    #
    # Mirrors assistant_plan_conductor's plan watch: a persisted map of spawned
    # authoring ids, polled once a minute against GET /v1/agents/<id>.
    # Terminal states report exactly once (the in-memory map is the
    # source of truth after load-once, so a failed state-file write
    # cannot cause a re-notify storm). Idle/error polls return an empty
    # `result` — silence by construction.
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
            self.logger.error(f"Failed to persist plan builder state: {e}")

    def _track(self, agent_id: str, description: str) -> None:
        """Record a spawned authoring and prune the history."""
        if not self._watch_loaded:
            self._watch_state = self._load_watch_state()
            self._watch_loaded = True
        agents = self._watch_state.setdefault("agents", {})
        agents[agent_id] = {
            "description": description,
            "spawned_at": datetime.now(timezone.utc).isoformat(
                timespec="seconds"
            ),
            "last_state": "PENDING",
        }
        # Bounded history: drop the oldest finished authorings past 20.
        if len(agents) > 20:
            finished = sorted(
                (
                    (aid, e.get("spawned_at") or "")
                    for aid, e in agents.items()
                    if e.get("last_state")
                    in ("COMPLETED", "FAILED", "NOT_FOUND")
                ),
                key=lambda item: item[1],
            )
            for aid, _ in finished[: len(agents) - 20]:
                agents.pop(aid, None)
        self._save_watch_state()

    @staticmethod
    def _trim(value: Any, limit: int = 800) -> Any:
        """Mechanical trim of long agent responses for notification
        payloads: facts stay framework-computed, the pipeline words
        them."""
        if not isinstance(value, str) or len(value) <= limit:
            return value
        return value[:limit] + f" …[{len(value) - limit} chars omitted]"

    def _poll(self) -> Dict[str, Any]:
        """One scheduled poll: report unseen terminal authoring states."""
        if not self._watch_loaded:
            self._watch_state = self._load_watch_state()
            self._watch_loaded = True
        agents = self._watch_state.get("agents", {})
        pending = {
            aid: e for aid, e in agents.items()
            if e.get("last_state")
            not in ("COMPLETED", "FAILED", "NOT_FOUND")
        }
        if not pending:
            # Nothing to watch: no Bureau call at all.
            return {"success": True, "result": []}

        notify = str(config.get("bureau.plan_builder.notify", "always"))
        events: List[Dict[str, Any]] = []
        changed = False
        for agent_id, entry in sorted(pending.items()):
            st = self._get(f"/v1/agents/{agent_id}")
            # Transport failures never carry a `status` key; agent task
            # dicts always do (and may carry their own `error` field,
            # e.g. 'UserAbort' on a cancelled run — terminal, not a
            # transport failure).
            if st.get("error") and "status" not in st:
                if "not found" in str(st.get("error", "")).lower():
                    # Bureau no longer knows this id (restart): report
                    # once, as a failure-class event.
                    entry["last_state"] = "NOT_FOUND"
                    changed = True
                    if notify in ("always", "failure"):
                        events.append({
                            "id": f"authoring:{agent_id}",
                            "authoring_id": agent_id,
                            "description": entry.get("description"),
                            "state": "not_found",
                            "failure": (
                                "Bureau no longer knows this authoring"
                                " id (service restart?). No plan was"
                                " saved."
                            ),
                        })
                # Bureau down or mid-restart: stay silent — the next
                # successful poll still reports anything that finished
                # meanwhile.
                continue
            state = st.get("status")
            if state not in ("COMPLETED", "FAILED"):
                continue
            entry["last_state"] = state
            changed = True
            if notify == "never":
                continue
            if state != "COMPLETED" and notify != "always":
                continue
            events.append({
                "id": f"authoring:{agent_id}",
                "authoring_id": agent_id,
                "description": entry.get("description"),
                "state": state.lower(),
                "response": self._trim(st.get("response")),
                "turns_used": st.get("turns_used"),
                "skills_executed": st.get("skills_executed"),
                "failure_reason": st.get("failure_reason"),
            })

        if changed:
            self._save_watch_state()
        # Non-empty `result` reaches the notification pipeline; an empty
        # one is discarded by its emptiness filter.
        return {"success": True, "result": events}

    # ------------------------------------------------------------------
    async def run(
        self,
        action: Annotated[
            # NOTE: "poll" is deliberately NOT in this Literal. The
            # annotation is the conversational menu (selection LLM +
            # capability digest); the scheduled watch is a framework-
            # facing surface invoked by the scheduler directly, and the
            # scheduler never reads annotations. Advertising "poll" here
            # would only invite the model to route conversations to it.
            Literal["build", "edit", "status", "cancel"],
            "'build' starts authoring a new plan from a natural-language"
            " description (background agent; the outcome is reported as a"
            " notification); 'edit' applies a change to an existing plan"
            " (also a background agent: it grounds in the current plan"
            " file, revalidates and overwrites); 'status' shows one"
            " authoring's live state, or lists recent authorings without"
            " an id; 'cancel' stops one.",
        ] = "status",
        description: Annotated[
            Optional[str],
            "For 'build': what the routine should do, in the user's own"
            " words — its purpose, any schedule or trigger, inputs and"
            " desired outcomes. Plain language, not plan YAML.",
        ] = None,
        plan_name: Annotated[
            Optional[str],
            "For 'build': optional suggested plan file name (snake_case)."
            " For 'edit': REQUIRED — the plan to change, as shown by the"
            " conductor's 'list'. Omit for 'build' to let the authoring"
            " agent derive one.",
        ] = None,
        change_request: Annotated[
            Optional[str],
            "For 'edit': the requested modification in the user's own"
            " words. Requesting the change IS the overwrite consent; no"
            " separate confirmation.",
        ] = None,
        authoring_id: Annotated[
            Optional[str],
            "For 'status'/'cancel': the authoring id returned by"
            " 'build'.",
        ] = None,
    ) -> Dict[str, Any]:
        """Author a new Conductor plan, edit an existing one, or
        inspect/cancel an authoring."""
        if action == "poll":
            # Framework-facing surface (scheduler only): not in the
            # advertised Literal above — see the note there.
            return self._poll()
        if action == "build":
            if not description or not description.strip():
                return {
                    "success": False,
                    "error": (
                        "The 'build' action requires 'description': what"
                        " the routine should do, in the user's own words."
                    ),
                }
            return await asyncio.to_thread(
                self._build, description.strip(), plan_name
            )
        if action == "edit":
            if not plan_name or not PLAN_NAME_RE.match(plan_name):
                return {
                    "success": False,
                    "error": (
                        "The 'edit' action requires 'plan_name': the"
                        " snake_case name of an existing plan (as shown by"
                        " the assistant_plan_conductor 'list' action)."
                    ),
                }
            if not change_request or not change_request.strip():
                return {
                    "success": False,
                    "error": (
                        "The 'edit' action requires 'change_request': the"
                        " requested modification, in the user's own words."
                    ),
                }
            return await asyncio.to_thread(
                self._edit, plan_name, change_request.strip()
            )
        if action == "status":
            return await asyncio.to_thread(self._status, authoring_id)
        if action == "cancel":
            if not authoring_id:
                return {
                    "success": False,
                    "error": (
                        "The 'cancel' action requires 'authoring_id' (as"
                        " returned by 'build')."
                    ),
                }
            return await asyncio.to_thread(self._cancel, authoring_id)
        # Guard: the action enum ever grows without its handler.
        return {"success": False, "error": f"Unknown action '{action}'"}
