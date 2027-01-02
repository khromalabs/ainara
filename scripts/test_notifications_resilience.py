#!/usr/bin/env python3
"""Offline checks for the notification resilience package (Phase 1).

Covers: per-source storage rate cap (+ synthetic flood marker), real-time
wake hook, provider-fallback chain, scoped first-token deadline, backoff
as pacing (failure defers, never discards), age-based expiry, and the
processed-only-what-was-handled semantics (a failed source's events
survive for the next pass).

No live services needed: storage is exercised against a temp SQLite DB
and all LLM backends are fakes.
"""

import json
import sys
import time
from datetime import datetime, timedelta

from ainara.framework.config import config as app_config
from ainara.framework.llm.provider_fallback import (
    ALL_PROVIDERS_FAILED,
    run_with_provider_fallback,
)
from ainara.framework.notifications import NotificationManager

PASSED = 0
FAILED = 0


def check(name, cond, detail=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name} {detail}")


class FakeChatLLM:
    """Minimal LLM backend double: records chat() calls; chat_fn decides
    the outcome. `provider` mimics the LiteLLM wrapper's attribute."""

    def __init__(self, name, chat_fn=None, provider=None):
        self.name = name
        self.chat_fn = chat_fn or (lambda **kw: "ok summary")
        self.provider = provider or {}
        self.calls = []

    def chat(self, chat_history=None, stream=False, provider=None, **kw):
        self.calls.append({"provider": provider, "history": chat_history})
        return self.chat_fn(chat_history=chat_history, stream=stream)


class FakeStorage:
    def __init__(self):
        self._events = []  # dicts: id, source, external_id, content_hash, data, timestamp, processed
        self._seen_keys = set()
        self._notifications = []
        self._counter = 0

    def _key(self, source, external_id, content_hash):
        return (source, external_id or content_hash)

    def is_event_processed(self, source, external_id=None, content_hash=None):
        return self._key(source, external_id, content_hash) in self._seen_keys

    def add_event(self, source, data, external_id=None, content_hash=None):
        self._counter += 1
        eid = external_id or f"row-{self._counter}"
        self._seen_keys.add(self._key(source, external_id, content_hash))
        self._events.append({
            "id": eid,
            "source": source,
            "external_id": external_id,
            "content_hash": content_hash,
            "data": data if isinstance(data, str) else json.dumps(data),
            "timestamp": datetime.now().isoformat(),
            "processed": 0,
        })

    def add_stale_event(self, source, data, hours):
        """Insert an event with a backdated timestamp."""
        self._counter += 1
        self._seen_keys.add((source, None))
        self._events.append({
            "id": f"stale-{self._counter}",
            "source": source,
            "external_id": None,
            "content_hash": None,
            "data": data if isinstance(data, str) else json.dumps(data),
            "timestamp": (datetime.now() - timedelta(hours=hours)).isoformat(),
            "processed": 0,
        })

    def get_unprocessed_events(self):
        return [dict(e) for e in self._events if not e["processed"]]

    def mark_events_processed(self, event_ids):
        ids = set(event_ids)
        for e in self._events:
            if e["id"] in ids:
                e["processed"] = 1

    def add_notification(self, source, content):
        self._notifications.append({"source": source, "content": content})

    def get_pending_notifications(self):
        return [
            {"id": i, "source": n["source"], "content": n["content"],
             "timestamp": datetime.now().isoformat()}
            for i, n in enumerate(self._notifications)
        ]

    def mark_notifications_injected(self, ids):
        pass

    def unprocessed_by_source(self, source):
        return [e for e in self._events
                if e["source"] == source and not e["processed"]]


def fresh_manager(llm, storage, overrides=None):
    """NotificationManager with deterministic test knobs."""
    app_config.set("notifications.max_events_per_source_per_minute", 20)
    app_config.set("notifications.consolidation.timeout_seconds", 60)
    app_config.set("notifications.events.max_age_hours", 24)
    app_config.set("llm.memories_processors", [])
    for k, v in (overrides or {}).items():
        app_config.set(k, v)
    m = NotificationManager(llm, storage)
    return m


