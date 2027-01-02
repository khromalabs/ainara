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

import argparse
# import pprint
import logging
import multiprocessing
import os
import queue
import signal
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from flask import Flask, jsonify, request

from ainara.bureau.conductor import Conductor
from ainara.bureau.plan import Plan, PlanValidationError, parse_plan_source
from ainara.bureau.routines import ROUTINES, get_routine
from ainara.bureau.plan_schema import (
    get_plan_schema,
    validate_structure,
)
from ainara.framework.config import ConfigManager
from ainara.framework.connectors.manager import ConnectorManager
from ainara.framework.connectors.router import ConnectorRouter
from ainara.framework.network_guard import register_network_guard
from ainara.framework.llm import create_llm_backend
from ainara.framework.logging_setup import logging_manager
from ainara.framework.capability_digest import build_capability_digest
from ainara.framework.orakle_middleware import OrakleCapabilityFetcher

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(funcName)s:%(lineno)d] - %(message)s",
)

# Grace period (seconds) after a gentle termination before a hard kill
GRACE_PERIOD = 20
logger = logging.getLogger("bureau")

app = Flask(__name__)
# Request-level source-network guard (framework-wide policy)
register_network_guard(app)


def _terminate_step(step_id: str, task: Dict[str, Any], reason: str) -> None:
    """
    Perform the two‑step termination (graceful → hard) for a running step.

    Args:
        step_id: The UUID of the step.
        task: The internal ``step_registry[step_id]`` dict.
        reason: Human‑readable description used for ``failure_reason``.
    """
    proc = task.get("process")
    if not proc or not proc.is_alive():
        # Nothing to kill – maybe already finished or never started
        return

    if task.get("termination_requested"):
        # Already requested. The timeout monitor calls this every second
        # while a step is over its limit; re-requesting would reset the
        # grace-period clock below, so the hard kill would never come.
        return

    logger.warning(
        f"Step {step_id} termination requested ({reason}). "
        "Attempting graceful shutdown."
    )

    # 1️⃣  Termination request. Steps run as multiprocessing.Process, which
    # has no send_signal() (that is subprocess.Popen's API). terminate() is
    # SIGTERM on POSIX and TerminateProcess on Windows, where a
    # multiprocessing child has no console-signal route.
    try:
        proc.terminate()
    except Exception as e:  # pragma: no cover – defensive
        logger.error(f"Error sending graceful signal to step {step_id}: {e}")

    # 2️⃣  Record the request time so the timeout monitor can apply the grace period
    task["termination_requested"] = time.time()
    task["termination_reason"] = reason

    # The actual hard‑kill (proc.kill()) will be handled by the timeout monitor
    # once the grace period (GRACE_PERIOD) expires.


def _store_agent_result(task: Dict[str, Any], result: Any) -> None:
    """Flatten an agent run's result into its task record.

    The child puts the full result dict on the queue; storing it verbatim
    as ``response`` left the record's scalar fields at their initialized
    zeros (a completed run reported ``Turns: 0, Skills: []``). The
    response text is stored plain; run metadata is copied alongside.
    """
    if isinstance(result, dict):
        task["response"] = result.get("response", "")
        task["turns_used"] = result.get("turns_used", 0)
        task["skills_executed"] = result.get("skills_executed", [])
        task["failure_reason"] = result.get("failure_reason")
        # Provider forensics must survive the flattening: the queue
        # result stamps which llm_providers entry served the step (and
        # any fallback attempts); _poll_running_steps reads them back
        # from these scalar fields.
        task["llm_provider"] = result.get("llm_provider")
        task["llm_provider_attempts"] = result.get("llm_provider_attempts")
    else:
        task["response"] = result


def _graceful_shutdown() -> None:
    """
    Terminate all running step processes, stop the conductor, and exit.
    Safe to call multiple times; only the first call does work.
    """
    if _shutting_down.is_set():
        return
    _shutting_down.set()
    logger.info("Graceful shutdown initiated")

    # 1. Stop the timeout monitor loop
    _shutdown_event.set()

    # 2. Terminate every RUNNING step (agents and skills, conductor or not)
    for step_id, task in list(step_registry.items()):
        if task.get("status") != "RUNNING":
            continue
        proc = task.get("process")
        if proc and proc.is_alive():
            logger.warning("Terminating step %s during shutdown", step_id)
            _terminate_step(step_id, task, reason="server shutdown")
        task["status"] = "FAILED"
        task["failure_reason"] = "Aborted due to server shutdown"
        task["error"] = "Shutdown"

    # 3. Give children a short window to exit, then hard-kill survivors
    deadline = time.time() + GRACE_PERIOD
    for step_id, task in list(step_registry.items()):
        proc = task.get("process")
        if not proc:
            continue
        while proc.is_alive() and time.time() < deadline:
            time.sleep(0.2)
        if proc.is_alive():
            logger.warning("Force-killing step %s after grace period", step_id)
            try:
                proc.kill()
            except Exception as e:  # pragma: no cover – defensive
                logger.error(f"Error force-killing step {step_id}: {e}")

    # 4. Stop the conductor (releases plan locks, marks plan status)
    if conductor is not None:
        conductor.shutdown()

    logger.info("Shutdown complete, exiting")
    os._exit(0)


