#!/usr/bin/env python3
"""Mechanical message-links records (reserved 'links' skill result field).

Chain under test:
- OrakleMiddleware._extract_message_links: envelope unwrap, field
  extraction, stripping, bounds.
- framework.utils.strip_command_trace_records: the whole mechanical
  record family (trace + links) leaves model-visible prompts, so the
  marker stays a non-imitable token.
- Emitters: plan_conductor 'report' and search web both declare the
  field at the skill return's top level (the same seat as _surface).

Offline — no servers, no LLM.
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class TestMessageLinks(unittest.TestCase):
    """The links channel: skills declare artifacts, the framework owns
    the rendered section (same split as the notification facts footer).
    """

    def test_extract_from_envelope(self):
        from ainara.framework.orakle_middleware import OrakleMiddleware

        skill_return = {
            "success": True,
            "links": ["/r/reports/plan_x-001.md"],
            "result": {"report": "body"},
        }
        raw = json.dumps({"result": skill_return})
        links, cleaned = OrakleMiddleware._extract_message_links(raw)
        self.assertEqual(links, ["/r/reports/plan_x-001.md"])
        payload = json.loads(cleaned)
        self.assertNotIn("links", json.dumps(payload))
        self.assertEqual(payload["result"]["result"]["report"], "body")

    def test_extract_from_search_shape(self):
        from ainara.framework.orakle_middleware import OrakleMiddleware

        raw = json.dumps({"result": {
            "status": "success",
            "results": [{"url": "https://a.example/x", "title": "A"}],
            "links": ["https://a.example/x"],
        }})
        links, cleaned = OrakleMiddleware._extract_message_links(raw)
        self.assertEqual(links, ["https://a.example/x"])
        self.assertNotIn("links", json.loads(cleaned)["result"])

    def test_no_links_or_non_json(self):
        from ainara.framework.orakle_middleware import OrakleMiddleware

        out = OrakleMiddleware._extract_message_links("plain text result")
        self.assertIsNone(out)
        raw = json.dumps({"result": {"success": True, "answer": 4}})
        links, cleaned = OrakleMiddleware._extract_message_links(raw)
        self.assertEqual(links, [])
        self.assertEqual(
            json.loads(cleaned), {"result": {"success": True, "answer": 4}}
        )

    def test_field_validation_and_cap(self):
        from ainara.framework.orakle_middleware import OrakleMiddleware

        raw = json.dumps({"result": {
            "links": ["ok", "", None, 42, "  spaced  "],
        }})
        links, _ = OrakleMiddleware._extract_message_links(raw)
        self.assertEqual(links, ["ok", "spaced"])

        raw = json.dumps({"result": {"links": [
            f"https://x.example/{i}" for i in range(30)
        ]}})
        links, _ = OrakleMiddleware._extract_message_links(raw)
        self.assertEqual(len(links), 20)

    def test_strip_removes_both_record_families(self):
        from ainara.framework.utils import strip_command_trace_records

        text = (
            "The report is ready.\n"
            "_orakle_message_links_|/r/x.md|https://a.example\n"
            "_orakle_command_trace_|search_web|weather\n"
            "Anything else?"
        )
        stripped = strip_command_trace_records(text)
        self.assertNotIn("_orakle_message_links_", stripped)
        self.assertNotIn("_orakle_command_trace_", stripped)
        self.assertEqual(
            stripped.strip().splitlines(),
            ["The report is ready.", "Anything else?"],
        )

    def test_emitters_declare_links_top_level(self):
        # plan_conductor 'report' puts links next to success (the same
        # seat as _surface); search web puts them next to status.
        import inspect

        from ainara.orakle.skills.assistant.plan_conductor import (
            AssistantPlanConductor,
        )
        src = inspect.getsource(AssistantPlanConductor.run)
        self.assertIn('"links": [rep.get("path")]', src)

        from ainara.orakle.skills.search import web as search_web
        self.assertIn('"links": [', inspect.getsource(search_web))


def main():
    unittest.main(verbosity=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