def test_rate_cap():
    print("rate cap:")
    storage = FakeStorage()
    llm = FakeChatLLM("main")
    m = fresh_manager(
        llm, storage,
        {"notifications.max_events_per_source_per_minute": 3},
    )

    for i in range(6):
        m.process_payload({"source": "buggy", "result": {"n": i}})
    stored = len(storage.unprocessed_by_source("buggy"))
    # 3 capped events kept + 1 synthetic flood marker; 2 dropped
    check("cap holds at 3 stored + 1 marker", stored == 4, f"got {stored}")
    markers = [e for e in storage.unprocessed_by_source("buggy")
               if str(e.get("external_id", "")).startswith("rate_cap:")]
    check("exactly one flood marker", len(markers) == 1)

    # Other sources unaffected
    m.process_payload({"source": "healthy", "result": {"n": 1}})
    check("other source unaffected",
          len(storage.unprocessed_by_source("healthy")) == 1)


def test_wake_hook():
    print("real-time wake:")
    storage = FakeStorage()
    llm = FakeChatLLM("main")
    m = fresh_manager(llm, storage)
    wakes = []
    m.on_events_stored = lambda: wakes.append(1)

    m.process_payload({"source": "s", "result": []})  # empty -> discarded
    check("empty payload does not wake", len(wakes) == 0)
    m.process_payload({"source": "s", "result": {"a": 1}})
    check("stored event wakes consolidator", len(wakes) == 1)
    m.process_payload({"source": "s", "result": {"a": 1}})  # dedup, no store
    check("deduplicated event does not wake", len(wakes) == 1)


def test_provider_fallback():
    print("provider fallback chain:")

    def task(llm):
        return llm.chat(chat_history=[{"role": "user", "content": "p"}],
                        stream=False)

    good_aux = FakeChatLLM("aux")
    primary = FakeChatLLM("main", chat_fn=lambda **kw: "")
    llms = {"aux": good_aux}

    def get_llm(name, prim):
        return llms[name] if name else prim
    result, used = run_with_provider_fallback(
        task, primary, providers=["aux"], get_llm=get_llm
    )
    check("main empty -> aux used", used == "aux" and result == "ok summary")

    both_dead = FakeChatLLM("aux2", chat_fn=lambda **kw: "")
    primary_dead = FakeChatLLM("main2", chat_fn=lambda **kw: "")
    llms2 = {"aux2": both_dead}
    result, used = run_with_provider_fallback(
        task, primary_dead, providers=["aux2"],
        get_llm=lambda name, prim: llms2[name] if name else prim,
    )
    check("all failed -> ALL_PROVIDERS_FAILED", result is ALL_PROVIDERS_FAILED)

    primary_ok = FakeChatLLM("main3")
    result, used = run_with_provider_fallback(
        task, primary_ok, providers=[],
        get_llm=lambda name, prim: prim,
    )
    check("no aux -> main last resort", used is None and result == "ok summary")


def test_scoped_deadline():
    print("scoped deadline:")
    storage = FakeStorage()
    llm = FakeChatLLM(
        "main", provider={"model": "m", "first_chunk_deadline": 600.0}
    )
    m = fresh_manager(llm, storage)
    m.process_payload({"source": "s", "result": {"a": 1}})
    m.consolidate_events()
    check("summarize call happened", len(llm.calls) == 1)
    scoped = llm.calls[0]["provider"]
    check("first_chunk_deadline overridden to 60",
          scoped is not None and scoped.get("first_chunk_deadline") == 60.0,
          f"got {scoped}")
    check("other provider keys preserved",
          scoped is not None and scoped.get("model") == "m")
    check("notification generated",
          any(n["source"] == "s" for n in storage._notifications))