def _request_shutdown(signum, frame) -> None:
    """Signal handler: run the graceful shutdown in a helper thread."""
    logger.info("Received signal %s, initiating shutdown", signum)
    threading.Thread(target=_graceful_shutdown, daemon=True).start()


# Process pool for running agents in the background
# We limit the number of concurrent agents to prevent resource exhaustion
# Using processes instead of threads to allow true termination on timeout
# Executor removed; agents are launched via multiprocessing.Process

# In-memory storage for step tasks
# Structure: { step_id: { "status": str, "result": str, "error": str, "goal": str } }
# In a production environment, this should be replaced by a database (Redis/SQLite)
step_registry: Dict[str, Dict[str, Any]] = {}

# Global components
config_manager: Optional[ConfigManager] = None
llm_backend = None
global_capabilities: list = []
global_property_registry: dict = {}
conductor: Optional[Conductor] = None

# Set when a shutdown has been requested; stops the timeout_monitor loop.
_shutdown_event = threading.Event()
# Ensures the graceful-shutdown routine runs exactly once.
_shutting_down = threading.Event()


def parse_args():
    parser = argparse.ArgumentParser(description="Bureau Server")
    parser.add_argument(
        "--port",
        type=int,
        default=8010,
        help="Port to run the server on (default: 8010)",
    )
    parser.add_argument(
        "--log-level",
        type=str,
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Logging level (default: INFO)",
    )
    parser.add_argument(
        "--profile",
        action="store_true",
        help="Enable profiling for the server",
    )
    return parser.parse_args()


def timeout_monitor():
    """
    Background thread that monitors running agents and enforces timeouts.
    Runs continuously checking for agents that have exceeded their execution timeout
    and harvests results from completed processes.
    """
    logger.info("Timeout monitor thread started")

    while not _shutdown_event.is_set():
        try:
            current_time = time.time()

            # Check all running tasks
            for step_id, task in list(step_registry.items()):
                if task.get("status") != "RUNNING":
                    continue

                proc = task.get("process")
                if not proc:
                    continue

                # Drain the run journal (issue #26): structured progress
                # entries pushed by the agent loop in the child process,
                # surfaced via the status endpoint as the UI progress
                # channel.
                journal_queue = task.get("journal_queue")
                if journal_queue is not None:
                    while True:
                        try:
                            entry = journal_queue.get_nowait()
                        except queue.Empty:
                            break
                        except Exception as e:
                            logger.error(
                                "Error reading journal queue for step"
                                f" {step_id}: {e}"
                            )
                            break
                        if isinstance(entry, dict):
                            task.setdefault("journal", []).append(entry)

                # Drain the result queue even while the child is alive.
                # A child whose result payload exceeds the OS pipe buffer
                # (~64 KiB) blocks forever in its exit flush until the
                # parent reads the item — waiting for exit first
                # deadlocks until the execution timeout, and the result
                # is destroyed at SIGTERM time (classic
                # multiprocessing.Queue trap).
                result_queue = task.get("result_queue")
                if result_queue is not None:
                    result = None
                    try:
                        result = result_queue.get_nowait()
                    except queue.Empty:
                        pass
                    except Exception as e:
                        logger.error(
                            f"Error reading queue for step {step_id}: {e}"
                        )
                    if result is not None:
                        task["status"] = "COMPLETED"
                        _store_agent_result(task, result)
                        # The child can now finish its exit flush; reap it.
                        try:
                            proc.join(timeout=2)
                            if proc.is_alive():
                                proc.terminate()
                                proc.join(timeout=1)
                        except Exception as e:
                            logger.error(f"Error reaping step {step_id}: {e}")
                        task["process"] = None
                        task["result_queue"] = None
                        continue

                # Check if process has finished
                if not proc.is_alive():
                    result_queue = task.get("result_queue")
                    result = None
                    got_result = False

                    if result_queue:
                        try:
                            result = result_queue.get_nowait()
                            got_result = True
                        except queue.Empty:
                            pass
                        except Exception as e:
                            logger.error(
                                f"Error reading queue for step {step_id}: {e}"
                            )

                    if got_result:
                        task["status"] = "COMPLETED"
                        _store_agent_result(task, result)
                    else:
                        # Only mark as failed if it wasn't already marked by timeout/abort
                        if task.get("status") == "RUNNING":
                            task["status"] = "FAILED"
                            task["failure_reason"] = (
                                "Process terminated without returning a"
                                " result."
                            )
                            task["error"] = "ProcessCrash"

                    # Cleanup
                    proc.join(timeout=1)
                    task["process"] = None
                    task["result_queue"] = None
                    continue

                # Get timeout settings
                execution_timeout = task.get("execution_timeout", 600)
                start_time = task.get("start_time")

                # Skip if infinite timeout
                if execution_timeout == -1:
                    continue

                # Check if timeout exceeded
                if (
                    start_time
                    and (current_time - start_time) > execution_timeout
                ):
                    _terminate_step(
                        step_id,
                        task,
                        reason="execution timeout",
                    )

                # If we have already asked for termination, enforce hard kill after grace period
                if task.get("termination_requested"):
                    if (
                        current_time - task["termination_requested"]
                    ) > GRACE_PERIOD:
                        if proc.is_alive():
                            logger.warning(
                                f"Step {step_id} did not exit after grace"
                                " period; force‑killing"
                            )
                            try:
                                proc.kill()
                            except Exception as e:
                                logger.error(
                                    f"Error force‑killing step {step_id}: {e}"
                                )

                        # Finalize task as failed due to timeout
                        task["status"] = "FAILED"
                        task["failure_reason"] = (
                            f"Execution timeout: exceeded {execution_timeout}s"
                            " and did not terminate within grace period"
                        )
                        task["error"] = "TimeoutError"
                        task["process"] = None

            # Sleep for 1 second before next check
            time.sleep(1)

        except Exception as e:
            logger.error(f"Error in timeout monitor: {e}", exc_info=True)
            time.sleep(1)

    logger.info("Timeout monitor exiting")


