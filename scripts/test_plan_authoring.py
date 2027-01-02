#!/usr/bin/env python3
"""Phase 2 verification: the plan-authoring machinery (plan-builder §3.6).

Covers the four mechanisms the authoring routine rides on, each tested
against the REAL production code (no mocks of the machinery under test):

1. The ID-full capability roster (capability_roster.py): exact ids,
   required params, closed enumerations, hidden params excluded — the
   authoring agent's artifact vocabulary.
2. The blueprint flag: capability_view=authoring swaps the ID-free
   digest for the ID-full roster in Bureau's spawn path (server.py
   build_agent_menu).
3. The verbatim parameter pipeline: payload flag (capabilities/skills.py)
   → format_skill_block advertisement → mechanical fenced-block
   extraction in the middleware (orakle_middleware.py). The large
   mechanical payload (a plan YAML draft) must cross from the agent's
   tag content to execution byte-exact, never re-typed by the selection
   LLM.
4. The named-routine surface (bureau/routines.py + endpoints): the seed
   plan_authoring routine is listed and its runner validates input; the
   blueprint carries the authoring contract (capability_view,
   allowed_skills, system_message).

Run: python scripts/test_plan_authoring.py
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ainara.framework.capability_roster import build_capability_roster  # noqa: E402


def _plans_payload():
    """The real agent_plans parameter payload, via the production
    inspector (the same path Orakle's /capabilities endpoint uses)."""
    from ainara.framework.capabilities.skills import _get_method_details
    from ainara.orakle.skills.agent.plans import AgentPlans

    return _get_method_details(AgentPlans, "run", "agent_plans")


class TestCapabilityRoster(unittest.TestCase):
    """The ID-full projection: artifact vocabulary, payload-derived."""

    def _caps(self):
        return [
            {
                "name": "agent_plans",
                "description": (
                    "Relays the plan artifact surface to Bureau. Second"
                    " sentence must not survive the gloss cap when it"
                    " pushes past the bound."
                ),
                "run_info": {
                    "parameters": {
                        "action": {
                            "type": "one of: 'schema', 'check', 'save',"
                            " 'list'",
                            "required": True,
                        },
                        "yaml_text": {
                            "type": "string",
                            "required": False,
                        },
                        "_chat_history": {
                            "type": "list",
                            "required": False,
                            "hidden": True,
                        },
                    }
                },
            },
            {
                "name": "weather",
                "description": "Provides the current weather.",
                "run_info": {"parameters": {}},
            },
        ]

    def test_ids_are_exact_and_sorted(self):
        roster = build_capability_roster(self._caps())
        self.assertIn("- agent_plans:", roster)
        self.assertIn("- weather:", roster)
        self.assertLess(roster.index("- agent_plans"), roster.index("- weather"))

    def test_required_params_and_closed_enums(self):
        roster = build_capability_roster(self._caps())
        self.assertIn("requires: action", roster)
        # Fixed enumeration COMPLETE and closed: every value, no ellipsis.
        self.assertIn("schema|check|save|list", roster)
        self.assertNotIn("|read", roster)
        self.assertNotIn("etc.", roster)

    def test_hidden_params_excluded(self):
        roster = build_capability_roster(self._caps())
        self.assertNotIn("_chat_history", roster)
        self.assertIn("optional: yaml_text", roster)

    def test_gloss_is_first_sentence_bounded(self):
        roster = build_capability_roster(self._caps())
        line = next(
            ln for ln in roster.splitlines() if ln.startswith("- agent_plans")
        )
        # First sentence only, trailing period stripped
        self.assertIn("Relays the plan artifact surface to Bureau", line)
        self.assertNotIn("Second sentence", line)

    def test_empty_payload(self):
        self.assertEqual(build_capability_roster([]), "")

    def test_real_agent_plans_payload(self):
        """The roster over the REAL agent_plans payload names the skill
        with its real action enumeration — the vocabulary the authoring
        agent will actually see."""
        details = _plans_payload()
        caps = [
            {
                "name": "agent_plans",
                "description": "Relays the plan artifact surface.",
                "run_info": {"parameters": details["parameters"]},
            }
        ]
        roster = build_capability_roster(caps)
        self.assertIn("- agent_plans:", roster)
        self.assertIn("yaml_text", roster)


class TestAuthoringViewFlag(unittest.TestCase):
    """capability_view=authoring swaps digest for roster; vocabulary is
    not permission — the roster covers the FULL payload."""

    def test_authoring_flag_selects_roster_over_full_payload(self):
        from ainara.bureau.server import build_agent_menu

        full_payload = [
            {"name": "weather", "description": "Provides weather.", "run_info": {"parameters": {}}},
            {"name": "search_web", "description": "Searches the web.", "run_info": {"parameters": {}}},
        ]
        executable = [full_payload[0]]  # allowed_skills subset
        menu = build_agent_menu(
            blueprint={"capability_view": "authoring"},
            agent_capabilities=executable,
            global_capabilities=full_payload,
            llm_backend=None,
        )
        # The roster covers capabilities OUTSIDE the executable subset
        self.assertIn("- search_web:", menu)
        self.assertIn("- weather:", menu)

    def test_default_flag_selects_digest_over_subset(self):
        from ainara.bureau.server import build_agent_menu

        full_payload = [
            {"name": "weather", "description": "Provides weather.", "run_info": {"parameters": {}}},
            {"name": "search_web", "description": "Searches the web.", "run_info": {"parameters": {}}},
        ]
        executable = [full_payload[0]]
        menu = build_agent_menu(
            blueprint={},
            agent_capabilities=executable,
            global_capabilities=full_payload,
            llm_backend=None,
        )
        # The digest is subset-scoped and ID-free
        self.assertNotIn("- search_web:", menu)
        self.assertNotIn("search_web", menu)
        self.assertIn("weather", menu)


class TestVerbatimPipeline(unittest.TestCase):
    """verbatim flag → advertisement → mechanical extraction."""

    def test_payload_flag_on_yaml_text(self):
        details = _plans_payload()
        self.assertTrue(details["parameters"]["yaml_text"].get("verbatim"))
        self.assertFalse(details["parameters"]["name"].get("verbatim"))

    def test_skill_block_advertises_verbatim(self):
        from ainara.framework.orakle_middleware import format_skill_block

        details = _plans_payload()
        info = {
            "name": "agent_plans",
            "description": "x",
            "run_info": {"parameters": details["parameters"]},
        }
        block = format_skill_block(info)
        self.assertIn("VERBATIM", block)
        self.assertIn("fenced", block)

    def _middleware(self):
        from ainara.framework.orakle_middleware import OrakleMiddleware

        return OrakleMiddleware.__new__(OrakleMiddleware)

    def _plans_info(self):
        details = _plans_payload()
        return {
            "name": "agent_plans",
            "description": "x",
            "run_info": {"parameters": details["parameters"]},
        }

    def test_extraction_replaces_selection_copy(self):
        om = self._middleware()
        params = {"action": "save", "yaml_text": "MANGLED-BY-SELECTION"}
        data = "save my plan\n```yaml\nsteps:\n  a:\n    type: skill\n```"
        om._apply_verbatim_params(self._plans_info(), params, data)
        self.assertTrue(params["yaml_text"].startswith("steps:"))
        self.assertNotIn("MANGLED", params["yaml_text"])
        self.assertEqual(params["action"], "save")

    def test_tagged_block_wins_over_position(self):
        om = self._middleware()
        params = {"action": "check", "yaml_text": "MANGLED"}
        data = (
            "here is a note\n```\nsome other block\n```\n"
            "```yaml_text\nsteps:\n  a:\n    type: skill\n```"
        )
        om._apply_verbatim_params(self._plans_info(), params, data)
        self.assertTrue(params["yaml_text"].startswith("steps:"))

    def test_no_block_fails_open_to_selection_value(self):
        om = self._middleware()
        params = {"action": "check", "yaml_text": "selection-copy"}
        om._apply_verbatim_params(self._plans_info(), params, "no fences")
        self.assertEqual(params["yaml_text"], "selection-copy")

    def test_no_verbatim_params_is_noop(self):
        om = self._middleware()
        info = {
            "name": "other",
            "description": "x",
            "run_info": {
                "parameters": {"text": {"type": "string", "required": True}}
            },
        }
        params = {"text": "kept"}
        om._apply_verbatim_params(info, params, "```yaml\nbody\n```")
        self.assertEqual(params["text"], "kept")

    def test_no_data_is_noop(self):
        om = self._middleware()
        params = {"action": "save", "yaml_text": "kept"}
        om._apply_verbatim_params(self._plans_info(), params, None)
        self.assertEqual(params["yaml_text"], "kept")


class TestRoutineSurface(unittest.TestCase):
    """The seed authoring routine and its runner endpoints."""

    @classmethod
    def setUpClass(cls):
        from ainara.bureau.server import app

        app.config["TESTING"] = True
        cls.client = app.test_client()

    def test_plan_authoring_is_listed(self):
        resp = self.client.get("/v1/routines")
        self.assertEqual(resp.status_code, 200)
        names = [r["name"] for r in resp.get_json()["routines"]]
        self.assertIn("plan_authoring", names)

    def test_blueprint_carries_the_authoring_contract(self):
        from ainara.bureau.routines import ROUTINES

        bp = ROUTINES["plan_authoring"]["blueprint"]
        self.assertEqual(bp["capability_view"], "authoring")
        self.assertEqual(bp["allowed_skills"], ["agent_plans"])
        # The contract teaches the process, never the format: the schema
        # endpoint stays the single format authority.
        self.assertIn("action='schema'", bp["system_message"])
        self.assertIn("NEVER save an invalid draft", bp["system_message"])
        self.assertIn("copied EXACTLY from the capability roster", bp["system_message"])

    def test_run_unknown_routine_is_404(self):
        resp = self.client.post(
            "/v1/routines/no_such_routine/run", json={"goal": "x"}
        )
        self.assertEqual(resp.status_code, 404)
        self.assertIn("no_such_routine", resp.get_json()["error"])

    def test_run_requires_goal(self):
        resp = self.client.post(
            "/v1/routines/plan_authoring/run", json={}
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("goal", resp.get_json()["error"])


class TestConductorReportSurface(unittest.TestCase):
    """The forensic report is a first-class artifact: the receipt facts
    name it, and the conversation tier must have a verb to consume it."""

    def test_event_facts_carry_run_id_and_report_path(self):
        from ainara.orakle.skills.assistant.plan_conductor import (
            AssistantPlanConductor,
        )

        facts = AssistantPlanConductor._event_facts({
            "last_run_id": "088bf652",
            "last_steps_ok": 4,
            "last_steps_total": 4,
            "last_duration_seconds": 32.1,
            "last_report_path": "/r/reports/plan_morning_briefing.md",
        })
        # The run id makes 'read the report of run X' precisely addressable.
        self.assertEqual(facts[0], "run 088bf652: 4/4 steps, 32.1s")
        self.assertEqual(
            facts[1], "report: /r/reports/plan_morning_briefing.md"
        )

    def test_action_annotation_advertises_report_with_contrast(self):
        import inspect
        import typing
        from ainara.orakle.skills.assistant.plan_conductor import (
            AssistantPlanConductor,
        )

        hints = typing.get_type_hints(
            AssistantPlanConductor.run, include_extras=True
        )
        action = hints["action"]
        values = typing.get_args(action.__origin__)
        self.assertIn("report", values)
        desc = action.__metadata__[0]
        # The contrast line is what steered the selection model wrong
        # before: 'report' = what a run PRODUCED, 'read' = the DEFINITION.
        self.assertIn("forensic report", desc)
        self.assertIn("DEFINITION", desc)
        self.assertIn("run_id", inspect.getsource(
            AssistantPlanConductor.run
        ))


if __name__ == "__main__":
    unittest.main(verbosity=2)