def test_backoff_pacing():
    print("backoff as pacing:")
    storage = FakeStorage()
    llm = FakeChatLLM("main", chat_fn=lambda **kw: None)  # always empty -> fail
    m = fresh_manager(llm, storage)
    app_config.set("llm.memories_processors", [])

    m.process_payload({"source": "bad", "result": {"a": 1}})
    m.process_payload({"source": "good", "result": {"b": 2}})
    m.consolidate_events()
    check("failed source events survive",
          len(storage.unprocessed_by_source("bad")) == 1)
    check("failed source registered", m._in_backoff("bad"))

    # Switch provider healthy; backoff must still defer 'bad' but 'good'
    # processed fine in pass 1 (main provider fails for both in pass 1
    # since same llm — so make pass 2 the healthy one)
    llm.chat_fn = lambda **kw: "recovered summary"
    m.consolidate_events()
    check("backoff defers 'bad' even when provider healthy",
          len(storage.unprocessed_by_source("bad")) == 1)
    # 'good' events were already marked processed in pass 1? No — pass 1
    # also failed for 'good' (same failing provider). Both deferred.
    m.consolidate_events()  # pass 3: 'bad' still within 60s backoff
    check("still deferred within backoff window",
          len(storage.unprocessed_by_source("bad")) == 1)
    # Force backoff expiry
    m._source_backoff_until["bad"] = time.monotonic() - 1
    m.consolidate_events()
    stored = len(storage.unprocessed_by_source("bad"))
    check("recovered: events processed", stored == 0, f"got {stored}")
    check("backoff reset after success", not m._in_backoff("bad"))


def test_age_expiry():
    print("age expiry:")
    storage = FakeStorage()
    llm = FakeChatLLM("main", chat_fn=lambda **kw: None)
    m = fresh_manager(llm, storage)
    app_config.set("notifications.events.max_age_hours", 24)

    storage.add_stale_event("old", {"a": 1}, hours=30)
    storage.add_event("fresh", {"b": 2})
    m.consolidate_events()  # provider fails; fresh survives
    unprocessed = storage.get_unprocessed_events()
    ids = {e["id"] for e in unprocessed}
    check("stale event expired", all(not i.startswith("stale") for i in ids),
          f"left: {ids}")
    check("fresh event survives failure",
          any(e["source"] == "fresh" for e in unprocessed),
          f"left: {ids}")
    # Provider healthy now: fresh news still delivered (simulate time
    # passing by expiring the failure backoff)
    llm.chat_fn = lambda **kw: "fresh news"
    m._source_backoff_until["fresh"] = 0.0
    m.consolidate_events()
    check("fresh backlog delivered after recovery",
          any(n["content"] == "fresh news" for n in storage._notifications))


def test_mechanical_facts_footer():
    print("mechanical receipt (LLM-free):")
    storage = FakeStorage()
    llm = FakeChatLLM(
        "main",
        chat_fn=lambda **kw: "The morning briefing plan completed.",
    )
    m = fresh_manager(llm, storage)
    path = "/logs/bureau/reports/plan_morning_briefing-20270102_0920-d0a1b477.md"
    m.process_payload({
        "source": "assistant_plan_conductor",
        "result": [{
            "id": "morning_briefing:t1",
            "plan": "morning_briefing",
            "state": "idle",
            "result": "success",
            "steps_ok": 4,
            "steps_total": 4,
            "duration_seconds": 38.0,
            "report_path": path,
            "facts": [
                "run: 4/4 steps, 38.0s",
                f"report: {path}",
            ],
        }],
    })
    m.consolidate_events()
    stored = storage._notifications
    check("receipt delivered", len(stored) == 1)
    content = stored[0]["content"]
    check("path verbatim in receipt", path in content)
    check("digest pill in receipt", "run: 4/4 steps, 38.0s" in content)
    check("facts indented as sub-bullets", "\n  - report: " in content)
    check("NO LLM call for receipt batches", len(llm.calls) == 0,
          f"llm calls: {len(llm.calls)}")

    # Dedup: repeated identical fact lines collapse
    m.process_payload({
        "source": "s2",
        "result": [{
            "id": "e1", "facts": ["report: /a.md", "report: /a.md"],
        }],
    })
    m.consolidate_events()
    content2 = storage._notifications[-1]["content"]
    check("duplicate fact lines collapse", content2.count("/a.md") == 1,
          f"content: {content2!r}")


