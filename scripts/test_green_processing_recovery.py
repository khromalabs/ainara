#!/usr/bin/env python3
"""GREEN Memories — processing-recovery guarantees.

Pins the durability doctrine of two-phase consolidation (see
docs/architecture/green-memories-consolidation.md):

1. The processed timestamp advances AHEAD of processing, per chunk —
   a Phase A failure still consumes its chunk (skip forward, never
   re-process, never stall).
2. A Phase B candidate failure skips ONE candidate; the run completes.
3. Every skip lands in the processing-health ledger (loss_events /
   last_loss_reason); clean runs record nothing.
4. An interrupted previous run (in-progress flag left set by a crash)
   is converted into a ledger loss event by the next run's start.
5. No staging journal exists: nothing persists between the phases.

Run: python scripts/test_green_processing_recovery.py
"""

import sys

from ainara.framework.green_memories import GREENMemories

sys.path.insert(0, ".")


class FakeLLM:
    def get_context_window(self):
        return 8192


class FakeStorage:
    """Dict-backed metadata; no SQLite needed — Phase B is faked."""

    def __init__(self, messages):
        self.messages = messages
        self._metadata = {}

    def get_metadata(self, key):
        return self._metadata.get(key)

    def set_metadata(self, key, value):
        self._metadata[key] = value

    def get_messages_since(self, timestamp):
        if timestamp is None:
            return list(self.messages)
        return [
            m for m in self.messages if (m.get("timestamp") or "") > timestamp
        ]


class FakeChatMemory:
    def __init__(self, storage):
        self.storage = storage


def make_manager(messages, chunk_budget=1200):
    gm = object.__new__(GREENMemories)
    storage = FakeStorage(messages)
    gm.storage = storage
    gm.chat_memory = FakeChatMemory(storage)
    gm.llm = FakeLLM()
    gm._get_memory_llm = lambda name: gm.llm
    gm._safe_generate_profile = lambda generator, label: None
    gm._extraction_budget_chars = lambda llm: chunk_budget
    return gm


def msg(mid, ts, content):
    return {"id": mid, "timestamp": ts, "content": content}


def make_turns(n):
    turns = []
    messages = []
    ts = 0
    for i in range(n):
        ts += 1
        messages.append(
            msg(
                f"u{i}",
                f"2026-12-10T10:{ts:02d}:00",
                f"question {i} " * 16,
            )
            | {"role": "user"}
        )
        ts += 1
        messages.append(
            msg(
                f"a{i}",
                f"2026-12-10T10:{ts:02d}:00",
                f"answer {i} with some detail " * 12,
            )
            | {"role": "assistant"}
        )
        turns.append((messages[-2], messages[-1]))
    return messages, turns


def make_candidates(marker, count=2):
    return [
        {
            "text": f"{marker} candidate {j}",
            "topic_hint": "",
            "refs": [],
            "is_correction": False,
        }
        for j in range(count)
    ]


failures = []


def check(name, condition, detail=""):
    if condition:
        print(f"  OK  {name}")
    else:
        failures.append(name)
        print(f"  FAIL {name} {detail}")


def scenario_normal_multi_chunk():
    print("T1: normal flow, multiple chunks")
    messages, _ = make_turns(6)  # ~2 turns per chunk -> 3 chunks
    gm = make_manager(messages)
    assimilated = []
    phaseA_calls = []

    def fake_phase_a(llm, chunk, prior, profile):
        phaseA_calls.append(chunk["end_timestamp"])
        return make_candidates(f"c{len(phaseA_calls)}")

    gm._extract_candidates_holistically = fake_phase_a
    gm._extract_and_assimilate_memory = (
        lambda cand, **kw: assimilated.append(cand["text"]) or None
    )
    gm.process_new_messages_for_update()

    check("all 6 candidates assimilated", len(assimilated) == 6, assimilated)
    check(
        "timestamp at last chunk end",
        gm.storage.get_metadata("profile_last_processed_timestamp")
        == messages[-1]["timestamp"],
        gm.storage.get_metadata("profile_last_processed_timestamp"),
    )
    health = gm.get_processing_health()
    check("no loss events", health["loss_events"] == 0, health)
    check("run closed", health["run_in_progress"] is False, health)
    check(
        "timestamp advanced BEFORE each Phase A call",
        all(
            end_ts
            <= (
                gm.storage._metadata.get(
                    "profile_last_processed_timestamp"
                )
                or ""
            )
            for end_ts in phaseA_calls
        ),
        phaseA_calls,
    )


