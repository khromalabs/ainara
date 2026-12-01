#!/usr/bin/env python3
# Ainara AI Companion Framework Project
# Copyright (C) 2025 Rubén Gómez - khromalabs.org
#
# This file is dual-licensed under:
# 1. GNU Lesser General Public License v3.0 (LGPL-3.0)
#    (See the included LICENSE_LGPL3.txt file or look into
#    <https://www.gnu.org/licenses/lgpl-3.0.html for details)
# 2. Commercial license
#    (Contact: rgomez@khromalabs.org for licensing options)
#
# LIVE diagnostic for the Deep Recall loop against a real provider.
# Reproduces the 2026-11-30 production incident: a single-provider
# memory chain investigating a one-day period (~52 log messages, thin
# memory coverage) kept rejecting digests for fabricated citation
# handles, and with llm.memories_processors empty there was no second
# provider to fail over to (fail to silence -> user got nothing).
#
# Unlike production logging (responses clipped to 200 chars), this
# script prints EVERY full LLM response and audits the citations in
# each <final> against the handles the tools actually registered.
#
# Run: python scripts/test_deep_recall_live.py [--provider gemini/gemini-3.8-flash]

import argparse
import logging
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ainara.framework.config import config  # noqa: E402
from ainara.framework.deep_recall import (  # noqa: E402
    DeepRecallEngine, _CITATION_RE, _iter_citation_handles,
)
from ainara.framework.llm import create_llm_backend  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)

DAY = datetime(2026, 9, 17)
ACTIVITY_SCRIPT = [
    ("user", "Ainara, I want to record a tutorial about the new filter editor."),
    ("assistant", "Sure. OBS is ready; the last recording profile is still the "
     "1080p one you used for the KQL lesson."),
    ("user", "Start the recording."),
    ("assistant", "Recording started."),
    ("user", "Stop it, I forgot to close the notifications panel."),
    ("assistant", "Recording stopped and saved."),
    ("user", "Cut the silence out and open it in Kdenlive."),
    ("assistant", "Cut from 5.2 min down to 4.1 min (1.1 min removed); the "
     "project is open in Kdenlive."),
    ("user", "What was the syntax for excluding closed events again?"),
    ("assistant", "In an event filter you exclude with severity NOT IN (5) or "
     "with the closed flag; want the exact KQL?"),
    ("user", "yes please"),
    ("assistant", "severity >= 1 AND closed == false AND displayName !contains "
     "'Heartbeat'"),
    ("user", "Search the web for event analytics best practices."),
    ("assistant", "Top result recommends deduplication rules before severity "
     "tuning; saving the link to your reading list."),
    ("user", "Add a reminder to review the dedup rules tomorrow."),
    ("assistant", "Reminder set for tomorrow at 09:00."),
    ("user", "How much free space is left on the NAS?"),
    ("assistant", "The NAS share has 1.8 TB free of 4 TB."),
    ("user", "Render the tutorial video when the edit is done."),
    ("assistant", "Render queued; it took about 1m 40s last time."),
    ("user", "Also export the filter cheat-sheet as a report."),
    ("assistant", "Report generated at Documents/cheatsheet.pdf."),
    ("user", "What is my GPU doing right now?"),
    ("assistant", "The GPU is idle; the render is CPU-bound."),
    ("user", "Open the alarm classroom, I want the event analytics lesson."),
    ("assistant", "The Assure classroom is open on the event analytics course."),
    ("user", "Show me the sandbox alarms for severity equals 5."),
    ("assistant", "The simulator lists 12 alarms for that query."),
    ("user", "Great, close the classroom."),
    ("assistant", "Classroom closed."),
    ("user", "Remind me to check the referee stats before tonight's match."),
    ("assistant", "Reminder saved for 18:30."),
]


def build_log_entries():
    entries = []
    base = DAY.replace(hour=9, minute=15)
    t = base
    for i, (role, content) in enumerate(ACTIVITY_SCRIPT):
        entries.append({
            "id": f"log-{1000 + i}",
            "context_id": "general",
            "timestamp": t.isoformat(),
            "role": role,
            "content": content,
        })
        t += timedelta(minutes=7)
    # Pad the day to ~52 messages like the incident (repeats of the
    # session in the evening).
    t = DAY.replace(hour=19, minute=5)
    for i in range(len(ACTIVITY_SCRIPT), 52):
        role, content = ACTIVITY_SCRIPT[i % len(ACTIVITY_SCRIPT)]
        entries.append({
            "id": f"log-{1000 + i}",
            "context_id": "general",
            "timestamp": t.isoformat(),
            "role": role,
            "content": content,
        })
        t += timedelta(minutes=6)
    entries.sort(key=lambda e: e["timestamp"])
    return entries


MEMORIES = [
    {"id": "mem-201", "topic": "Video workflow", "memory":
     "User records tutorials with OBS, cuts silence with auto-editor and "
     "finishes in Kdenlive.", "relevance": 0.8, "status": "current",
     "created_at": "2026-09-18T10:00:00", "last_updated": "2026-09-18"},
    {"id": "mem-202", "topic": "Assure1 learning", "memory":
     "User is learning Assure1 alarm administration: filters, displays, "
     "event analytics.", "relevance": 0.7, "status": "current",
     "created_at": "2026-09-19T09:00:00", "last_updated": "2026-09-19"},
    {"id": "mem-203", "topic": "Weekend shifts Sep 26-27", "memory":
     "User works the weekend of Sep 26-27, 2026.", "relevance": 0.6,
     "status": "current",
     "created_at": "2026-09-20T08:00:00", "last_updated": "2026-09-20"},
]