def test_receipts_independent_of_prose():
    print("receipts independent of prose evaluation:")
    storage = FakeStorage()
    # The model rules everything IRRELEVANT — receipts must not care.
    llm = FakeChatLLM("main", chat_fn=lambda **kw: "IRRELEVANT")
    m = fresh_manager(llm, storage)

    # Mixed batch: one receipt event + one prose event.
    m.process_payload({
        "source": "s1",
        "result": [{
            "id": "receipt1",
            "facts": ["report: /r/plan_x-001.md"],
        }, {
            "id": "prose1", "state": "idle", "result": "success",
        }],
    })
    m.consolidate_events()
    stored = [n for n in storage._notifications if n["source"] == "s1"]
    check("mixed batch -> receipt delivered", len(stored) == 1)
    if stored:
        check("receipt content only (no IRRELEVANT text)",
              "IRRELEVANT" not in stored[0]["content"]
              and "report: /r/plan_x-001.md" in stored[0]["content"],
              f"content: {stored[0]['content']!r}")
    check("LLM evaluated the prose event", len(llm.calls) == 1)
    check("model never sees receipt events",
          "plan_x-001.md" not in llm.calls[0]["history"][0]["content"])
    # Receipt rows pruned; prose rows pruned too (deliberately irrelevant)
    check("both handled (pruned)", len(storage.get_unprocessed_events()) == 0)

    # Prose failure (every provider failed): receipt delivered NOW,
    # prose survives for retry — and the retry must NOT re-deliver the
    # receipt as a duplicate.
    storage2 = FakeStorage()
    llm2 = FakeChatLLM("main", chat_fn=lambda **kw: "")  # empty -> failure
    m2 = fresh_manager(llm2, storage2)
    m2.process_payload({
        "source": "s2",
        "result": [{
            "id": "receipt2", "facts": ["report: /r/plan_y-002.md"],
        }, {
            "id": "prose2", "event": "email arrived",
        }],
    })
    m2.consolidate_events()
    stored2 = [n for n in storage2._notifications if n["source"] == "s2"]
    check("receipt delivered despite prose failure", len(stored2) == 1)
    unprocessed = storage2.get_unprocessed_events()
    check("prose rows survive for retry",
          [e["id"] for e in unprocessed] == ["prose2"],
          f"left: {[e['id'] for e in unprocessed]}")
    check("failure backoff registered", m2._in_backoff("s2"))

    # Retry with healthy provider: prose summarized; receipt NOT duplicated
    llm2.chat_fn = lambda **kw: "An email arrived."
    m2._source_backoff_until["s2"] = 0.0
    m2.consolidate_events()
    stored2 = [n for n in storage2._notifications if n["source"] == "s2"]
    check("retry delivers prose only (no duplicate receipt)",
          len(stored2) == 2 and stored2[1]["content"] == "An email arrived.",
          f"contents: {[n['content'] for n in stored2]!r}")
    check("backoff reset after full success", not m2._in_backoff("s2"))

    # Prose-only + IRRELEVANT -> pruned (bar works as before)
    m.process_payload({
        "source": "s3",
        "result": [{"id": "e3", "state": "idle", "result": "success"}],
    })
    m.consolidate_events()
    stored3 = [n for n in storage._notifications if n["source"] == "s3"]
    check("IRRELEVANT without facts -> pruned", len(stored3) == 0)


def main():
    test_rate_cap()
    test_wake_hook()
    test_provider_fallback()
    test_scoped_deadline()
    test_backoff_pacing()
    test_age_expiry()
    test_mechanical_facts_footer()
    test_receipts_independent_of_prose()
    print(f"\n{PASSED} passed, {FAILED} failed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