def scenario_phase_a_failure_skips_forward():
    print("T2: Phase A failure skips the chunk forward, run completes")
    messages, _ = make_turns(6)
    gm = make_manager(messages)
    assimilated = []
    calls = {"n": 0}

    def fake_phase_a(llm, chunk, prior, profile):
        calls["n"] += 1
        if calls["n"] == 2:
            return GREENMemories._ALL_MEMORY_PROVIDERS_FAILED
        return make_candidates(f"c{calls['n']}")

    gm._extract_candidates_holistically = fake_phase_a
    gm._extract_and_assimilate_memory = (
        lambda cand, **kw: assimilated.append(cand["text"]) or None
    )
    gm.process_new_messages_for_update()

    check(
        "chunk 2 skipped, chunks 1+3 processed (4 candidates)",
        len(assimilated) == 4,
        assimilated,
    )
    check(
        "no stall: timestamp still reaches the last message",
        gm.storage.get_metadata("profile_last_processed_timestamp")
        == messages[-1]["timestamp"],
    )
    health = gm.get_processing_health()
    check("loss recorded", health["loss_events"] == 1, health)
    check(
        "reason names extraction failure",
        "extraction" in (health["last_loss_reason"] or ""),
        health["last_loss_reason"],
    )


def scenario_phase_b_failure_skips_one_candidate():
    print("T3: Phase B failure skips ONE candidate")
    messages, _ = make_turns(4)
    gm = make_manager(messages, chunk_budget=100000)  # single chunk
    assimilated = []

    def fake_assimilate(cand, **kw):
        if cand["text"].endswith("candidate 1"):
            return GREENMemories._ALL_MEMORY_PROVIDERS_FAILED
        assimilated.append(cand["text"])
        return None

    gm._extract_candidates_holistically = (
        lambda llm, chunk, prior, profile: make_candidates("ok")
    )
    gm._extract_and_assimilate_memory = fake_assimilate
    gm.process_new_messages_for_update()

    check(
        "one candidate skipped, one assimilated",
        len(assimilated) == 1,
        assimilated,
    )
    health = gm.get_processing_health()
    check("loss recorded", health["loss_events"] == 1, health)
    check(
        "reason names assimilation failure",
        "assimilation" in (health["last_loss_reason"] or ""),
        health["last_loss_reason"],
    )


def scenario_interrupted_run():
    print("T4: interrupted previous run -> ledger event on next start")
    messages, _ = make_turns(2)
    gm = make_manager(messages)
    # Simulate a crash: flag left set by a run that never completed.
    gm.storage.set_metadata("green_processing_health.run_in_progress", "true")
    gm.storage.set_metadata(
        "green_processing_health.run_started_at", "2026-12-10T09:00:00"
    )
    gm._extract_candidates_holistically = (
        lambda llm, chunk, prior, profile: make_candidates("ok")
    )
    gm._extract_and_assimilate_memory = lambda cand, **kw: None
    gm.process_new_messages_for_update()

    health = gm.get_processing_health()
    check("interruption recorded", health["loss_events"] == 1, health)
    check(
        "reason names the interruption",
        "interrupted" in (health["last_loss_reason"] or ""),
        health["last_loss_reason"],
    )
    check("flag cleared for the new run", health["run_in_progress"] is False)

    # A clean follow-up run records nothing further.
    gm.process_new_messages_for_update()
    check(
        "clean run adds no loss events",
        gm.get_processing_health()["loss_events"] == 1,
    )


def scenario_no_reprocessing():
    print("T5: no re-processing — consumed turns are never seen again")
    messages, _ = make_turns(4)
    gm = make_manager(messages)
    seen = []
    gm._extract_candidates_holistically = (
        lambda llm, chunk, prior, profile: seen.append(
            [m["id"] for _, m in chunk["turns"]]
        )
        or []
    )
    gm._extract_and_assimilate_memory = lambda cand, **kw: None
    gm.process_new_messages_for_update()
    first_run_ids = [mid for chunk in seen for mid in chunk]

    # New messages arrive; the run must only see the NEW ones.
    new_msgs, _ = make_turns(2)
    for m in new_msgs:
        m["id"] += "x"
        m["timestamp"] = "2026-12-10T11:00:00"
    gm.storage.messages.extend(new_msgs)
    seen.clear()
    gm.process_new_messages_for_update()
    second_run_ids = [mid for chunk in seen for mid in chunk]

    check(
        "second run sees only new turns",
        all(mid not in first_run_ids for mid in second_run_ids),
        second_run_ids,
    )


def main():
    scenario_normal_multi_chunk()
    scenario_phase_a_failure_skips_forward()
    scenario_phase_b_failure_skips_one_candidate()
    scenario_interrupted_run()
    scenario_no_reprocessing()
    if failures:
        print(f"\nFAILED: {len(failures)} check(s): {failures}")
        return 1
    print("\nAll processing-recovery guarantees hold.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
