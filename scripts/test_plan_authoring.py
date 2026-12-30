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
    """The real system_plans parameter payload, via the production
    inspector (the same path Orakle's /capabilities endpoint uses)."""
    from ainara.framework.capabilities.skills import _get_method_details
    from ainara.orakle.skills.system.plans import SystemPlans

    return _get_method_details(SystemPlans, "run", "system_plans")


class TestCapabilityRoster(unittest.TestCase):
    """The ID-full projection: artifact vocabulary, payload-derived."""

    def _caps(self):
        return [
            {
                "name": "system_plans",
                "description": (
                    "Relays the plan artifact surface to Bureau. Second"
                    " sentence must not survive the gloss cap when it"
                    " pushes past the bound."
                ),
                "run_info": {
                    "parameters": {
                        "action": {
                            "type": "one of: 'schema', 'check', 'save',"
                            " 'list', 'read'",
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
        self.assertIn("- system_plans:", roster)
        self.assertIn("- weather:", roster)
        self.assertLess(roster.index("- system_plans"), roster.index("- weather"))

    def test_required_params_and_closed_enums(self):
        roster = build_capability_roster(self._caps())
        self.assertIn("requires: action", roster)
        # Fixed enumeration COMPLETE and closed: every value, no ellipsis.
        self.assertIn("schema|check|save|list|read", roster)
        self.assertNotIn("etc.", roster)

    def test_hidden_params_excluded(self):
        roster = build_capability_roster(self._caps())
        self.assertNotIn("_chat_history", roster)
        self.assertIn("optional: yaml_text", roster)

    def test_gloss_is_first_sentence_bounded(self):
        roster = build_capability_roster(self._caps())
        line = next(
            ln for ln in roster.splitlines() if ln.startswith("- system_plans")
        )
        # First sentence only, trailing period stripped
        self.assertIn("Relays the plan artifact surface to Bureau", line)
        self.assertNotIn("Second sentence", line)

    def test_empty_payload(self):
        self.assertEqual(build_capability_roster([]), "")

    def test_real_system_plans_payload(self):
        """The roster over the REAL system_plans payload names the skill
        with its real action enumeration — the vocabulary the authoring
        agent will actually see."""
        details = _plans_payload()
        caps = [
            {
                "name": "system_plans",
                "description": "Relays the plan artifact surface.",
                "run_info": {"parameters": details["parameters"]},
            }
        ]
        roster = build_capability_roster(caps)
        self.assertIn("- system_plans:", roster)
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
            "name": "system_plans",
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
            "name": "system_plans",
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
        self.assertEqual(bp["allowed_skills"], ["system_plans"])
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

    def test_card_claims_authoring_unconditionally(self):
        """Routing regression (production 2026-12-30): 'create a routine'
        had no card to match (the old disabled-state rewrite dropped the
        authoring claims) and the selection layer fell back to the
        skillbuilder antipattern. The card claims authoring ALWAYS —
        there is no disabled state anymore: authoring is open by
        default, so the card can never mute its own intent."""
        from ainara.orakle.skills.system.routines import SystemRoutines

        card = SystemRoutines().matcher_info
        for needle in (
            "author", "create a plan", "create a routine",
            "plan_authoring", "NEVER route", "skill builders",
        ):
            self.assertIn(needle, card)

    def test_authoring_is_triggerable_without_any_config(self):
        """The dynamic-authoring contract: plan_authoring is open by
        default in the CODE registry — no config edit may stand between
        the user and creating a routine. The registry flag is the
        reviewable decision (code review adds the entry); the config
        allowlist only ungates routines that declared themselves gated."""
        from ainara.bureau.routines import ROUTINES
        from ainara.orakle.skills.system.routines import SystemRoutines

        self.assertTrue(
            ROUTINES["plan_authoring"].get("triggerable_by_default")
        )
        # Policy is registry metadata, not blueprint content.
        self.assertNotIn("triggerable_by_default", ROUTINES["plan_authoring"]["blueprint"])
        resolve = SystemRoutines._resolve_triggerable

        entries = [
            {"name": "plan_authoring", "triggerable_by_default": True},
            {"name": "future_powerful_thing"},  # no flag -> gated
        ]
        resolve(entries, [])  # empty allowlist, no config at all
        self.assertTrue(entries[0]["triggerable"])
        self.assertFalse(entries[1]["triggerable"])

        # Explicit opt-in ungates a gated routine...
        resolve([entries[1]], ["future_powerful_thing"])
        self.assertTrue(entries[1]["triggerable"])
        # ...but the config can never GATE an open routine.
        resolve([dict(entries[0])], [])
        still_open = [dict(entries[0])]
        resolve(still_open, [])
        self.assertTrue(still_open[0]["triggerable"])

    def test_skill_run_awaits_resolve(self):
        """Regression (production 2026-12-30): the skill's run() awaited
        its plain-sync helpers ('object dict can't be used in await'),
        crashing AFTER Bureau had answered 200. Every await in run()
        must actually resolve — exercised here against the real skill
        pointed at an unreachable port (hermetic: a live-Bureau run of
        this test actually SPAWNED a real agent, 2026-12-30 18:14).
        Connection-refused still proves each await resolves to a dict."""
        import asyncio
        from ainara.orakle.skills.system.routines import SystemRoutines

        skill = SystemRoutines()
        skill.base_url = "http://127.0.0.1:1"  # unreachable, fails fast

        async def _invoke(action, **kwargs):
            return await skill.run(action=action, **kwargs)

        # 'list' exercises the HTTP path end to end (unreachable ->
        # structured error receipt; the await must not raise).
        result = asyncio.run(_invoke("list"))
        self.assertIsInstance(result, dict)

        # 'run' resolves the registry gate via the same unreachable GET.
        result = asyncio.run(
            _invoke("run", routine_name="plan_authoring", goal="x")
        )
        self.assertIsInstance(result, dict)
        self.assertFalse(result.get("success", True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
