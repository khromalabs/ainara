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

import copy
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional

from pycountry import languages

from ainara.framework.config import config
from ainara.framework.orakle_middleware import OrakleMiddleware
from ainara.framework.template_manager import TemplateManager

logger = logging.getLogger(__name__)

# Shape of a middleware-injected skill-result block. Any occurrence in
# MODEL-authored text is a forgery (see _scrub_forged_results).
_FORGED_RESULT_RE = re.compile(r"Orakle query\s+'[^']*'\s*result\s*:")

# Watchdog grace (2026-12-04 incident): skill-less turns granted after
# the corrective prompt fires before the run is hard-aborted. The
# corrective prompt needs room to work — an immediate abort at the
# threshold threw away a mostly-complete run — but the grace stays
# bounded so a deadlocked agent cannot stall its caller for long.
_WATCHDOG_GRACE_TURNS = 2

# Turn-budget derivation (context-window-scaled): a turn's context
# growth is dominated by injected skill results (a search result is
# ~1-3K tokens, a full-page fetch 10-20K), plus narration and the
# per-turn prompts — ~6K tokens per turn on average. The base window
# comes from the SHARED window derivation (see _resolve_turn_budget):
# resolved window → effective-context ceiling → reserve, so the turn
# budget lives in the same zone every other window-derived budget
# assumes. Bounded both ways so tiny local models still get a
# workable floor and no model gets an unbounded run. A user who wants
# a fixed budget regardless of context size sets
# bureau.agent.max_turns instead.
_TURN_BUDGET_TOKENS_PER_TURN = 6000
_TURN_BUDGET_MIN_TURNS = 8
_TURN_BUDGET_MAX_TURNS = 48
# Fallback budget when no usable window can be resolved at all
# (generous: the known-good historical default).
_TURN_BUDGET_FALLBACK_TURNS = 20

# Self-extension: a run still demonstrating progress (a skill executed
# within the last few turns) may earn extra turns beyond its base
# budget, up to a ceiling derived WITHOUT the effective-context cap
# (see _resolve_extension_ceiling). Extension is opt-in by progress —
# the watchdog kills unproductive runs long before the budget could
# bind — and only DERIVED budgets extend: explicit budgets (plan
# steps, the offload envelope) are designed envelopes, not estimates.
_TURN_EXTENSION_GRANT_SHARE = 0.5
_TURN_EXTENSION_MAX_GRANTS = 2
_TURN_EXTENSION_PRODUCTIVITY_TURNS = 3