def initialize_components():
    """Initialize configuration, LLM, and Middleware."""
    global config_manager, llm_backend, global_capabilities, global_property_registry

    logger.info("Initializing Bureau components...")

    # 1. Load Configuration
    config_manager = ConfigManager()
    config_manager.load_config()
    config = config_manager.config

    # logger.info(f"LLM config: {config.get('llm', {})}")

    # 2. Initialize LLM Backend
    logger.info("Initializing LLM Backend")
    llm_backend = create_llm_backend(config.get("llm", {}))

    # 3. Fetch Orakle Capabilities
    logger.info("Fetching global Orakle capabilities")
    orakle_servers = config.get("orakle.servers", ["http://127.0.0.1:8100"])
    fetcher = OrakleCapabilityFetcher(orakle_servers)
    # Agent tier: request the agent-scoped payload so skills that are
    # conversation-only never reach agents (tier audiences doctrine).
    global_capabilities = fetcher.fetch_capabilities(audience="agent")

    # Flat skill-property registry (full_key -> descriptor) used by the
    # Conductor to resolve config_aliases / $skills.* references against
    # declared property defaults.
    # TODO: Skill properties are assumed static for the process lifetime.
    # If hot-swapping of skill properties is ever supported, refresh this
    # registry (e.g. per plan run) instead of fetching it once at startup.
    global_property_registry = fetcher.fetch_config_properties() or {}
    if not global_property_registry:
        logger.warning(
            "No skill property registry available from Orakle"
            " (view=properties). Conductor config_aliases will only resolve"
            " against literal config values."
        )

    # 4. Start timeout monitor thread
    monitor_thread = threading.Thread(target=timeout_monitor, daemon=True)
    monitor_thread.start()
    logger.info("Timeout monitor thread initialized")

    # 5. Initialize Connector Router for notifications
    resource_base_dir = Path(__file__).parent.parent.parent
    router = ConnectorRouter(resource_base_dir / "resources" / "contracts")
    try:
        connector_manager = ConnectorManager(config_manager, router)  # NOQA
        logger.info("Initialized ConnectorManager for Bureau.")
    except Exception as e:
        logger.error(
            f"Failed to initialize ConnectorManager: {e}", exc_info=True
        )
        router = None

    # 6. Initialize the Conductor
    global conductor
    # Derive the plans dir from the config file that was actually loaded, so
    # that an AINARA_CONFIG override points the Conductor at the same config
    # directory every other component uses.
    plans_dir = (
        Path(config_manager.config_file_path).parent / "bureau"
        if config_manager.config_file_path
        else None
    )

    if plans_dir:
        try:
            plans_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.error(
                f"Could not create/access plans directory {plans_dir}: {e}. "
                "Conductor will not be initialized."
            )
        else:
            conductor = Conductor(
                plans_dir=plans_dir,
                llm_config=config.get("llm", {}),
                orakle_servers=config.get(
                    "orakle.servers", ["http://127.0.0.1:8100"]
                ),
                global_capabilities=global_capabilities,
                step_registry=step_registry,
                router=router,
                config_manager=config_manager,
                property_registry=global_property_registry,
            )
            conductor.start()
            logger.info(
                "Conductor initialized%s."
            )
    else:
        logger.warning(
            "Could not determine config path for Conductor plans"
            " directory."
        )


def build_agent_menu(
    blueprint: dict,
    agent_capabilities: list,
    global_capabilities: list,
    llm_backend: Any,
) -> str:
    """Build the Agent-specific system-message capability menu.

    Default projection: the ID-free capability digest compiled from the
    blueprint's allowed_skills subset — the same ability menu the chat
    model sees (docs/architecture/orakle-routing.md), derived from the
    capability payload so parameter facts can never drift from
    hand-written text. Hash-cached per skill combination; falls back to
    the mechanical projection; never raises.

    ARTIFACT-AUTHOR VIEW: a blueprint may declare
    'capability_view: authoring' — the agent composes artifacts that
    must name capabilities by id (e.g. Conductor plan drafts), so it
    gets the ID-full roster over the FULL payload. Vocabulary is not
    permission: the roster teaches the whole capability vocabulary,
    while executable skills (the middleware's capabilities) stay
    restricted to allowed_skills. The roster is a pure mechanical
    projection — no LLM pass, no cache.
    """
    capability_view = blueprint.get("capability_view")
    if capability_view == "authoring":
        from ainara.framework.capability_roster import build_capability_roster

        return build_capability_roster(global_capabilities or [])
    return build_capability_digest(agent_capabilities, llm_backend)