class MockGreen:
    def get_memory_llm_chain(self):
        return [(LLM, REASONING_EFFORT)]

    def get_all_topics(self, start_date=None, end_date=None):
        return [m["topic"] for m in MEMORIES]

    def count_memories_in_window(self, start_date=None, end_date=None):
        lo = start_date or "0000-01-01"
        hi = end_date or "9999-12-31"
        return sum(
            1 for m in MEMORIES
            if (m.get("last_updated") or "")[:10] >= lo
            and (m.get("last_updated") or "")[:10] <= hi
        )

    def get_relevant_memories(self, query, top_k=None, start_date=None,
                              end_date=None):
        lo = start_date or "0000-01-01"
        hi = end_date or "9999-12-31"
        hits = [
            m for m in MEMORIES
            if (m.get("last_updated") or "")[:10] >= lo
            and (m.get("last_updated") or "")[:10] <= hi
        ]
        if not hits:
            hits = MEMORIES  # semantic search falls back to related topics
        return hits[: top_k or len(hits)]


class MockChatMemory:
    def __init__(self, entries):
        self.entries = entries

    def window_overview(self, start_date, end_date, all_contexts=False):
        lo, hi = f"{start_date}T00:00:00", f"{end_date}T23:59:59"
        window = [e for e in self.entries
                  if lo <= e["timestamp"] <= hi]
        return {"count": len(window),
                "first": window[0]["timestamp"] if window else None,
                "last": window[-1]["timestamp"] if window else None,
                "weekly": []}

    def browse_window(self, start_date, end_date, offset=0, limit=25,
                      all_contexts=False):
        lo, hi = f"{start_date}T00:00:00", f"{end_date}T23:59:59"
        window = [e for e in self.entries
                  if lo <= e["timestamp"] <= hi]
        return window[offset:offset + limit]

    def search_entries(self, query, limit=10, start_date=None, end_date=None,
                       all_contexts=False):
        terms = query.lstrip("~").lower().split()
        scored = []
        for e in self.entries:
            text = e["content"].lower()
            score = sum(1 for t in terms if t in text)
            if score:
                scored.append((score, e))
        scored.sort(key=lambda se: -se[0])
        return [e for _, e in scored[:limit]]


def audit_citations(final_text, registered):
    """Return (found, fabricated) citation handles for a digest."""
    found = [
        f"{kind}:{handle}"
        for kind, content in _CITATION_RE.findall(final_text)
        for handle in _iter_citation_handles(content)
    ]
    fabricated = [c for c in found if c not in registered]
    return found, fabricated


def main():
    global LLM, REASONING_EFFORT
    parser = argparse.ArgumentParser(
        description="Live Deep Recall loop diagnostic against a real provider")
    parser.add_argument(
        "--provider", default="gemini/gemini-3.8-flash",
        help="llm.providers identifier to investigate with")
    parser.add_argument(
        "--query", default="conversation records and memories")
    parser.add_argument("--timeframe", default="September 17 2026")
    parser.add_argument("--max-turns", type=int, default=8)
    parser.add_argument("--run", type=int, default=1,
                        help="how many independent investigations to run")
    args = parser.parse_args()

    llm_config = config.get("llm", {})
    llm = create_llm_backend(llm_config, selected_provider=args.provider)
    # Mirror production: the effort the memory tier prescribes (the
    # incident log shows reasoning_effort=low).
    REASONING_EFFORT = "low"
    LLM = llm

    provider_name = args.provider
    get_ctx = getattr(llm, "get_context_window", None)
    ctx = get_ctx() if callable(get_ctx) else None
    print(f"=== provider={provider_name} context_window={ctx} ===")

    entries = build_log_entries()
    engine = DeepRecallEngine(MockGreen(), MockChatMemory(entries))
    original_execute = engine._execute_tool
    real_chat = llm.chat

    for run_no in range(1, args.run + 1):
        print(f"\n########## RUN {run_no} ##########")
        registered = set()
        responses = []

        def spy_execute(name, tool_args, tool_calls, attempt, **kw):
            obs = original_execute(name, tool_args, tool_calls, attempt, **kw)
            for kind, handle in re.findall(r"\[([ML]):(\d+)\]", obs):
                registered.add(f"{kind}:{handle}")
            return obs

        engine._execute_tool = spy_execute

        def spy_chat(chat_history=None, stream=False, **kw):
            resp = real_chat(chat_history=chat_history, stream=stream, **kw)
            responses.append(resp or "")
            return resp

        llm.chat = spy_chat

        result = engine.run(
            query=args.query,
            timeframe=args.timeframe,
        )
        llm.chat = real_chat

        # Full-transcript audit (production clips these at 200 chars).
        for i, text in enumerate(responses, 1):
            print(f"\n--- full turn {i} response ---")
            print(text)
            for fm in re.finditer(r"<final>(.*?)</final>", text, re.DOTALL):
                found, fabricated = audit_citations(fm.group(1), registered)
                print(f"    [audit] cited={found} fabricated={fabricated}")

        print(f"\n[audit] handles registered by tools: {sorted(registered)}")
        if result and result.get("success"):
            print(f"[audit] SUCCESS in {result.get('turns')} turns")
            print(result["digest"])
        else:
            print("[audit] FAILURE: no digest (fail to silence)")


if __name__ == "__main__":
    main()
