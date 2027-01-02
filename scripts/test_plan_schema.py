#!/usr/bin/env python3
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
# Offline verification of the Conductor plan format contract:
#   1. The contract's example plan round-trips through the REAL parser.
#   2. The rendered manual cannot contradict the contract (projection check).
#   3. Contract statements match parser truth (curated spot-checks).
#   4. The served endpoint payload is the verified artifact.
#   5. A broken draft is rejected (the validator is the enforcement).

import tempfile
import unittest
from pathlib import Path

from ainara.bureau.plan import (
    Plan,
    PlanValidationError,
    parse_plan_source,
)
from ainara.bureau.plan_schema import (
    BUILTIN_STATIC_ROOTS,
    PLAN_CONTRACT,
    CONTRACT_VERSION,
    get_plan_schema,
    validate_structure,
)
from ainara.framework.template_manager import default_template_context


class TestPlanSchema(unittest.TestCase):
    def _roundtrip(self, text: str) -> Plan:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "example.yaml"
            path.write_text(text, encoding="utf-8")
            return Plan(path)

    # 1. The documented example is a real, loadable plan. -----------------
    def test_example_round_trips_through_real_parser(self):
        plan = self._roundtrip(PLAN_CONTRACT["example"])
        self.assertEqual(
            list(plan.steps),
            ["fetch_weather", "summarize", "save_briefing"],
        )
        self.assertEqual(plan.variables["city"], "Madrid")
        self.assertEqual(
            plan.config_aliases["temperature_units"],
            "skills.orakle.weather.units",
        )
        # defaults propagate into step nodes
        self.assertEqual(plan.steps["summarize"].max_turns, 8)  # override
        self.assertEqual(
            plan.steps["fetch_weather"].execution_timeout, 120
        )  # override
        # top-level scratchpad_max_chars is the value actually kept
        self.assertEqual(plan.scratchpad_max_chars, 20000)

    # 2. The manual is a projection of the contract, not a second author --
    def test_manual_covers_every_documented_field(self):
        schema = get_plan_schema()
        manual = schema["manual"]
        for section in ("top_level", "step_common"):
            for name in PLAN_CONTRACT[section]:
                self.assertIn(f"`{name}`", manual)
        for stype, spec in PLAN_CONTRACT["step_types"].items():
            self.assertIn(f"type: {stype}", manual)
            for field in spec:
                if field != "required_fields":
                    self.assertIn(f"`{field}`", manual)
        for kind, bspec in PLAN_CONTRACT["bindings"].items():
            self.assertIn(bspec["syntax"], manual)
        self.assertIn(PLAN_CONTRACT["includes"]["directive"], manual)

    def test_manual_builtin_roots_match_code(self):
        """Built-in roots are injected from code, never restated."""
        self.assertEqual(
            BUILTIN_STATIC_ROOTS, sorted(default_template_context())
        )
        manual = get_plan_schema()["manual"]
        for root in BUILTIN_STATIC_ROOTS:
            self.assertIn(f"${{{root}}}", manual)

    def test_contract_envelope_matches_filename(self):
        """Envelope owner and filename prefix are the same fact
        (docs/architecture/contracts.md): bureau.plan.yml -> bureau."""
        self.assertEqual(PLAN_CONTRACT["owner"], "bureau")

    def test_builtin_token_fully_stamped(self):
        """The loader injects code-derived facts; no raw token survives."""
        self.assertNotIn("{builtin_static_roots}", str(PLAN_CONTRACT))

    def test_manual_template_renders_without_fallback(self):
        """The manual skeleton is ainara/templates/bureau.plan.manual.mu.
        TemplateManager's error fallback must never reach the payload."""
        self.assertNotIn("[Error rendering", get_plan_schema()["manual"])

    # 3. Contract statements match parser truth (curated spot-checks). ----
    def test_defaults_contract_matches_parser(self):
        # StepNode reads plan_defaults only for these two keys.
        self.assertEqual(
            sorted(PLAN_CONTRACT["top_level"]["defaults"]["fields"]),
            ["execution_timeout", "max_turns"],
        )

    def test_scratchpad_max_chars_documented_top_level_only(self):
        desc = PLAN_CONTRACT["top_level"]["scratchpad_max_chars"]["desc"]
        self.assertIn("TOP-LEVEL ONLY", desc)
        # ...and 'defaults' does NOT claim to consume it
        self.assertNotIn(
            "scratchpad_max_chars",
            PLAN_CONTRACT["top_level"]["defaults"]["fields"],
        )

    def test_on_failure_contract_matches_parser(self):
        # Only 'notify' has behavior; anything else suppresses.
        self.assertEqual(PLAN_CONTRACT["top_level"]["on_failure"]["default"], "notify")
        self.assertIn("ANY other value", PLAN_CONTRACT["top_level"]["on_failure"]["desc"])

    # 4. The endpoint serves the verified artifact. ------------------------
    def test_endpoint_serves_round_trippable_example(self):
        from ainara.bureau.server import app

        client = app.test_client()
        resp = client.get("/v1/conductor/plans/schema")
        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        self.assertEqual(payload["contract_version"], CONTRACT_VERSION)
        # The example AS SERVED (not the constant) must load — the served
        # artifact itself is what stays honest.
        plan = self._roundtrip(payload["contract"]["example"])
        self.assertIn("summarize", plan.steps)
        self.assertTrue(payload["manual"].startswith("# Conductor plan format"))

    # 5. The validator is the enforcement. ---------------------------------
    def test_broken_draft_rejected(self):
        bad = PLAN_CONTRACT["example"].replace(
            "{{fetch_weather.response.forecast}}",
            "{{forecast.response.forecast}}",
        )
        with self.assertRaises(PlanValidationError):
            self._roundtrip(bad)

    def test_duplicate_keys_rejected(self):
        # PyYAML's default merges duplicates last-wins, silently swallowing a
        # step on a rename-to-existing-name. The shared parser refuses them.
        with self.assertRaises(PlanValidationError) as ctx:
            self._roundtrip(
                "steps:\n  a:\n    type: skill\n    skill: x\n"
                "  a:\n    type: skill\n    skill: y\n"
            )
        self.assertIn("Duplicate mapping key", str(ctx.exception))

    def test_from_yaml_text_matches_file_load(self):
        plan = Plan.from_yaml_text(PLAN_CONTRACT["example"], name="example")
        file_plan = self._roundtrip(PLAN_CONTRACT["example"])
        self.assertEqual(list(plan.steps), list(file_plan.steps))
        self.assertEqual(plan.variables, file_plan.variables)
        self.assertEqual(
            plan.config_aliases, file_plan.config_aliases
        )
        self.assertEqual(
            plan.scratchpad_max_chars, file_plan.scratchpad_max_chars
        )

    def test_from_yaml_text_relative_include_needs_base_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "vars.inc").write_text(
                "variables:\n  city: Madrid\n", encoding="utf-8"
            )
            draft = (
                "!include vars.inc\n"
                "steps:\n"
                "  fetch:\n"
                "    type: skill\n"
                "    skill: weather\n"
            )
            # without base_dir: rejected
            with self.assertRaises(PlanValidationError):
                Plan.from_yaml_text(draft, name="example")
            # with base_dir: resolves exactly as it would after save
            plan = Plan.from_yaml_text(
                draft, name="example", base_dir=base
            )
            self.assertEqual(plan.variables["city"], "Madrid")

    # Layer 1: contract-derived structural validation. ---------------------
    def test_example_is_structurally_clean(self):
        raw = parse_plan_source(PLAN_CONTRACT["example"])
        self.assertEqual(validate_structure(raw), [])

    def test_structure_rejects_defaults_misplacement(self):
        # The real bug found in the shipped sentinel template.
        raw = parse_plan_source(
            PLAN_CONTRACT["example"].replace(
                "max_turns: 15", "max_turns: 15\n  scratchpad_max_chars: 40000"
            )
        )
        errors = validate_structure(raw)
        self.assertTrue(any("under 'defaults'" in e for e in errors))

    def test_structure_rejects_unknown_and_mistyped_fields(self):
        raw = parse_plan_source(PLAN_CONTRACT["example"])
        raw["outputs"] = {}  # unknown top-level key
        raw["max_parallel"] = "3"  # wrong type
        raw["steps"]["fetch_weather"]["output"] = "x"  # dead key
        errors = validate_structure(raw)
        self.assertTrue(any("'outputs'" in e for e in errors))
        self.assertTrue(any("max_parallel" in e for e in errors))
        self.assertTrue(any("'output'" in e for e in errors))

    # Layered endpoint. -----------------------------------------------------
    def _validate_client(self):
        from ainara.bureau.server import app

        return app.test_client()

    def test_endpoint_validate_accepts_example(self):
        client = self._validate_client()
        resp = client.post(
            "/v1/conductor/plans/validate",
            json={"text": PLAN_CONTRACT["example"], "name": "example"},
        )
        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        self.assertTrue(payload["valid"], payload["errors"])
        self.assertEqual(payload["plan_name"], "example")

    def test_endpoint_validate_reports_all_layers(self):
        import ainara.bureau.server as server  # noqa: F401 — roster global

        # Fake roster WITHOUT 'weather' so layer 3 fires too.
        original = server.global_capabilities
        server.global_capabilities = [
            {"name": "system_filewrite"},
            {"name": "weather_forecast"},
        ]
        try:
            broken = PLAN_CONTRACT["example"].replace(
                "{{fetch_weather.response.forecast}}",
                "{{forecast.response.forecast}}",
            )
            resp = self._validate_client().post(
                "/v1/conductor/plans/validate",
                json={"text": broken, "name": "broken"},
            )
            payload = resp.get_json()
            self.assertFalse(payload["valid"])
            self.assertTrue(payload["roster_checked"])
            sources = {e["source"] for e in payload["errors"]}
            self.assertIn("plan", sources)  # dangling dynamic ref
            self.assertIn("roster", sources)  # unknown capability
            roster_errors = [
                e for e in payload["errors"] if e["source"] == "roster"
            ]
            self.assertIn(
                "weather_forecast", roster_errors[0]["message"]
            )  # closest-match hint
        finally:
            server.global_capabilities = original

    def test_endpoint_validate_requires_text(self):
        resp = self._validate_client().post(
            "/v1/conductor/plans/validate", json={}
        )
        self.assertEqual(resp.status_code, 400)

    # Surgical reload (Conductor.reload_plans). ----------------------------
    def _make_conductor(self, plans_dir: Path):
        from ainara.bureau.conductor import Conductor

        conductor = Conductor(
            plans_dir=plans_dir,
            llm_config={},
            orakle_servers=[],
            global_capabilities=[],
            step_registry={},
        )
        conductor.start()
        return conductor

    def test_reload_adds_updates_preserves_locks_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "alpha.yaml").write_text(
                "steps:\n"
                "  a:\n    type: skill\n    skill: weather\n",
                encoding="utf-8",
            )
            conductor = self._make_conductor(base)
            old_lock = conductor._locks["alpha"]
            old_status = conductor.plan_status["alpha"]
            old_status["last_run"] = "run-123"  # simulate history

            # update alpha on disk + add beta
            (base / "alpha.yaml").write_text(
                "steps:\n"
                "  a:\n    type: skill\n    skill: weather\n"
                "  b:\n    type: skill\n    skill: system_filewrite\n"
                "    depends_on: [a]\n",
                encoding="utf-8",
            )
            (base / "beta.yaml").write_text(
                "steps:\n  c:\n    type: skill\n    skill: weather\n",
                encoding="utf-8",
            )
            receipt = conductor.reload_plans()

            self.assertEqual(receipt["updated"], ["alpha"])
            self.assertEqual(receipt["added"], ["beta"])
            # locks and status preserved for existing plans (a fresh lock
            # would let a second run of a running plan overlap)
            self.assertIs(conductor._locks["alpha"], old_lock)
            self.assertIs(conductor.plan_status["alpha"], old_status)
            self.assertEqual(old_status["last_run"], "run-123")
            self.assertIsNotNone(conductor._locks["beta"])

    # Forensic report serving (get_plan_report + endpoint). ----------
    def _report_conductor(self, base: Path):
        from ainara.bureau.conductor import Conductor

        class _Cfg:
            def get(self, key):
                return str(base) if key == "logging.directory" else None

        conductor = Conductor(
            plans_dir=base,
            llm_config={},
            orakle_servers=[],
            global_capabilities=[],
            step_registry={},
            config_manager=_Cfg(),
        )
        conductor.start()
        return conductor

    def test_plan_report_resolution_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "alpha.yaml").write_text(
                "steps:\n  a:\n    type: skill\n    skill: weather\n",
                encoding="utf-8",
            )
            conductor = self._report_conductor(base)
            reports = base / "bureau" / "reports"
            reports.mkdir(parents=True)
            report = reports / "plan_alpha-20270102_0920-088bf652.md"
            report.write_text("# Forensic Report: Plan `alpha`\ncontent",
                              encoding="utf-8")
            conductor.plan_status["alpha"].update({
                "last_run_id": "088bf652",
                "last_report_path": str(report),
            })

            # Last-run resolution: path + content, full path included.
            r = conductor.get_plan_report("alpha")
            self.assertEqual(r["path"], str(report))
            self.assertEqual(r["run_id"], "088bf652")
            self.assertIn("Forensic Report", r["report"])

            # Explicit run_id resolves the file via the reports dir.
            r2 = conductor.get_plan_report("alpha", "088bf652")
            self.assertEqual(r2["path"], str(report))

            # Fail-closed: unknown plan, suppressed report, bad ids.
            self.assertIn("error", conductor.get_plan_report("nope"))
            conductor.plan_status["alpha"]["last_report_path"] = None
            self.assertIn("avoid_report_if",
                          conductor.get_plan_report("alpha")["error"])
            self.assertIn("error",
                          conductor.get_plan_report("alpha", "deadbeef"))
            self.assertIn("error",
                          conductor.get_plan_report("alpha", "../../etc"))
            self.assertIn("error", conductor.get_plan_report("../x"))

    def test_status_exposes_run_id_and_report_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "alpha.yaml").write_text(
                "steps:\n  a:\n    type: skill\n    skill: weather\n",
                encoding="utf-8",
            )
            conductor = self._report_conductor(base)
            conductor.plan_status["alpha"].update({
                "last_run_id": "088bf652",
                "last_report_path": "/reports/plan_alpha.md",
            })
            st = conductor.get_status()["alpha"]
            # The receipt facts and the report action resolve against
            # these — get_status must expose them (it previously did
            # not, so poll receipts never carried the report path).
            self.assertEqual(st["last_run_id"], "088bf652")
            self.assertEqual(st["last_report_path"], "/reports/plan_alpha.md")

    def test_report_endpoint(self):
        from ainara.bureau import server

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "alpha.yaml").write_text(
                "steps:\n  a:\n    type: skill\n    skill: weather\n",
                encoding="utf-8",
            )
            conductor = self._report_conductor(base)
            report = base / "bureau" / "reports" / "plan_alpha-20270102_0920-088bf652.md"
            report.parent.mkdir(parents=True)
            report.write_text("# Forensic Report\nbody", encoding="utf-8")
            conductor.plan_status["alpha"].update({
                "last_run_id": "088bf652",
                "last_report_path": str(report),
            })
            original = server.conductor
            server.conductor = conductor
            try:
                app = server.app
                app.config["TESTING"] = True
                with app.test_client() as client:
                    resp = client.get("/v1/conductor/plans/alpha/report")
                    self.assertEqual(resp.status_code, 200)
                    data = resp.get_json()
                    self.assertEqual(data["path"], str(report))
                    self.assertEqual(data["run_id"], "088bf652")
                    self.assertIn("Forensic Report", data["report"])
                    # Explicit run query param.
                    resp2 = client.get(
                        "/v1/conductor/plans/alpha/report?run=088bf652"
                    )
                    self.assertEqual(resp2.status_code, 200)
                    self.assertEqual(resp2.get_json()["path"], str(report))
                    # Fail-closed: unknown plan -> error payload (200, not
                    # fabricated content).
                    resp3 = client.get("/v1/conductor/plans/nope/report")
                    self.assertIn("error", resp3.get_json())
            finally:
                server.conductor = original

    def test_reload_keeps_broken_file_version_in_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "alpha.yaml").write_text(
                "steps:\n  a:\n    type: skill\n    skill: weather\n",
                encoding="utf-8",
            )
            conductor = self._make_conductor(base)
            # break the file on disk
            (base / "alpha.yaml").write_text(
                "steps:\n  a:\n    type: skill\n", encoding="utf-8"
            )
            receipt = conductor.reload_plans()
            self.assertIn("alpha.yaml", receipt["errors"])
            # the previously loaded (valid) version stays in service
            self.assertIn("alpha", conductor.plans)
            self.assertEqual(list(conductor.plans["alpha"].steps), ["a"])

    def test_reload_removes_idle_missing_plan_keeps_running_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for name in ("idle.yaml", "busy.yaml"):
                (base / name).write_text(
                    "steps:\n  a:\n    type: skill\n    skill: weather\n",
                    encoding="utf-8",
                )
            conductor = self._make_conductor(base)
            # simulate an in-flight run of 'busy'
            conductor.plan_status["busy"]["current_run_id"] = "run-9"
            (base / "idle.yaml").unlink()
            (base / "busy.yaml").unlink()
            receipt = conductor.reload_plans()
            self.assertEqual(receipt["removed"], ["idle"])
            self.assertEqual(receipt["kept"], ["busy"])
            self.assertIn("busy", conductor.plans)
            self.assertNotIn("idle", conductor.plans)

    def test_reload_rejects_duplicate_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "dup.yaml").write_text(
                "steps:\n  a:\n    type: skill\n    skill: x\n"
                "  a:\n    type: skill\n    skill: y\n",
                encoding="utf-8",
            )
            conductor = self._make_conductor(base)
            receipt = conductor.reload_plans()
            self.assertIn("dup.yaml", receipt["errors"])
            self.assertIn("Duplicate mapping key", receipt["errors"]["dup.yaml"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