def run_agent_in_process(
    llm_config: dict,
    orakle_servers: list,
    blueprint: dict,
    user_context: dict,
    goal: str,
    max_turns: int,
    result_queue: multiprocessing.Queue,
    blacklisted_providers: Any = None,
    global_capabilities: list = None,
    conductor_agent: list = False,
    journal_queue: multiprocessing.Queue = None,
) -> None:
    """
    Worker function executed inside a separate OS process.
    It builds its own LLM backend and Orakle middleware, runs the agent,
    and puts the resulting dict onto ``result_queue``.
    """
    # Import here to avoid issues with process serialization
    from ainara.framework.agent.core import Agent
    from ainara.framework.llm import create_llm_backend
    from ainara.framework.orakle_middleware import OrakleMiddleware

    # ═══════════════════════════════════════════════════════════════════════════
    # TODO: Logging from this child process is NOT captured in bureau.log.
    # The parent process only receives whatever is put onto result_queue.
    # For better forensics, consider implementing a multiprocessing logging
    # pattern (e.g., logging.handlers.QueueHandler + QueueListener in the
    # parent) to route all child logs to the same file.
    # ═══════════════════════════════════════════════════════════════════════════

    providers_to_try = blueprint.get("llm_providers")
    if not providers_to_try:
        default_provider = llm_config.get(
            "selected_provider", "system default"
        )
        logger.warning(
            "No 'llm_providers' defined in blueprint. Falling back to default"
            f" provider: '{default_provider}'"
        )
        providers_to_try = [None]

    if blacklisted_providers is None:
        blacklisted_providers = []

    last_error = None
    # Forensics: record every provider attempt, including the failures that
    # triggered a fallback. Child-process logs do not reach bureau.log, so
    # this list is stamped onto the result and surfaced by the conductor
    # (log line + forensic report) instead.
    provider_attempts = []

    # Filter capabilities based on blueprint
    allowed_skills = blueprint.get("allowed_skills", ["*"])
    if "*" in allowed_skills:
        agent_capabilities = global_capabilities or []
    else:
        agent_capabilities = [
            s for s in global_capabilities or [] if s["name"] in allowed_skills
        ]

    # Build the Agent-specific system message from the blueprint's view
    # (see build_agent_menu for the digest-vs-authoring-roster contract).
    capabilities_menu = build_agent_menu(
        blueprint, agent_capabilities, global_capabilities, llm_backend
    )
    from ainara.framework.template_manager import TemplateManager

    base_system_message = TemplateManager().render(
        "framework.agent.system_prompt",
        {
            "capabilities_menu": capabilities_menu,
            # Mechanical fact: some capabilities can show web components.
            "nexus_available": any(
                c.get("ui") for c in agent_capabilities
            ),
        },
    )
    final_system_message = base_system_message + blueprint.get(
        "system_message", ""
    )

    for provider in providers_to_try:
        if provider in blacklisted_providers:
            logger.info(
                f"Skipping provider '{provider}' as it was blacklisted by a"
                " previous step."
            )
            continue

        try:
            # Initialize LLM backend for this process with the specific provider
            llm = create_llm_backend(llm_config, selected_provider=provider)

            # Initialize Orakle middleware for this process.
            orakle = OrakleMiddleware(
                llm=llm,
                orakle_servers=orakle_servers,
                capabilities=agent_capabilities,
                audience="agent",
            )
            orakle.system_message = final_system_message

            # Create and run the agent
            agent = Agent(
                llm=llm,
                orakle_middleware=orakle,
                blueprint=blueprint,
                user_context=user_context,
                system_message=final_system_message,
                conductor_agent=conductor_agent,
                journal_queue=journal_queue,
            )

            # Execute the agent and push the result onto the queue
            result = agent.run(goal, max_turns=max_turns)

            failure_reason = result.get("failure_reason")
            if failure_reason or not result.get("response", ""):
                if provider not in blacklisted_providers:
                    blacklisted_providers.append(provider)

                reason_msg = failure_reason if failure_reason else "Empty response from agent"
                logger.warning(f"Agent execution failed with provider '{provider}': {reason_msg}. Retrying next...")
                last_error = f"[{provider}] {reason_msg}"
                provider_attempts.append(
                    {"provider": provider, "error": str(reason_msg)}
                )
                # Do not return, let the loop continue to the next provider
            else:
                # Stamp which provider actually served this step so the
                # conductor can surface it in logs and forensic reports.
                result["llm_provider"] = provider
                if provider_attempts:
                    result["llm_provider_attempts"] = provider_attempts
                result_queue.put(result, timeout=5)
                return  # Success! Exit the process.

        except Exception as e:
            last_error = e
            provider_attempts.append(
                {"provider": provider, "error": str(e)}
            )
            logger.warning(
                f"Agent execution failed with provider '{provider}': {e}."
                " Retrying next...",
                exc_info=True,
            )

            # TODO: Refine blacklist logic. Currently we blacklist on ANY exception.
            # In the future, we should distinguish between global API outages (502, timeouts)
            # and prompt-specific errors (e.g., token limits) so we don't unnecessarily blacklist.
            if provider not in blacklisted_providers:
                blacklisted_providers.append(provider)

    # If we exhaust the loop without returning, all providers failed
    logger.error(
        f"All LLM providers failed for goal. Last error: {last_error}"
    )
    try:
        result_queue.put(
            {
                "error": "AllProvidersFailed",
                "failure_reason": (
                    "All configured LLM providers failed. Last error:"
                    f" {last_error}"
                ),
                "llm_provider_attempts": provider_attempts,
            },
            timeout=5,
        )
    except Exception as e:
        logger.error(f"Failed to put error result on queue: {e}")


