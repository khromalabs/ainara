#!/usr/bin/env python3
"""Mechanical message-artifacts records (reserved 'artifacts' field).

Chain under test:
- OrakleMiddleware._extract_message_artifacts: envelope unwrap, field
  extraction (with legacy 'links' fallback), entry normalization
  ({target, kind, label}), stripping, bounds.
- framework.utils.strip_command_trace_records: the whole mechanical
  record family (trace + artifacts + legacy links) leaves model-visible
  prompts, so the marker stays a non-imitable token.
- Emitters: plan_conductor 'report' and search web both declare the
  field at the skill return's top level (the same seat as _surface).

Offline — no servers, no LLM.
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class TestMessageArtifacts(unittest.TestCase):
    """The artifacts channel: skills declare artifacts, the framework
    owns the rendered section (same split as the notification facts
    footer).
    """

    def test_extract_from_envelope(self):
        from ainara.framework.orakle_middleware import OrakleMiddleware

        skill_return = {
            "success": True,
            "artifacts": ["/r/reports/plan_x-001.md"],
            "result": {"report": "body"},
        }
        raw = json.dumps({"result": skill_return})
        artifacts, cleaned = OrakleMiddleware._extract_message_artifacts(raw)
        self.assertEqual(
            artifacts,
            [{"target": "/r/reports/plan_x-001.md", "kind": "file",
              "label": None}],
        )
        payload = json.loads(cleaned)
        self.assertNotIn("artifacts", json.dumps(payload))
        self.assertEqual(payload["result"]["result"]["report"], "body")

    def test_object_entries_normalize(self):
        from ainara.framework.orakle_middleware import OrakleMiddleware

        raw = json.dumps({"result": {
            "status": "success",
            "artifacts": [
                {"url": "https://a.example/x", "label": "Article A"},
                {"path": "/r/x.md", "label": "  Report X  "},
                {"url": "   "},               # empty target dropped
                {"label": "no target"},        # no url/path dropped
                "https://plain.example/y",     # string entry, no label
                42,                            # junk dropped
            ],
        }})
        artifacts, cleaned = OrakleMiddleware._extract_message_artifacts(raw)
        self.assertEqual(artifacts, [
            {"target": "https://a.example/x", "kind": "url",
             "label": "Article A"},
            {"target": "/r/x.md", "kind": "file", "label": "Report X"},
            {"target": "https://plain.example/y", "kind": "url",
             "label": None},
        ])
        self.assertNotIn("artifacts", json.loads(cleaned)["result"])

    def test_legacy_links_field_fallback(self):
        from ainara.framework.orakle_middleware import OrakleMiddleware

        raw = json.dumps({"result": {
            "success": True,
            "links": ["/r/reports/old.md"],
        }})
        artifacts, cleaned = OrakleMiddleware._extract_message_artifacts(raw)
        self.assertEqual(
            artifacts,
            [{"target": "/r/reports/old.md", "kind": "file",
              "label": None}],
        )
        self.assertNotIn("links", json.loads(cleaned)["result"])

        # artifacts wins when both fields are present; both are stripped.
        raw = json.dumps({"result": {
            "artifacts": ["https://new.example/a"],
            "links": ["https://old.example/b"],
        }})
        artifacts, cleaned = OrakleMiddleware._extract_message_artifacts(raw)
        self.assertEqual(len(artifacts), 1)
        self.assertEqual(artifacts[0]["target"], "https://new.example/a")
        payload = json.loads(cleaned)["result"]
        self.assertNotIn("artifacts", payload)
        self.assertNotIn("links", payload)

    def test_search_shape_with_title_labels(self):
        from ainara.framework.orakle_middleware import OrakleMiddleware

        raw = json.dumps({"result": {
            "status": "success",
            "results": [{"url": "https://a.example/x", "title": "A"}],
            "artifacts": [{"url": "https://a.example/x", "label": "A"}],
        }})
        artifacts, cleaned = OrakleMiddleware._extract_message_artifacts(raw)
        self.assertEqual(artifacts[0]["label"], "A")
        self.assertNotIn("artifacts", json.loads(cleaned)["result"])

    def test_no_artifacts_or_non_json(self):
        from ainara.framework.orakle_middleware import OrakleMiddleware

        out = OrakleMiddleware._extract_message_artifacts("plain text result")
        self.assertIsNone(out)
        raw = json.dumps({"result": {"success": True, "answer": 4}})
        artifacts, cleaned = OrakleMiddleware._extract_message_artifacts(raw)
        self.assertEqual(artifacts, [])
        self.assertEqual(
            json.loads(cleaned), {"result": {"success": True, "answer": 4}}
        )

    def test_field_validation_and_cap(self):
        from ainara.framework.orakle_middleware import OrakleMiddleware

        raw = json.dumps({"result": {
            "artifacts": ["ok", "", None, 42, "  spaced  "],
        }})
        artifacts, _ = OrakleMiddleware._extract_message_artifacts(raw)
        self.assertEqual(
            [a["target"] for a in artifacts], ["ok", "spaced"]
        )

        raw = json.dumps({"result": {"artifacts": [
            f"https://x.example/{i}" for i in range(30)
        ]}})
        artifacts, _ = OrakleMiddleware._extract_message_artifacts(raw)
        self.assertEqual(len(artifacts), 20)

    def test_strip_removes_record_families(self):
        from ainara.framework.utils import strip_command_trace_records

        text = (
            "The report is ready.\n"
            "_orakle_message_artifacts_|[{\"target\": \"/r/x.md\","
            " \"kind\": \"file\", \"label\": null}]\n"
            "_orakle_message_links_|/r/x.md|https://a.example\n"
            "_orakle_command_trace_|search_web|weather\n"
            "Anything else?"
        )
        stripped = strip_command_trace_records(text)
        self.assertNotIn("_orakle_message_artifacts_", stripped)
        self.assertNotIn("_orakle_message_links_", stripped)
        self.assertNotIn("_orakle_command_trace_", stripped)
        self.assertEqual(
            stripped.strip().splitlines(),
            ["The report is ready.", "Anything else?"],
        )

    def test_emitters_declare_artifacts_top_level(self):
        # plan_conductor 'report' puts artifacts next to success (the
        # same seat as _surface); search web puts them next to status.
        import inspect

        from ainara.orakle.skills.assistant.plan_conductor import (
            AssistantPlanConductor,
        )
        src = inspect.getsource(AssistantPlanConductor.run)
        self.assertIn('"artifacts": [rep.get("path")]', src)

        from ainara.orakle.skills.search import web as search_web
        self.assertIn('"artifacts": [', inspect.getsource(search_web))


def main():
    unittest.main(verbosity=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