class Agent:
    """
    Autonomous Agent that executes tasks using LLM and Orakle skills.

    The Agent operates in a loop:
    1. Receives a goal.
    2. Thinks (LLM).
    3. Acts (OrakleMiddleware executes skills).
    4. Observes (Result added to history).
    5. Repeats until the goal is met or no skills are used (final answer).
    """

    def __init__(
        self,
        llm,
        orakle_middleware: OrakleMiddleware,
        blueprint: Dict[str, Any],
        system_message: str,
        user_context: Optional[Dict[str, Any]] = None,
        conductor_agent: bool = False,
        journal_queue=None,
    ):
        """
        Initialize the Agent.

        Args:
            llm: The LLM backend instance.
            orakle_middleware: The middleware for skill execution.
            blueprint: Configuration dict defining the agent's persona and capabilities.
            Expected keys: 'name', 'system_message', 'allowed_skills'.
            user_context: Optional context about the user (e.g. profile summary).
        """
        self.llm = llm
        self.orakle_middleware = orakle_middleware
        self.blueprint = blueprint
        self.user_context = user_context or {}
        self.template_manager = TemplateManager()
        self.system_message = system_message + blueprint.get(
            "system_message", ""
        )
        self.name = blueprint.get("name", "Agent")
        # TODO Limit available skills?
        self.allowed_skills = blueprint.get("allowed_skills", ["*"])
        # Context will be initialized per run
        self.context = None
        self.current_lang_code = self.user_context.get(
            "language", config.get("stt.language", "en")
        )
        self.current_language = languages.get(
            alpha_2=self.current_lang_code
        ).name
        self.conductor_agent = conductor_agent
        # Run journal (issue #26): structured progress entries appended per
        # turn. The single artifact backing progress reporting, cancellation
        # reports and (later) resume. journal_queue, when provided, mirrors
        # each entry to the parent process so Bureau can expose them
        # mid-run.
        self.journal: List[Dict[str, Any]] = []
        self.journal_queue = journal_queue
        logger.info(
            f"AGENT self.current_lang_code: {self.current_lang_code}"
            f" self.current_language: {self.current_language}"
        )

    _FORGED_REMOVAL_NOTE = (
        "\n[System: fabricated skill result removed — results are only "
        "injected after a real skill execution.]\n"
    )

    # Watchdog corrective prompt (fixed text is fine: this is a prompt
    # to the model, not user-facing speech — same precedent as the
    # forged-result warning). It points at the canonical tag form
    # instead of re-teaching it: the per-turn skills_hint already
    # carries it on every turn, and a second copy here could drift.
    _WATCHDOG_CORRECTIVE_PROMPT = (
        "Your recent responses have announced actions but executed "
        "none: no <orakle> tag was emitted, so no skill ran and no "
        "result was injected into this conversation. Narrating an "
        "intention is not an action. The only way to interact with the "
        "world is the tag form shown in the INSTRUCTIONS block: "
        "<orakle query=\"action intent\">data the intent acts "
        "upon</orakle>. Emit a well-formed tag now to continue "
        "working — or, only if the goal is already achieved or truly "
        "cannot be advanced with the information gathered so far, "
        "declare completion with <goal_complete>true</goal_complete> "
        "and <final_answer>."
    )

    _SALVAGE_PROMPT_TEMPLATE = (
        "The turn limit for this run has been reached without "
        "completing the goal. Produce your final answer NOW, using "
        "ONLY the information already gathered in this conversation. "
        "Do not attempt any further ORAKLE commands — no new "
        "information can be gathered anymore. Report faithfully what "
        "was found, and state plainly which parts of the goal could "
        "not be verified or completed. If work remains, end with a "
        "concrete proposal to split the REMAINING work into "
        "self-contained follow-up queries — each one feasible as a "
        "single research run — grounded in what this conversation "
        "already established; the user can send any of them as a new "
        "request. Answer in {language}."
    )

    # Orakle-shaped output that must never leak into a salvage answer:
    # the salvage turn runs outside the middleware (no skill execution
    # is wanted), so any tag the model emits anyway is stripped — a
    # complete tag with its content, an unclosed tag (and everything
    # after it: an unverifiable intent to act), or a stray remnant.
    _SALVAGE_TAG_RE = re.compile(
        r"<orakle\b[^>]*>.*?</orakle\s*>"
        r"|<orakle\b.*\Z"
        r"|</orakle\s*>",
        re.DOTALL | re.IGNORECASE,
    )

    _SALVAGE_COMPLETION_TAG_RE = re.compile(
        r"</?(?:goal_complete|final_answer|failure_reason)\s*>",
        re.IGNORECASE,
    )

    @staticmethod
    def _scrub_forged_results(text: str, first_signal_pos: Optional[int]):
        """Remove model-authored 'Orakle query … result:' blocks.

        Legitimate result blocks are injected by the middleware AFTER the
        first _orakle_loading_signal_ of the turn; model-authored text can
        only exist before it. Anything matching the result-block shape in
        [0, first_signal_pos) is therefore a forgery and is purged, along
        with any (suspect) model text that follows it in that region.
        """
        end = first_signal_pos if first_signal_pos is not None else len(text)
        match = _FORGED_RESULT_RE.search(text, 0, end)
        if not match:
            return text
        return (
            text[: match.start()]
            + Agent._FORGED_REMOVAL_NOTE
            + text[end:]
        )

    def _journal(self, entry_type: str, **fields: Any) -> None:
        """Append a structured entry to the run journal (issue #26)."""
        entry = {"ts": time.time(), "type": entry_type, **fields}
        self.journal.append(entry)
        if self.journal_queue is not None:
            try:
                self.journal_queue.put(entry, timeout=1)
            except Exception as e:
                logger.warning(f"Journal mirror failed: {e}")

    def _parse_goal_completion(self, text: str) -> tuple[Optional[bool], dict]:
        """
        Parse goal completion tags from agent response.

        Args:
            text: The agent's response text

        Returns:
            Tuple of (goal_complete: bool or None, data: dict)
            - goal_complete: True if achieved, False if failed, None if no tags found
            - data: Dictionary with 'final_answer' and optionally 'failure_reason'
        """
        import re

        # Check for goal_complete tag
        complete_match = re.search(
            r"<goal_complete>(true|false)</goal_complete>",
            text,
            re.IGNORECASE | re.DOTALL,
        )

        if not complete_match:
            return None, {}

        goal_achieved = complete_match.group(1).lower() == "true"

        # Extract final_answer
        answer_match = re.search(
            r"<final_answer>(.*?)</final_answer>",
            text,
            re.IGNORECASE | re.DOTALL,
        )
        final_answer = answer_match.group(1).strip() if answer_match else text

        data = {"final_answer": final_answer}

        # Extract failure_reason if present
        if not goal_achieved:
            reason_match = re.search(
                r"<failure_reason>(.*?)</failure_reason>",
                text,
                re.IGNORECASE | re.DOTALL,
            )
            if reason_match:
                data["failure_reason"] = reason_match.group(1).strip()

        return goal_achieved, data

    def _salvage_final_answer(
        self,
        turn: int,
        skills_executed: List[str],
        final_response: str,
        failure_reason: str,
    ) -> dict:
        """Best-effort answer from gathered data on an uncompleted run.

        Shared closing turn for both uncompleted endings — the watchdog
        abort (action contract failed) and budget exhaustion (all
        extension grants consumed or no extension room). The
        conversation may already hold most of the goal's data: one
        final LLM turn — deliberately OUTSIDE the middleware, so no
        tag it emits can execute — turns that data into an honest
        partial answer, states what remains unverified, and proposes
        splitting the remaining work into follow-up rounds. Failure to
        salvage falls back to returning the last narration with the
        caller-supplied failure_reason.
        """
        logger.warning(
            "Agent '%s': %s — salvaging a best-effort answer from the "
            "gathered data (turn %d).",
            self.name,
            failure_reason,
            turn,
        )
        salvage_prompt = self._SALVAGE_PROMPT_TEMPLATE.format(
            language=self.current_language
        )
        self.llm.add_msg(salvage_prompt, self.context, "user")
        logger.info(f"\nUSER:\n{salvage_prompt}\n\n")

        salvage_text = None
        try:
            salvage_text = self.llm.chat(
                chat_history=self.context, stream=False
            )
        except Exception as e:
            logger.warning(
                "Agent '%s': salvage turn failed: %s", self.name, e
            )

        if salvage_text:
            salvage_text = self._SALVAGE_TAG_RE.sub("", salvage_text).strip()
            # Model-imitated framework signals have no place in a
            # user-facing answer.
            salvage_text = "\n".join(
                line
                for line in salvage_text.splitlines()
                if "_orakle_" not in line
            ).strip()
            _, salvage_data = self._parse_goal_completion(salvage_text)
            salvage_text = self._SALVAGE_COMPLETION_TAG_RE.sub(
                "", salvage_data.get("final_answer", salvage_text)
            ).strip()

        if salvage_text:
            self.llm.add_msg(salvage_text, self.context, "assistant")
            self._journal(
                "done",
                success=False,
                turns_used=turn,
                skills_executed=skills_executed,
                salvaged=True,
                failure_reason=failure_reason,
            )
            return {
                "response": salvage_text,
                "turns_used": turn,
                "skills_executed": skills_executed,
                # Accepted by the caller (no provider retry): the
                # answer is partial but usable — the salvage_reason
                # carries the forensics.
                "failure_reason": None,
                "salvaged": True,
                "salvage_reason": failure_reason,
            }

        # Salvage produced nothing usable: fail as before, returning
        # the last model-authored response.
        self._journal(
            "done",
            success=False,
            turns_used=turn,
            skills_executed=skills_executed,
            failure_reason=failure_reason,
        )
        return {
            "response": final_response,
            "turns_used": turn,
            "skills_executed": skills_executed,
            "failure_reason": failure_reason,
        }

    def _resolve_turn_budget(self) -> int:
        """Turn budget when the caller passes none.

        Priority: the user's configured override
        (bureau.agent.max_turns — a forced fixed budget, honored
        verbatim regardless of context size), else derived from the
        SHARED window derivation every other window-derived budget
        uses — OrakleMiddleware._usable_context_tokens(): backend-
        resolved window (explicit config → backend → kind-aware
        default, floored), capped by the effective-context ceiling
        (orakle.context.effective_window_cap — the research-backed
        long-context degradation bound, 128K by default), minus the
        reserve percentage. Reusing it (instead of a second derivation)
        keeps the turn budget inside the same zone the interpretation
        ledger and the offload escalator already assume.
        """
        configured = config.get("bureau.agent.max_turns")
        if configured:
            return max(1, int(configured))
        usable_tokens = 0
        try:
            # Private by naming convention, shared by design: its
            # docstring is the contract ("the one derivation every
            # window-derived check shares").
            usable_tokens = int(
                self.orakle_middleware._usable_context_tokens()
            )
        except Exception as e:
            logger.warning(
                "Could not resolve usable context for turn budget "
                f"derivation: {e}"
            )
        if usable_tokens <= 0:
            return _TURN_BUDGET_FALLBACK_TURNS
        derived = round(usable_tokens / _TURN_BUDGET_TOKENS_PER_TURN)
        return max(
            _TURN_BUDGET_MIN_TURNS,
            min(_TURN_BUDGET_MAX_TURNS, derived),
        )

    def _resolve_extension_ceiling(self, base_turns: int) -> int:
        """Hard ceiling a productive run may self-extend up to.

        Same per-turn math as the base budget, but derived from the
        RAW resolved window: the effective-context cap protects the
        quality zone of single-payload interpretation, while a
        productive agent run is a different profile — needle-retrieval
        over mostly-recent results, older findings compressed into the
        model's own narration — and the alternative to extending is
        failing the user's task mid-work. Safety rests on the progress
        gate and _TURN_BUDGET_MAX_TURNS, not on the cap. Falls back to
        the base budget (no extension room) when no window can be
        resolved.
        """
        window = 0
        try:
            window = int(self.llm.get_context_window())
        except Exception as e:
            logger.warning(
                "Could not resolve context window for extension "
                f"ceiling: {e}"
            )
        if window <= 0:
            return base_turns
        reserve_pct = getattr(
            self.orakle_middleware, "context_reserve_pct", 25
        )
        reserve_pct = min(max(reserve_pct, 0), 90)
        usable = int(window * (100 - reserve_pct) / 100)
        derived = round(usable / _TURN_BUDGET_TOKENS_PER_TURN)
        return max(base_turns, min(_TURN_BUDGET_MAX_TURNS, derived))

    def run(self, goal: str, max_turns: Optional[int] = None) -> dict:
        """
        Execute the agent loop to achieve the goal.

        Args:
            goal: The objective for the agent.
            max_turns: Safety limit to prevent infinite loops. None
                (default) derives the budget: the configured override
                (bureau.agent.max_turns) if set, else scaled from the
                model's context window (see _resolve_turn_budget).
                Callers with a designed budget (plan steps) pass it
                explicitly and always win. Derived budgets may
                self-extend while the run keeps demonstrating progress
                (up to _resolve_extension_ceiling); explicit budgets
                never extend.

        Returns:
            Dictionary with:
                - response: The final text response for the user
                - turns_used: Number of turns executed
                - skills_executed: List of unique skill IDs used
                - failure_reason: Explanation if goal not achieved (None if successful)
        """
        logger.info(f"Agent '{self.name}' starting run. Goal: {goal}")
        # Resolve the turn budget BEFORE anything records it: the
        # system message and the run journal both state the resolved
        # figure. Explicit budgets (plan steps, the offload envelope)
        # are designed envelopes and never self-extend; only derived
        # budgets do (progress-gated, see the loop bottom).
        budget_derived = max_turns is None
        if budget_derived:
            max_turns = self._resolve_turn_budget()
        base_max_turns = max_turns
        extension_ceiling = (
            self._resolve_extension_ceiling(base_max_turns)
            if budget_derived
            else base_max_turns
        )
        extensions_used = 0
        self._journal(
            "run_start",
            goal=goal,
            max_turns=max_turns,
            extension_ceiling=extension_ceiling,
        )

        # TODO add user profile, maybe memories as well?
        # user_profile = self.user_context.get("user_profile_summary", "")

        # Initialize context for this run

        self.context: List[str] = []
        system_message = (
            f"{self.system_message}\nIMPORTANT: Never extend your work over "
            f" {max_turns} turns of conversation, that's the server hard"
            " cut limit."
        )
        self.llm.add_msg(system_message, self.context, "system")

        # Track execution metadata
        skills_executed = []
        last_intent = {}

        # Build skills hint text from available capabilities
        skills_names = [
            skill["name"] for skill in self.orakle_middleware.capabilities
        ]
        skills_hint_text = ", ".join(skills_names)

        # Planning phase: Ask agent to create a plan before execution
        planning_prompt = (
            f"Goal: {goal}\n\n"
            "Before starting execution, create a brief plan:\n"
            "1. What are the main steps needed to achieve this goal?\n"
            "2. What information might you need to gather?\n\n"
            "After outlining your plan, begin execution."
        )
        self.llm.add_msg(planning_prompt, self.context, "user")
        logger.info(f"\nUSER:\n{planning_prompt}\n\n")

        final_response = ""
        turn = 0
        max_turns_without_skills = 3
        turn_without_skills = 0
        # Turn number when the watchdog corrective prompt was last
        # issued (None = no active corrective cycle). Reset on skill
        # execution so a later stall earns a fresh corrective cycle.
        corrective_turn: Optional[int] = None
        trailing_text_violation = False

        while turn < max_turns:
            turn += 1
            logger.info(f"Agent '{self.name}' - Turn {turn}/{max_turns}")

            # Inject skills hint into the last user message
            if (
                skills_hint_text
                and self.context
                and self.context[-1]["role"] == "user"
            ):
                if self.conductor_agent:
                    skills_hint_final_answer = ""
                else:
                    skills_hint_final_answer = """
ADDITIONAL INSTRUCTIONS FOR THE <final_answer> block:
- Use standard Markdown triple backtick blocks (e.g. ```python sample_variable=1```) to enclose blocks of code and tables.
- Any received block with this exact format: `_orakle_nexus_data_|{{json block}}` must be reproduced verbatim.
"""
                skills_hint = f"""
INSTRUCTIONS:
- Review ALL the information gathered in this conversation.
- If goal has not been achieved yet continue using skills to finish the task, via using <orakle query="action intent">data the intent acts upon</orakle>. The query attribute states the ACTION INTENT only — short and self-contained; the tag content ALWAYS carries the data the intent acts upon, even minimally (every action has a subject: restate it in the content, e.g. query "get current time" → content "current time"). Empty content, content duplicating the attribute, or detail packed into the attribute are all rejected by the system.
- If an attempt to achieve the goal failed, avoid repeating the same intent. Try different strategies while also keeping the work within the specified max turn limits ({max_turns}).
- As soon goal is achieved, respond with this specific format:

<goal_complete>true</goal_complete>
<final_answer>Final response to the user in {self.current_language}. IMPORTANT: INCLUDE HERE ALL THE RELEVANT INFORMATION GATHERED ABOUT THE GOAL</final_answer>

{skills_hint_final_answer}

IMPORTANT: The limit to achieve the goal is {max_turns} turns of conversation. Use the <orakle query="action intent">data the intent acts on</orakle> tag for queries about real time data or external actions.
Attempt a single action per ORAKLE query. Use multiple queries if necessary.
"""
                if trailing_text_violation:
                    skills_hint += """
ORAKLE POLICY REMINDER: After one or more <orakle query="...">...</orakle> tags, do NOT add any additional text, commentary, or explanation. The system will discard anything after the closing </orakle> tag. Place all your reasoning BEFORE the orakle tag, then end your response immediately after it.
"""

                # Create a copy to avoid polluting the actual history
                turn_context = copy.deepcopy(self.context)
                turn_context[-1]["content"] += skills_hint
                if turn == 1:
                    logger.info(
                        f"\nUSER + HINT:\n{turn_context[-1]["content"]}\n\n"
                    )
            else:
                turn_context = self.context

            # 1. Call LLM with current history
            # We use stream=True because OrakleMiddleware expects a generator
            llm_stream = self.llm.chat(chat_history=turn_context, stream=True)

            # 2. Process through OrakleMiddleware
            # The middleware handles skill detection, execution, and interpretation.
            # We pass our context (chat history) directly.
            processed_stream = self.orakle_middleware.process_stream(
                llm_stream,
                self.context,
                agentic_mode=True,
                current_language=self.current_language,
            )

            turn_response = ""
            skill_executed = False
            forged_result = False
            first_signal_pos = None
            turn_skills = []

            # 3. Consume the stream
            for chunk in processed_stream:
                if isinstance(chunk, str):
                    # Check for the internal signal that OrakleMiddleware emits
                    # when a skill is about to be executed.
                    if "_orakle_loading_signal_" in chunk:
                        # Extract skill_id from signal format: _orakle_loading_signal_|skill_id
                        if "|" in chunk:
                            skill_id = chunk.split("|", 1)[1].strip()
                            if skill_id and skill_id not in skills_executed:
                                skills_executed.append(skill_id)
                            if skill_id not in turn_skills:
                                turn_skills.append(skill_id)
                        # No live journaling here: the intent rides in
                        # the command trace right behind this signal,
                        # and THAT is the one journaled label — skill
                        # plus intent, nothing flickers on the com-ring.
                        skill_executed = True
                        # Everything the middleware yields from now on is
                        # system-injected (results); model-authored text
                        # can only exist before this point.
                        if first_signal_pos is None:
                            first_signal_pos = len(turn_response)
                        # We don't add the signal to the final text response
                        continue
                    if "_orakle_trailing_text_discarded_" in chunk:
                        trailing_text_violation = True
                        continue
                    if "_orakle_forged_result_" in chunk:
                        forged_result = True
                        continue
                    if "_orakle_agent_progress_" in chunk:
                        # Run-journal progress relay (#26): not agent
                        # content, never part of the turn response.
                        continue
                    if "_orakle_command_trace_" in chunk:
                        # Command trace record: framework-written
                        # history-bound record of an executed command.
                        # Not agent content, never part of the turn
                        # response (the run journal already records
                        # skill starts from the loading signal).
                        # The intent query rides in the trace
                        # (skill_id|intent): journal it as a follow-up
                        # label so the com-ring shows WHAT the agent is
                        # using the skill for, not just which skill —
                        # repeated use of one skill otherwise reads as
                        # a stuck "Using search_web" (#35).
                        # The intent query rides in the trace
                        # (skill_id|intent): journal ONE label per
                        # execution — skill plus intent — so the
                        # com-ring shows WHAT the agent is using the
                        # skill for; repeated use of one skill
                        # otherwise reads as a stuck label (#35).
                        if chunk.count("|") >= 2:
                            _, trace_skill, trace_intent = chunk.split(
                                "|", 2
                            )
                            trace_skill = trace_skill.strip()
                            # 60 chars max: the com-ring status line is
                            # narrow — the intent must fit beside the
                            # skill name. Cut on a word boundary and
                            # mark the cut with an ellipsis so the UI
                            # reads as "there is more", not as a
                            # complete sentence that happens to end
                            # mid-thought.
                            trace_intent = " ".join(trace_intent.split())
                            if len(trace_intent) > 60:
                                trace_intent = (
                                    trace_intent[:60]
                                    .rsplit(" ", 1)[0]
                                    .rstrip(" ,;:-")
                                    + "…"
                                )
                            if trace_skill and trace_intent:
                                last_intent[trace_skill] = trace_intent
                                self._journal(
                                    "skill_start",
                                    skill=trace_skill,
                                    intent=trace_intent,
                                )
                        continue
                    turn_response += chunk
                elif isinstance(chunk, dict):
                    # Handle structured data (e.g. Nexus components)
                    # For a headless agent, we might just log this or append a summary
                    if chunk.get("type") == "nexus_skill_result":
                        skill_executed = True
                        desc = (
                            f"\n\n_orakle_nexus_data_|{json.dumps(chunk)}\n\n"
                        )
                        turn_response += f"\n{desc}\n"

            logger.info(f"Executed skill in last turn: {skill_executed}")

            # 3b. Fabrication guard (loop-side invariant): legitimate
            # 'Orakle query … result:' blocks only exist at/after the
            # first _orakle_loading_signal_ of the turn — model-authored
            # text can only exist before it. Anything matching the
            # result-block shape in the model region is a forgery and is
            # purged. The middleware's _orakle_forged_result_ sentinel is
            # an additional early signal, but enforcement never depends
            # on it.
            scrubbed = self._scrub_forged_results(
                turn_response, first_signal_pos
            )
            if scrubbed != turn_response:
                forged_result = True
                turn_response = scrubbed
                logger.warning(
                    "Agent '%s': turn %d contained a self-written 'Orakle "
                    "query ... result:' block — purged before it could "
                    "reach the context log.", self.name, turn
                )

            # 4. Update History
            self.llm.add_msg(turn_response, self.context, "assistant")
            logger.info(f"\nAGENT: {turn_response}\n\n")
            final_response = turn_response

            # Log the LLM output for debugging
            logger.info(f"Turn {turn} LLM output:\n{turn_response}")
            logger.debug(f"Turn {turn} response length: {len(turn_response)}")

            # 5. Check for goal completion tags
            goal_complete, completion_data = self._parse_goal_completion(
                turn_response
            )

            if forged_result and goal_complete is not None:
                # A turn that fabricated skill results cannot be trusted
                # to declare completion: ignore the tags and force a
                # corrective turn (the scrub already removed any tags
                # inside the purged region; this covers tags outside it).
                logger.warning(
                    "Agent '%s': turn %d fabricated skill results and "
                    "declared goal completion — completion ignored, "
                    "corrective turn forced.", self.name, turn
                )
                goal_complete = None

            # Journal: per-turn progress entry (issue #26). The label
            # prefers the executed skill; skill-less runs (e.g. the
            # offload digestion agent) fall back to a trimmed excerpt of
            # the turn's own output so the com-ring can show the stage.
            if turn_skills:
                # Keep the turn label continuous with the live label:
                # same skill and same intent — a plain label here would
                # overwrite the intent the com-ring just showed and
                # read as if the detail was lost.
                turn_last_skill = turn_skills[-1]
                turn_label = f"Using {turn_last_skill}"
                turn_intent = last_intent.get(turn_last_skill)
                if turn_intent:
                    turn_label += f": {turn_intent}"
            elif "[__AINARA_GUARDRAIL__]" in turn_response:
                # Guardrail-correction turn: the "response" is the
                # framework's own correction text, not agent speech
                # (2026-12-17 forensics: journaling its raw head leaked
                # the [__AINARA_GUARDRAIL__] sentinel out of the agent
                # sandbox via the progress relay, and the main-stream
                # guardrail scanner false-tripped on it, resetting the
                # whole conversation turn and orphaning this agent).
                # Journal a neutral mechanical label instead.
                turn_label = "Adjusting command"
            elif goal_complete is True:
                turn_label = "Finalizing report"
            else:
                turn_label = " ".join(turn_response.split())[:60]
                turn_label = turn_label or "Reasoning"
            self._journal(
                "turn", index=turn, label=turn_label, skills=turn_skills
            )

            if goal_complete is True:
                # # Agent explicitly signaled completion or failure
                # if goal_complete:
                logger.info("Agent signaled goal completion (success)")
                self._journal(
                    "done",
                    success=True,
                    turns_used=turn,
                    skills_executed=skills_executed,
                )
                return {
                    "response": completion_data.get(
                        "final_answer", turn_response
                    ),
                    "turns_used": turn,
                    "skills_executed": skills_executed,
                    "failure_reason": None,
                }

            # Watchdog: "no skills used" is a failure criterion only for
            # agents that HAVE skills to use — it detects an agent
            # chatting instead of acting. Skill-less agents (#26
            # offload-digest comprehension agents, allowed_skills: [] by
            # design: they are the sanitization boundary and can never
            # call skills) are judged solely by their final answer, so
            # this heuristic must never fire for them.
            #
            # Two-stage response (2026-12-04 incident: a run aborted at
            # turn 11/15 after the model announced actions in four
            # consecutive turns — "Executing the verification search…:" —
            # without ever emitting the <orakle> tag, discarding a
            # mostly-complete run). Crossing the threshold now issues a
            # corrective evaluation prompt first (same pattern as the
            # forged-result warning); only after _WATCHDOG_GRACE_TURNS
            # further skill-less turns does the abort fire, and the
            # abort salvages a best-effort answer from the data already
            # gathered instead of returning the last narration.
            watchdog_abort = False
            if not skill_executed and self.allowed_skills:
                turn_without_skills = turn_without_skills + 1
                if (
                    turn_without_skills
                    > max_turns_without_skills + _WATCHDOG_GRACE_TURNS
                ):
                    watchdog_abort = True
                elif (
                    turn_without_skills > max_turns_without_skills
                    and corrective_turn is None
                ):
                    corrective_turn = turn
                    logger.warning(
                        "Agent '%s': %d consecutive turns without "
                        "executing any command (turn %d) — corrective "
                        "guidance issued.",
                        self.name,
                        turn_without_skills,
                        turn,
                    )
            else:
                # Reset on successful skill use: a later stall earns a
                # fresh corrective cycle.
                turn_without_skills = 0
                corrective_turn = None

            if watchdog_abort:
                return self._salvage_final_answer(
                    turn=turn,
                    skills_executed=skills_executed,
                    final_response=final_response,
                    failure_reason=(
                        f"{turn_without_skills} consecutive turns without "
                        "executing any command (corrective guidance "
                        f"issued at turn {corrective_turn})"
                    ),
                )

            # Self-extension (derived budgets only): at budget
            # exhaustion, a still-productive run earns one grant of
            # +50% of its base budget (bounded by the extension
            # ceiling), instead of dying mid-work. The model is told
            # mechanically — it was announced a hard cut that just
            # moved, and must not wrap up early against the old figure.
            extension_notice = None
            if (
                turn >= max_turns
                and budget_derived
                and extensions_used < _TURN_EXTENSION_MAX_GRANTS
                and turn_without_skills < _TURN_EXTENSION_PRODUCTIVITY_TURNS
                and extension_ceiling > max_turns
            ):
                grant = min(
                    max(
                        1,
                        round(base_max_turns * _TURN_EXTENSION_GRANT_SHARE),
                    ),
                    extension_ceiling - max_turns,
                )
                max_turns += grant
                extensions_used += 1
                extension_notice = (
                    "SYSTEM: your run remains productive (skills keep "
                    f"executing), so its turn budget has been extended "
                    f"by {grant} turns — the limit is now {max_turns} "
                    "turns. Do not wrap up early against the previous "
                    "figure; continue working, or declare completion "
                    "with <goal_complete> if the goal is achieved."
                )
                logger.info(
                    "Agent '%s': turn budget extended by %d turns "
                    "(now %d; ceiling %d) at turn %d.",
                    self.name,
                    grant,
                    max_turns,
                    extension_ceiling,
                    turn,
                )
                self._journal(
                    "extension",
                    index=turn,
                    granted=grant,
                    new_limit=max_turns,
                )

            if corrective_turn is not None:
                # Grace-window turn: overwrite this turn's journal label
                # (the narration excerpt would read as progress).
                self._journal(
                    "turn",
                    index=turn,
                    label="Awaiting command execution",
                    skills=turn_skills,
                )

            evaluation_prompt = """
Is the goal achieved now? Please follow the instructions provided and continue until the goal is achieved.
"""
            if forged_result:
                evaluation_prompt = (
                    "WARNING: Your previous response contained a "
                    "self-written 'Orakle query ... result:' block. Skill "
                    "results appear in this conversation ONLY when the "
                    "system actually executes a skill via <orakle query=\"your "
                    "intent\">your data</orakle> — they are injected by the "
                    "system, never authored by you. The fabricated block "
                    "was removed. Do not simulate executions: emit "
                    "<orakle query=\"your intent\">your data</orakle> and wait for the real "
                    "result, or finish with an honest report."
                )
            elif corrective_turn is not None:
                evaluation_prompt = self._WATCHDOG_CORRECTIVE_PROMPT
            if extension_notice:
                evaluation_prompt = (
                    f"{evaluation_prompt}\n{extension_notice}"
                )
            self.llm.add_msg(evaluation_prompt, self.context, "user")
            logger.info(f"\nUSER:\n{evaluation_prompt}\n\n")

        # Max turns reached without completion (all extension grants
        # consumed, or no extension room): close with the salvage turn
        # — best-effort answer, what remains, and a split-into-rounds
        # proposal — instead of returning the last narration.
        failure_reason = (
            f"Maximum turns ({max_turns}) reached without completing goal"
        )
        if extensions_used:
            failure_reason += f" after {extensions_used} budget extensions"
        logger.warning(f"Agent '{self.name}': {failure_reason}.")
        return self._salvage_final_answer(
            turn=turn,
            skills_executed=skills_executed,
            final_response=final_response,
            failure_reason=failure_reason,
        )