# The previous Future‑based completion callback is no longer needed.
# (All termination now goes through ``_terminate_agent``.)


def _spawn_detached_agent(
    goal: str,
    blueprint: dict,
    user_context: dict,
    max_turns: Any,
    execution_timeout: Any,
) -> str:
    """Spawn a detached agent process (shared by POST /v1/agents and the
    named-routine runner). Returns the agent_id; raises on spawn failure.
    The step_registry entry starts PENDING and flips to RUNNING once the
    process is live.
    """
    agent_id = str(uuid.uuid4())

    # Initialize task record
    step_registry[agent_id] = {
        "id": agent_id,
        "status": "PENDING",
        "goal": goal,
        "response": None,
        "turns_used": 0,
        "skills_executed": [],
        "failure_reason": None,
        "error": None,
        "execution_timeout": execution_timeout,
        "future": None,
    }

    # Create a Queue for the agent result
    result_queue = multiprocessing.Queue()
    # Queue mirroring the agent's run journal (issue #26)
    journal_queue = multiprocessing.Queue()

    # Launch a separate process for the agent.
    # journal_queue rides as a KEYWORD: it sits after conductor_agent
    # in run_agent_in_process's signature, and a positional pass put
    # it in conductor_agent instead — the agent never journaled (the
    # queue is truthy, so the conductor-variant hint applied too) and
    # every run-journal relay since #26 has been polling an empty
    # journal (issue #35).
    process = multiprocessing.Process(
        target=run_agent_in_process,
        args=(
            config_manager.config.get("llm", {}),
            config_manager.config.get(
                "orakle.servers", ["http://127.0.0.1:8100"]
            ),
            blueprint,
            user_context,
            goal,
            max_turns,
            result_queue,
        ),
        kwargs={
            "blacklisted_providers": None,
            "global_capabilities": global_capabilities,
            "journal_queue": journal_queue,
        },
    )
    process.start()

    # Store process information for monitoring and result retrieval
    step_registry[agent_id]["process"] = process
    step_registry[agent_id]["result_queue"] = result_queue
    step_registry[agent_id]["journal_queue"] = journal_queue
    step_registry[agent_id]["journal"] = []
    step_registry[agent_id]["pid"] = process.pid
    step_registry[agent_id]["status"] = "RUNNING"
    step_registry[agent_id]["start_time"] = time.time()
    return agent_id


@app.route("/v1/routines", methods=["GET"])
def list_routines():
    """Named framework routines spawnable by the conversation.

    Routines are code-owned blueprints (see routines.py) — the caller
    supplies only a goal; the process lives in the blueprint.
    """
    return jsonify(
        {
            "routines": [
                {"name": name, "description": entry["description"],
                 "triggerable_by_default": bool(
                     entry.get("triggerable_by_default")
                 )}
                for name, entry in ROUTINES.items()
            ]
        }
    ), 200


@app.route("/v1/routines/<routine_name>/run", methods=["POST"])
def run_routine(routine_name: str):
    """Trigger a named routine as a detached Bureau agent.

    Payload: goal (required — the routine's task, e.g. the routine the
    user wants authored), user_context (optional), max_turns (optional),
    execution_timeout (optional). The blueprint is code-owned; callers
    cannot override it. Returns 202 with the agent_id; the completion
    report arrives through the agent-completion pipeline.
    """
    entry = get_routine(routine_name)
    if entry is None:
        known = ", ".join(ROUTINES) or "none"
        return jsonify(
            {
                "error": f"Unknown routine '{routine_name}'."
                f" Available: {known}."
            }
        ), 404

    data = request.json or {}
    goal = data.get("goal")
    if not goal or not isinstance(goal, str):
        return jsonify(
            {
                "error": "Missing 'goal' in request body (what the"
                " routine should do)."
            }
        ), 400

    try:
        agent_id = _spawn_detached_agent(
            goal=goal,
            blueprint=entry["blueprint"],
            user_context=data.get("user_context", {}),
            max_turns=data.get("max_turns"),
            execution_timeout=data.get(
                "execution_timeout",
                config_manager.get("bureau.agent_timeout", 600),
            ),
        )
        return jsonify(
            {
                "agent_id": agent_id,
                "routine": routine_name,
                "status": "RUNNING",
                "execution_timeout": step_registry[agent_id][
                    "execution_timeout"
                ],
            }
        ), 202
    except Exception as e:
        logger.error(
            f"Failed to spawn routine '{routine_name}': {e}", exc_info=True
        )
        return jsonify({"error": str(e)}), 500


@app.route("/v1/agents", methods=["POST"])
def create_agent():
    """
    Spawn a new autonomous agent.

    Payload:
        goal (str): The objective.
        blueprint (dict, optional): Agent persona and skills.
        user_context (dict, optional): User profile info.
        max_turns (int, optional): Safety limit. None (default) lets
            the agent derive the budget (bureau.agent.max_turns config
            override, else scaled from the model's usable context).
        execution_timeout (int, optional): Timeout in seconds (-1 for infinite).
    """
    data = request.json
    if not data or "goal" not in data:
        return jsonify({"error": "Missing 'goal' in request body"}), 400

    goal = data["goal"]
    blueprint = data.get("blueprint", {})
    user_context = data.get("user_context", {})
    max_turns = data.get("max_turns")

    # Get timeout from request or config (default 600 seconds)
    execution_timeout = data.get(
        "execution_timeout", config_manager.get("bureau.agent_timeout", 600)
    )

    try:
        agent_id = _spawn_detached_agent(
            goal=goal,
            blueprint=blueprint,
            user_context=user_context,
            max_turns=max_turns,
            execution_timeout=execution_timeout,
        )

        return (
            jsonify(
                {
                    "agent_id": agent_id,
                    "status": "RUNNING",
                    "message": "Agent started successfully",
                    "execution_timeout": execution_timeout,
                }
            ),
            202,
        )

    except Exception as e:
        logger.error(f"Failed to create agent: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/v1/agents/<agent_id>", methods=["GET"])
def get_agent_status(agent_id):
    """Get the status and result of an agent run."""
    task = step_registry.get(agent_id)
    if not task:
        return jsonify({"error": "Agent ID not found"}), 404

    # Note: The done callback (_process_agent_completion) handles status updates
    # automatically when the future completes, so we don't need to check future.done()
    # here anymore. We just return the current task state.

    # Determine HTTP status code based on agent status
    status = task.get("status")

    # Remove future from response (not JSON serializable)
    # Remove internal objects that are not JSON‑serialisable
    response_task = {
        k: v
        for k, v in task.items()
        if k not in (
            "process", "result_queue", "pid", "termination_requested",
            "journal_queue",
        )
    }

    if status == "PENDING" or status == "RUNNING":
        # Still processing
        return jsonify(response_task), 200
    elif status == "COMPLETED":
        # Goal achieved successfully
        return jsonify(response_task), 200
    elif status == "FAILED":
        # Goal not achieved or execution error
        # Use 424 Failed Dependency for goal failures, 500 for execution errors
        if task.get("error"):
            # Execution error (exception)
            return jsonify(response_task), 500
        else:
            # Goal not achieved (logical failure)
            return jsonify(response_task), 424
    else:
        # Unknown status
        return jsonify(response_task), 200


@app.route("/v1/agents/<agent_id>/cancel", methods=["POST"])
def cancel_agent(agent_id):
    """
    Cancel a single agent run (issue #35: the user-facing stop for an
    in-flight ephemeral agent, wired to Polaris via PyBridge/Orakle).

    Reuses the same two-step termination as abort-all (graceful → hard
    kill after the grace period). The cancellation is journaled HERE —
    the killed process can no longer journal its own end — so pollers
    see a ``cancelled`` report and can end the conversational surface
    honestly. Idempotent: a run already in a terminal state is a no-op
    that reports so.
    """
    task = step_registry.get(agent_id)
    if not task:
        return jsonify({"error": "Agent ID not found"}), 404

    if task.get("status") in ("COMPLETED", "FAILED"):
        return jsonify(
            {
                "cancelled": False,
                "status": task.get("status"),
                "message": "Agent already reached a terminal state",
            }
        ),
        200,

    # Cancellation report, visible to journal pollers before the kill
    # lands (the poll interval is the delivery latency, not the kill).
    task.setdefault("journal", []).append(
        {"type": "cancelled", "reason": "Cancelled by user"}
    )

    if task.get("status") == "RUNNING":
        _terminate_step(agent_id, task, reason="cancelled by user")
    # Same retirement as abort-all: the timeout monitor finishes the
    # process cleanup after the grace period.
    task["status"] = "FAILED"
    task["failure_reason"] = "Cancelled by user"
    task["error"] = "UserAbort"

    logger.warning(f"Agent {agent_id} cancelled by user")
    return jsonify({"cancelled": True, "status": "FAILED"}), 200


@app.route("/v1/agents/abort-all", methods=["POST"])
def abort_all_agents():
    """
    Cancel every agent that is currently in a non‑terminal state.
    Returns a simple success payload with the number of agents that were
    requested to stop.
    """
    aborted = 0
    for step_id, task in list(step_registry.items()):
        # Skip steps that have already finished (COMPLETED or FAILED)
        if task.get("status") in ("COMPLETED", "FAILED"):
            continue

        # If the step is still running, request termination
        if task.get("status") == "RUNNING":
            _terminate_step(
                step_id,
                task,
                reason="user abort",
            )
            # Mark as FAILED now – the timeout monitor will clean up the process
            task["status"] = "FAILED"
            task["failure_reason"] = "Cancelled by user"
            task["error"] = "UserAbort"
            aborted += 1
        else:
            # For any other intermediate state (e.g., PENDING) mark as aborted
            task["status"] = "FAILED"
            task["failure_reason"] = "Cancelled by user"
            task["error"] = "UserAbort"
            aborted += 1

    return (
        jsonify(
            {
                "message": "All non‑terminal steps have been aborted",
                "steps_aborted": aborted,
            }
        ),
        200,
    )


@app.route("/v1/conductor/plans/<plan_name>/cancel", methods=["POST"])
def cancel_conductor_plan(plan_name):
    """
    Request cancellation of a conductor plan's current run.

    Cooperative cancel: the executor stops launching new steps, aborts the
    ones in flight and marks the plan ``stopped``. The stop is reported
    through the notification pipeline by the scheduled completion watch.

    Returns 200 with ``run_id`` if the cancel was requested.
    Returns 404 if the plan is unknown, 409 if nothing is running.
    """
    if conductor is None:
        return jsonify({"error": "Conductor not initialized"}), 503

    run_id, error = conductor.cancel_plan(plan_name)

    if error == "plan_not_found":
        return jsonify({"error": f"Plan '{plan_name}' not found"}), 404
    if error == "not_running":
        return (
            jsonify(
                {
                    "error": f"Plan '{plan_name}' is not currently running",
                    "plan_name": plan_name,
                }
            ),
            409,
        )
    if error:
        return jsonify({"error": error}), 500

    logger.info(
        "Cancel requested for plan '%s' (run_id=%s)", plan_name, run_id
    )
    return (
        jsonify(
            {
                "cancelled": "requested",
                "plan": plan_name,
                "run_id": run_id,
                "note": "In-flight steps are being terminated; the plan is"
                        " marked stopped shortly.",
            }
        ),
        200,
    )


@app.route("/v1/conductor/plans/<plan_name>/report", methods=["GET"])
def conductor_plan_report(plan_name):
    """
    Serve one plan run's forensic report content.

    Query param ``run`` (optional): a run id as shown by status or a
    receipt — resolves that run's report file; omit for the plan's last
    run. The full file path rides in the response so the assistant can
    name (and later re-open) the exact artifact.

    Fail-closed: suppressed, never-run or missing reports return an
    error naming why — never fabricated content.
    """
    if conductor is None:
        return jsonify({"error": "Conductor not initialized"}), 503
    run_id = request.args.get("run") or None
    return jsonify(conductor.get_plan_report(plan_name, run_id)), 200


@app.route("/v1/conductor/status", methods=["GET"])
def conductor_status():
    """Get the status of all conductor plans."""
    if conductor is None:
        return jsonify({"error": "Conductor not initialized"}), 503
    return jsonify(conductor.get_status()), 200


@app.route("/v1/conductor/plans", methods=["GET"])
def list_conductor_plans():
    """List all loaded conductor plans with their metadata."""
    if conductor is None:
        return jsonify({"error": "Conductor not initialized"}), 503
    return jsonify(conductor.get_plans()), 200


@app.route("/v1/conductor/plans/schema", methods=["GET"])
def conductor_plan_schema():
    """The authoritative plan format contract (resources/contracts/
    bureau.plan.yml, loaded by plan_schema.py).

    Static payload — served whether or not the Conductor is initialized,
    so plan-authoring agents can ground themselves before anything runs.
    """
    return jsonify(get_plan_schema()), 200


@app.route("/v1/conductor/plans/validate", methods=["POST"])
def validate_conductor_plan():
    """Validate a plan draft: contract structure + semantic battery + roster.

    Layer 1 (source 'contract'): structural checks derived from the plan
    format contract — unknown keys, field types, required fields. Fail-closed
    for authored drafts; the file load path stays permissive (legacy plans
    keep loading).

    Layer 2 (source 'plan'): the real Plan battery via
    Plan.from_yaml_text() — references, dependency chains, cycles — run in
    this process with this config ('validate where you load').

    Layer 3 (source 'roster'): every skill step's capability id is checked
    against the same global capability payload the agent workers receive;
    unknown ids come back with the closest known matches. Skipped when the
    roster is not loaded yet (response carries roster_checked: false).

    All layers report into one errors list so a drafting agent gets the full
    correction surface per roundtrip. A completed validation is HTTP 200
    even when invalid — 'valid' carries the verdict.
    """
    body = request.get_json(force=True, silent=True) or {}
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        return jsonify(
            {
                "valid": False,
                "errors": [
                    {
                        "source": "request",
                        "message": "Missing 'text' (the plan YAML string)"
                        " in the request body.",
                    }
                ],
            }
        ), 400
    name = str(body.get("name") or "<draft>")
    base_dir = None
    if config_manager and config_manager.config_file_path:
        base_dir = Path(config_manager.config_file_path).parent / "bureau"

    errors = []

    # Layer 1: contract structure (needs the parsed raw mapping)
    raw = None
    try:
        raw = parse_plan_source(text, name=name, include_base=base_dir)
    except PlanValidationError as e:
        errors.append({"source": "contract", "message": str(e)})
    if raw is not None:
        errors.extend(
            {"source": "contract", "message": m}
            for m in validate_structure(raw)
        )

    # Layer 2: the real semantic battery (exact load pipeline)
    try:
        Plan.from_yaml_text(text, name=name, base_dir=base_dir)
    except PlanValidationError as e:
        errors.append({"source": "plan", "message": str(e)})
    except Exception as e:  # never let a draft crash the endpoint
        logger.exception("Unexpected error validating plan draft '%s'", name)
        errors.append(
            {"source": "plan", "message": f"Unexpected validation error: {e}"}
        )

    # Layer 3: capability roster existence + closest matches
    roster_checked = False
    if raw is not None and global_capabilities:
        roster_checked = True
        import difflib

        known = [
            c.get("name")
            for c in global_capabilities
            if isinstance(c, dict) and c.get("name")
        ]
        known_set = set(known)
        for step_name, step in raw.get("steps", {}).items():
            if not isinstance(step, dict) or step.get("type") != "skill":
                continue
            skill_id = step.get("skill")
            if skill_id in known_set:
                continue
            close = difflib.get_close_matches(
                str(skill_id), known, n=3, cutoff=0.4
            )
            hint = (
                f" Closest known capabilities: {', '.join(close)}."
                if close
                else " No similar capability is loaded."
            )
            errors.append(
                {
                    "source": "roster",
                    "message": (
                        f"step '{step_name}' references unknown capability"
                        f" '{skill_id}'.{hint}"
                    ),
                }
            )

    return jsonify(
        {
            "valid": not errors,
            "plan_name": name,
            "roster_checked": roster_checked,
            "errors": errors,
        }
    ), 200


@app.route("/v1/conductor/reload-plans", methods=["POST"])
def reload_conductor_plans():
    """Re-scan the plans directory without disturbing in-flight runs.

    Surgical (see Conductor.reload_plans): locks and status are preserved,
    in-flight plans keep their in-memory version even if their file broke
    or vanished. Never cancels executions. The receipt reports what was
    added/updated/kept/removed plus per-file parse errors.
    """
    if conductor is None:
        return jsonify({"error": "Conductor not initialized"}), 503
    return jsonify(conductor.reload_plans()), 200


@app.route("/v1/conductor/plans/<plan_name>/run", methods=["POST"])
def trigger_conductor_plan(plan_name):
    """
    Trigger a conductor plan on demand.

    Returns 202 with ``run_id`` on success.
    Returns 404 if the plan is unknown, 409 if it is already running or blocked by avoid_if.
    Returns 400 if a ``variables`` override names a variable the plan does not
    declare, or is not a mapping of scalars.
    """
    if conductor is None:
        return jsonify({"error": "Conductor not initialized"}), 503

    data = request.get_json(silent=True) or {}
    avoid_if = data.get("avoid_if")
    # Optional per-run overrides of the plan's own `variables` (e.g.
    # {"coin": "ETH"}); the Conductor rejects names the plan does not declare.
    variables = data.get("variables")

    run_id, error = conductor.trigger_plan(
        plan_name, avoid_if=avoid_if, variables=variables)

    if error == "plan_not_found":
        return jsonify({"error": f"Plan '{plan_name}' not found"}), 404
    if error and error.startswith("invalid_variables:"):
        return (
            jsonify(
                {
                    "error": error.split(":", 1)[1],
                    "plan_name": plan_name,
                }
            ),
            400,
        )
    if error == "already_running":
        return (
            jsonify(
                {
                    "error": f"Plan '{plan_name}' is already running",
                    "plan_name": plan_name,
                }
            ),
            409,
        )
    if error and error.startswith("avoid_condition_met:"):
        blocking_plan = error.split(":", 1)[1]
        return (
            jsonify(
                {
                    "error": f"Plan '{plan_name}' skipped because '{blocking_plan}' is currently running",
                    "plan_name": plan_name,
                    "blocking_plan": blocking_plan
                }
            ),
            409,
        )
    if error:
        return jsonify({"error": error}), 500

    logger.info("Plan '%s' triggered on demand (run_id=%s)", plan_name, run_id)
    return (
        jsonify(
            {
                "plan_name": plan_name,
                "run_id": run_id,
                "status": "started",
            }
        ),
        202,
    )


@app.route("/health", methods=["GET"])
def health_check():
    """Simple health check."""
    return jsonify({"status": "healthy", "service": "bureau"}), 200


if __name__ == "__main__":
    multiprocessing.freeze_support()

    # Initialize components before starting server
    args = parse_args()
    initialize_components()
    logging_manager.setup(log_level=args.log_level, log_name="bureau.log")

    # Graceful shutdown on SIGINT (Ctrl+C / Service.stop()) and SIGTERM
    signal.signal(signal.SIGINT, _request_shutdown)
    signal.signal(signal.SIGTERM, _request_shutdown)

    # Get port from config or default to 8001 (distinct from Orakle's 8000)
    config = config_manager.get_safe_config()
    port = config.get("bureau", {}).get("port", 8010)
    host = config.get("bureau", {}).get("host", "0.0.0.0")

    logger.info(f"Starting Bureau Server on {host}:{port}")
    # TODO: The Werkzeug dev server has no clean programmatic shutdown API
    # (its `werkzeug.server.shutdown` environ hook is dev-only and slated
    # for removal). When migrating to a production WSGI server, replace
    # the os._exit(0) in _graceful_shutdown with a proper server stop.
    try:
        app.run(host=host, port=port, debug=False, use_reloader=False)
    finally:
        if conductor:
            conductor.shutdown()
