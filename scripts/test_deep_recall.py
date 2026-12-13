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
# Offline harness for the Deep Recall engine + core skill adapter
# (no services required): fakes for the LLM, GREEN memories,
# ChatMemory and the PyBridge HTTP surface drive deterministic
# scenarios covering the loop mechanics, protocol recovery, fail-closed
# behavior, the REST-contract adapter and the trail/persistence
# helpers. Run: python scripts/test_deep_recall.py

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ainara.framework.deep_recall import DeepRecallEngine  # noqa: E402
from ainara.framework.orakle_middleware import OrakleMiddleware  # noqa: E402
from ainara.orakle.skills.memory import deep_recall as dr_skill  # noqa: E402
from ainara.orakle.skills.memory.deep_recall import (  # noqa: E402
    MemoryDeepRecall as DeepRecallSkill,
)

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


class FakeLLM:
    """Scripted responder: pops one response per chat() call. The last
    script entry repeats if the script runs dry."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def chat(self, chat_history=None, stream=False, **kwargs):
        self.calls.append([dict(m) for m in (chat_history or [])])
        if len(self.script) > 1:
            return self.script.pop(0)
        return self.script[0]


class FakeGreen:
    def __init__(self, llm, topics=None, memories=None):
        self.llm = llm
        self.topics = topics or []
        self.memories = memories or []

    def get_memory_llm_chain(self):
        return [(self.llm, None)]

    def get_all_topics(self):
        return self.topics

    def get_relevant_memories(self, query, top_k=None, **kwargs):
        return self.memories[: top_k or len(self.memories)]


class FakeChatMemory:
    def __init__(self, entries=None):
        self.entries = entries or []
        self.queries = []

    def search_entries(self, query, limit=10, **kwargs):
        self.queries.append(query)
        return self.entries[:limit]


MEM1 = {
    "id": "mem-001", "topic": "solar panels", "memory":
    "User installed 6 solar panels in March 2024.",
    "relevance": 0.9, "status": "current",
    "created_at": "2024-03-10",
    "last_updated": "2024-03-10",
}
LOG1 = {
    "id": "log-77", "context_id": "general",
    "timestamp": "2024-03-12T10:00:00", "role": "user",
    "content": "The electrician said the roof needs reinforcement"
    " before mounting the panels.",
}

FINAL = (
    "# Digest: solar panel installation\n"
    "User installed 6 solar panels in March 2024 [M:1]."
    " The roof needed reinforcement first [L:2].\n\n"
    "Known gaps: no later maintenance records found."
)

TOOL_TOPICS = '<tool>{"name": "list_topics", "args": {}}</tool>'
TOOL_MEMS = (
    '<tool>{"name": "search_memories",'
    ' "args": {"query": "solar panels"}}</tool>'
)
TOOL_LOGS = '<tool>{"name": "search_logs", "args": {"query": "solar"}}</tool>'
TOOL_LOGS_EXACT = (
    '<tool>{"name": "search_logs",'
    ' "args": {"query": "Panels-R-Us", "exact": true}}</tool>'
)
BAD_JSON = '<tool>{"name": "search_memories" NOPE}</tool>'


def build_engine(script, topics=None, memories=None, entries=None):
    llm = FakeLLM(script)
    green = FakeGreen(llm, topics=topics, memories=memories)
    chat_mem = FakeChatMemory(entries=entries)
    engine = DeepRecallEngine(green, chat_mem)
    return engine, llm, chat_mem


class FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = str(self._payload)

    def json(self):
        return self._payload


class FakeRequests:
    """Stands in for the requests module inside the core skill: records
    the calls and returns a scripted response. Raises the scripted
    exception (if any) instead of returning."""

    class RequestException(Exception):
        pass

    def __init__(self, response=None, exc=None):
        self.response = response
        self.exc = exc
        self.calls = []

    def post(self, url, json=None, timeout=None):
        self.calls.append(
            {"url": url, "payload": json, "timeout": timeout}
        )
        if self.exc is not None:
            raise self.exc
        return self.response


def run_skill(skill, query, timeframe=None):
    import asyncio
    kwargs = {"query": query}
    if timeframe is not None:
        kwargs["timeframe"] = timeframe
    return asyncio.run(skill.run(**kwargs))


def test_core_skill_adapter():
    print("[core skill adapter over the PyBridge REST surface]")
    engine, _, _ = build_engine(
        [TOOL_MEMS, TOOL_LOGS, f"<final>{FINAL}</final>"],
        memories=[MEM1], entries=[LOG1],
    )
    skill = DeepRecallSkill()

    fake = FakeRequests(
        FakeResponse(200, {"success": True, "digest": FINAL, "turns": 4})
    )
    original_requests = dr_skill.requests
    dr_skill.requests = fake
    try:
        result = run_skill(skill, "solar panel installation")
        check("class name matches namespace derivation",
              skill.__class__.__name__ == "MemoryDeepRecall")
        check("declares compound scope", skill.compound_scope is True)
        check("declares interpretation contract",
              skill.interpretation_template
              == "framework.deep_recall.interpretation")
        check("matcher_info covers recall intent",
              "remember" in skill.matcher_info.lower())
        check("posts to PyBridge deep_recall endpoint",
              fake.calls[0]["url"].endswith("/framework/deep_recall"))
        check("payload carries the query",
              fake.calls[0]["payload"]["query"] == "solar panel installation")
        check("blocking call carries a generous timeout",
              fake.calls[0]["timeout"] and fake.calls[0]["timeout"] >= 60)
        check("delegates to engine digest",
              result.get("success") is True
              and result.get("analysis") == FINAL)
        check("turns forwarded", result.get("turns") == 4)
        check("digest never in a 'result' field",
              "digest" not in result)

        # timeframe reaches the endpoint payload mechanically.
        result = run_skill(skill, "solar", timeframe="last week")
        check("timeframe forwarded",
              fake.calls[-1]["payload"]["timeframe"] == "last week")

        # Engine-side failure (fail to silence): structured error.
        fake.response = FakeResponse(
            200, {"success": False,
                  "result": "investigation could not complete"}
        )
        result = run_skill(skill, "solar")
        check("engine failure -> structured failure",
              result.get("success") is False
              and "result" in result)

        # Bad request.
        fake.response = FakeResponse(
            400, {"success": False, "result": "A recall query is required."}
        )
        result = run_skill(skill, "")
        check("400 -> structured failure with detail",
              result.get("success") is False
              and "query" in result["result"])

        # Server error.
        fake.response = FakeResponse(503, {"success": False})
        result = run_skill(skill, "solar")
        check("503 -> structured failure",
              result.get("success") is False)

        # Transport failure: PyBridge unreachable.
        fake.response = None
        fake.exc = FakeRequests.RequestException("connection refused")
        result = run_skill(skill, "solar")
        check("transport failure -> structured failure",
              result.get("success") is False and "unreachable"
              in result["result"])
    finally:
        dr_skill.requests = original_requests

    # The Orakle-side contract derived from the annotations: the
    # capability id, the compound claim and the advertised parameters.
    from ainara.framework.capabilities.skills import (
        camel_to_snake, introspect_run,
    )
    details = introspect_run(DeepRecallSkill, "memory_deep_recall")
    params = details.get("parameters", {})
    check("capability id derived from namespace path",
          camel_to_snake("MemoryDeepRecall") == "memory_deep_recall")
    check("query parameter advertised",
          "query" in params and params["query"].get("required") is True)
    check("timeframe parameter advertised",
          "timeframe" in params
          and params["timeframe"].get("required") is False)


def test_happy_path():
    print("[run: happy path]")
    script = [
        TOOL_TOPICS,
        TOOL_MEMS,
        TOOL_LOGS,
        f"<final>{FINAL}</final>",
    ]
    engine, llm, chat_mem = build_engine(
        script,
        topics=["solar panels", "home renovation"],
        memories=[MEM1], entries=[LOG1],
    )
    result = engine.run("solar panel installation",
                        history_tail=[{"role": "user",
                                       "content": "solar?"}])
    check("success", bool(result) and result["success"] is True)
    check("digest text", result and result["digest"].startswith(
        "# Digest: solar panel installation"))
    check("turns", result and result["turns"] == 4)
    check("system prompt rendered from template", any(
        "Deep Recall investigator" in m["content"]
        for m in llm.calls[0]))
    check("digest budget injected from template", any(
        "8000" in m["content"] for m in llm.calls[0]))
    check("mem citation in prompt", any(
        "[M:1]" in m["content"] for c in llm.calls for m in c))
    check("log citation in prompt", any(
        "[L:2]" in m["content"] for c in llm.calls for m in c))
    check("handles expanded to real ids in digest",
          "[M:mem-001 @ 2024-03-10]" in result["digest"]
          and "[L:log-77 @ 2024-03-12T10:00:00]" in result["digest"])
    check("semantic is the default log route", "~solar"
          in chat_mem.queries)
    check("suggested log window injected in observation", any(
        "Suggested log window" in m["content"]
        for c in llm.calls for m in c))


BATCHED_CALLS = TOOL_LOGS + TOOL_MEMS
# Handles are one sequential registry counter in execution order: the
# batched log hit registers first (L:1), the memory hit second (M:2).
# Under the old keep-only-the-last behavior the log call never
# executed, [L:1] was never registered and this digest was rejected
# as fabricated — the test pins the faithful-execution fix.
FINAL_BATCHED = (
    "# Digest: solar panel installation\n"
    "The roof needed reinforcement first [L:1]."
    " User installed 6 solar panels in March 2024 [M:2].\n\n"
    "Known gaps: no later maintenance records found."
)


def test_batched_tool_calls():
    print("[run: batched tool calls all execute]")
    script = [BATCHED_CALLS, f"<final>{FINAL_BATCHED}</final>"]
    engine, llm, chat_mem = build_engine(
        script, memories=[MEM1], entries=[LOG1],
    )
    result = engine.run("solar panel installation")
    check("success in 2 turns",
          bool(result) and result["success"] is True
          and result["turns"] == 2)
    check("first batched call executed (log search ran)",
          "~solar" in chat_mem.queries)
    check("second batched call executed (memory evidence returned)",
          any("[M:2]" in m["content"] for m in llm.calls[1]))
    check("one TOOL RESULT message per batched call",
          sum(1 for m in llm.calls[1]
              if m["content"].startswith("TOOL RESULT:")) == 2)
    check("handles from both corpora accepted and expanded",
          "[L:log-77 @ 2024-03-12T10:00:00]" in result["digest"]
          and "[M:mem-001 @ 2024-03-10]" in result["digest"])


def test_exact_mode_and_window_bounds():
    print("[run: exact mode + window bounds]")
    engine, llm, chat_mem = build_engine(
        [TOOL_LOGS_EXACT, TOOL_MEMS, f"<final>{FINAL}</final>"],
        memories=[MEM1], entries=[LOG1],
    )
    engine.run("solar")
    check("exact mode skips semantic prefix",
          "Panels-R-Us" in chat_mem.queries)
    from ainara.framework.deep_recall import _suggested_log_window
    window = _suggested_log_window([MEM1])
    # MEM1.last_updated = 2024-03-10; +- 90 days.
    check("window lower bound", "2023-12-11" in (window or ""))
    check("window upper bound", "2024-06-08" in (window or ""))
    check("no usable dates -> no window", _suggested_log_window(
        [{"id": "m", "last_updated": "not-a-date"}]) is None)


def test_protocol_recovery_and_failures():
    print("[run: recovery + fail-closed]")
    # Malformed first response -> nudge -> recovers.
    engine, _, _ = build_engine(
        [BAD_JSON, TOOL_MEMS, TOOL_LOGS, f"<final>{FINAL}</final>"],
        memories=[MEM1], entries=[LOG1],
    )
    result = engine.run("solar")
    check("recovers after nudge", bool(result) and result["success"])

    # Unknown tool name -> error observation -> recovers.
    engine, _, _ = build_engine(
        ['<tool>{"name": "web_search", "args": {}}</tool>',
         TOOL_MEMS, TOOL_LOGS, f"<final>{FINAL}</final>"],
        memories=[MEM1], entries=[LOG1],
    )
    result = engine.run("solar")
    check("unknown tool surfaces error observation",
          bool(result) and result["success"])

    # Ungrounded digest (no tool calls) -> rejected with investigate
    # nudge -> recovers once evidence exists.
    engine, llm, _ = build_engine(
        [f"<final>{FINAL}</final>", TOOL_MEMS, TOOL_LOGS,
         f"<final>{FINAL}</final>"],
        memories=[MEM1], entries=[LOG1],
    )
    result = engine.run("solar")
    check("ungrounded digest rejected then recovers",
          bool(result) and result["success"])
    check("investigate nudge sent", any(
        "without investigation" in m["content"]
        for c in llm.calls for m in c))

    # Fabricated citation (handle never registered) -> rejected;
    # the nudge carries the valid handles mechanically.
    fabricated = FINAL.replace("[L:2]", "[L:9]")
    engine, llm, _ = build_engine(
        [TOOL_MEMS, f"<final>{fabricated}</final>", TOOL_LOGS,
         f"<final>{FINAL}</final>"],
        memories=[MEM1], entries=[LOG1],
    )
    result = engine.run("solar")
    check("fabricated citation rejected then recovers",
          bool(result) and result["success"])
    check("citation nudge sent", any(
        "never returned by any" in m["content"]
        for c in llm.calls for m in c))
    check("citation nudge lists valid handles", any(
        # At rejection time only search_memories had run: M:1.
        "Valid citation handles: M:1" in m["content"]
        for c in llm.calls for m in c))

    # Comma-separated citation lists (gemini-3.8-flash's native shape,
    # production incident 2026-11-30) validate and expand per item.
    log2 = dict(LOG1, id="log-78", timestamp="2024-03-12T11:00:00",
                content="Mounting happened the same afternoon.")
    listed = FINAL.replace(
        "[L:2]",
        "[L:2 @ 2024-03-12T10:00:00, L:3]",
    )
    engine, llm, _ = build_engine(
        [TOOL_MEMS, TOOL_LOGS, f"<final>{listed}</final>"],
        memories=[MEM1], entries=[LOG1, log2],
    )
    result = engine.run("solar")
    check("comma-separated citation list accepted",
          bool(result) and result["success"])
    check("list expanded to one full citation per item",
          result and "[L:log-78 @ 2024-03-12T11:00:00]" in result["digest"])

    # A list with one fabricated handle still fails closed.
    mixed_bad = FINAL.replace("[L:2]", "[L:2, L:99]")
    engine, _, _ = build_engine(
        [TOOL_MEMS, TOOL_LOGS, f"<final>{mixed_bad}</final>"],
        memories=[MEM1], entries=[LOG1, log2],
    )
    check("mixed list with fabricated handle rejected",
          engine.run("solar") is None)

    # Persistent ungrounded finals -> provider exhausted -> None.
    engine, _, _ = build_engine([f"<final>{FINAL}</final>"])
    check("persistent ungrounded -> None", engine.run("solar") is None)

    # Gaps-only digest after real (empty) investigation is legitimate.
    gaps_only = (
        "# Digest: solar panel installation\n"
        "No records found about solar panels.\n\n"
        "Known gaps: no memories or log entries matched."
    )
    engine, _, _ = build_engine(
        [TOOL_MEMS, TOOL_LOGS, f"<final>{gaps_only}</final>"]
    )
    result = engine.run("solar")
    check("gaps-only digest accepted after investigation",
          bool(result) and result["success"])

    # Turn budget exhausted.
    engine, _, _ = build_engine([TOOL_MEMS] * 1, memories=[MEM1])
    check("budget exhausted -> None", engine.run("solar") is None)

    # Empty response.
    engine, _, _ = build_engine([""])
    check("empty response -> None", engine.run("solar") is None)

    # Empty responses recover after a nudge (single-provider chain:
    # an instant abort would kill the whole recall).
    engine, _, _ = build_engine(
        ["", TOOL_MEMS, TOOL_LOGS, f"<final>{FINAL}</final>"], memories=[MEM1],
        entries=[LOG1],
    )
    result = engine.run("solar")
    check(
        "empty response recovers after nudge",
        bool(result) and result["success"] is True,
    )

    # Marker-less digest (gpt-oss drops the <final> wrapper): salvage.
    engine, _, _ = build_engine(
        [TOOL_MEMS, TOOL_LOGS, FINAL], memories=[MEM1], entries=[LOG1]
    )
    result = engine.run("solar")
    check(
        "marker-less digest salvaged",
        bool(result) and result["success"] is True
        and result["digest"].startswith("# Digest: solar"),
    )

    # Bare JSON tool call without <tool> markers: salvage.
    engine, _, _ = build_engine(
        [
            '{\n  "name": "search_memories",\n  "args":'
            ' {"query": "solar panels"}}\n',
            TOOL_LOGS,
            f"<final>{FINAL}</final>",
        ],
        memories=[MEM1], entries=[LOG1],
    )
    result = engine.run("solar")
    check(
        "bare JSON tool call salvaged",
        bool(result) and result["success"] is True,
    )

    # Non-JSON prose without any protocol shape still nudges and fails.
    engine, _, _ = build_engine(
        ["I will look into the solar panels for you now."]
    )
    check("prose without shape -> None", engine.run("solar") is None)

    # Digest over the output bound -> fail closed.
    oversized = f"<final>{'x' * 9000}</final>"
    engine, _, _ = build_engine(
        [TOOL_MEMS, oversized], memories=[MEM1]
    )
    check("oversized digest -> None", engine.run("solar") is None)

    # Missing final tag forever -> None (budget loop).
    engine, _, _ = build_engine(["thinking out loud without markers"])
    check("no markers -> None", engine.run("solar") is None)


def test_disabled():
    print("[disabled via max_turns=0]")
    from ainara.framework import deep_recall as dr
    _patch_config_isolation(dr)
    original = dr.config.get("deep_recall.max_turns", None)
    try:
        dr.config.set("deep_recall.max_turns", 0)
        engine, llm, _ = build_engine([f"<final>{FINAL}</final>"])
        check("run disabled -> None", engine.run("solar") is None)
        check("no LLM spent when disabled", len(llm.calls) == 0)
    finally:
        _restore_config_isolation(dr, original)


def _patch_config_isolation(dr):
    """Tests mutate deep_recall.max_turns; config.set persists to the
    live user config via save(). Suppress disk writes for the test's
    lifetime so only the in-memory dict changes."""
    dr.config._original_save = dr.config.save
    dr.config.save = lambda *a, **k: None


def _restore_config_isolation(dr, original):
    if original is None:
        dr.config.config.pop("deep_recall", None)
    else:
        dr.config.set("deep_recall.max_turns", original)
    dr.config.save = dr.config._original_save
    del dr.config._original_save


def test_trail_and_persistence_helpers():
    print("[trail chunk + persistence strip]")
    chunk = OrakleMiddleware._analysis_trail_chunk(FINAL)
    check("unified marker line present",
          "_orakle_offload_digest_|" in chunk)
    check("title hoisted",
          "solar panel installation" in chunk.split("\n")[1])
    check("body fenced", "\n```\n" in chunk)
    check("original heading stripped from body",
          "# Digest:" not in chunk)

    # A digest carrying its own fenced block must not break the outer
    # trail fence: internal fences are neutralized.
    fenced_digest = (
        "# Digest: project notes\n"
        "Summary below:\n```markdown\n# Notes\n```\n"
        "Known gaps: none."
    )
    fenced_chunk = OrakleMiddleware._analysis_trail_chunk(
        fenced_digest
    )
    check("internal fence neutralized",
          "```markdown" not in fenced_chunk
          and "'''markdown" in fenced_chunk)

    # Interpretation template renders for both digest and no-digest.
    from ainara.framework.template_manager import TemplateManager
    tm = TemplateManager()
    rendered = tm.render(
        "framework.deep_recall.interpretation",
        {"analysis": FINAL, "query": "solar",
         "chat_context": {}, "language": "English",
         "formatted_results": ""},
    )
    check("interpretation renders digest",
          "Known gaps" in rendered and "[M:1]" in rendered)
    rendered_fail = tm.render(
        "framework.deep_recall.interpretation",
        {"analysis": None, "query": "solar",
         "chat_context": {}, "language": "English",
         "formatted_results": ""},
    )
    check("interpretation renders honest-failure branch",
          "could not consult the records" in rendered_fail)
    # Investigator template renders.
    rendered_sys = tm.render(
        "framework.deep_recall.investigator_system",
        {"digest_max_chars": 8000},
    )
    check("investigator template renders",
          "Deep Recall investigator" in rendered_sys
          and "8000" in rendered_sys)


def test_green_digest_turn_exclusion():
    print("[GREEN: digest turns never re-assimilated]")
    from ainara.framework.green_memories import group_extraction_turns
    messages = [
        {"role": "user", "content": "what did we do about the roof?",
         "timestamp": "2024-03-12T10:00:00"},
        {"role": "assistant",
         "content": "\n_orakle_offload_digest_|abc|roof\n```\ndigest body\n```\n\n"
         "We reinforced the roof first.",
         "timestamp": "2024-03-12T10:01:00"},
        {"role": "user", "content": "I painted it blue yesterday",
         "timestamp": "2024-03-12T10:02:00"},
        {"role": "assistant", "content": "Nice choice!",
         "timestamp": "2024-03-12T10:03:00"},
    ]
    turns, skipped = group_extraction_turns(messages)
    check("digest turn skipped", skipped == 1)
    check("healthy turns kept", len(turns) == 1)
    check("kept turn is the paint one",
          turns[0][0]["content"] == "I painted it blue yesterday")
    check("pairing integrity after skip",
          turns[0][1]["content"] == "Nice choice!")


def test_timeframe_passthrough():
    print("[timeframe parameter passthrough]")
    # Engine: timeframe reaches the goal as a mechanical line.
    engine, llm, _ = build_engine(
        [TOOL_MEMS, TOOL_LOGS, f"<final>{FINAL}</final>"],
        memories=[MEM1], entries=[LOG1],
    )
    engine.run("solar", timeframe="a few days ago")
    check("engine goal carries TIMEFRAME(S)", any(
        "TIMEFRAME(S): the events are expected around: a few days ago"
        in m["content"] for c in llm.calls for m in c))

    engine_nb, llm_nb, _ = build_engine(
        [TOOL_MEMS, TOOL_LOGS, f"<final>{FINAL}</final>"],
        memories=[MEM1], entries=[LOG1],
    )
    engine_nb.run("solar")
    check("no timeframe -> no TIMEFRAME goal line", not any(
        "TIMEFRAME(S): the events are expected" in m["content"]
        for c in llm_nb.calls for m in c))

    # Compound scope: several stated periods reach the goal as one
    # mechanical line.
    engine_c, llm_c, _ = build_engine(
        [TOOL_MEMS, TOOL_LOGS, f"<final>{FINAL}</final>"],
        memories=[MEM1], entries=[LOG1],
    )
    engine_c.run("solar and the trip", timeframe=["last week", "in March"])
    check("compound timeframes join one line", any(
        "TIMEFRAME(S): the events are expected around: last week; in"
        " March." in m["content"] for c in llm_c.calls for m in c))

    # Selection-side: the introspected contract advertises timeframe
    # (see test_core_skill_adapter); the engine's timeframe mechanics
    # are already covered above.


def test_evidence_budget_and_grace():
    print("[evidence budget, handles, ledger trim, grace repair]")
    from ainara.framework import deep_recall as dr
    from ainara.framework.deep_recall import (
        MAX_EVIDENCE_CHARS, MAX_OBS_CHARS,
    )
    _patch_config_isolation(dr)
    original = dr.config.get("deep_recall.max_turns", None)
    try:
        # Unclosed <final> marker: salvage the digest mechanically.
        engine, _, _ = build_engine(
            [TOOL_MEMS, TOOL_LOGS, "<final>" + FINAL],
            memories=[MEM1], entries=[LOG1],
        )
        result = engine.run("solar")
        check("unclosed final marker salvaged",
              bool(result) and result["success"])

        # Boundary-rejected digest gets ONE grace repair turn: the
        # production incident lost seven providers exactly here.
        dr.config.set("deep_recall.max_turns", 3)
        fabricated = FINAL.replace("[L:2]", "[L:9]")
        engine, llm, _ = build_engine(
            [TOOL_MEMS, TOOL_LOGS, f"<final>{fabricated}</final>",
             f"<final>{FINAL}</final>"],
            memories=[MEM1], entries=[LOG1],
        )
        result = engine.run("solar")
        check("boundary-rejected digest recovered on grace turn",
              bool(result) and result["success"])
        check("grace turn counted", result and result["turns"] == 4)
        check("repair note carries valid handles", any(
            "Valid citation handles: L:2, M:1" in m["content"]
            for c in llm.calls for m in c))

        # Evidence budget: refusal observation surfaces and the digest
        # still lands; the budget bounds the attempt by construction.
        dr.config.set("deep_recall.max_turns", 12)
        long_entries = [
            {"id": f"log-{i}", "context_id": "general",
             "timestamp": f"2024-03-12T10:0{i}:00", "role": "user",
             "content": "evidence " * 100}
            for i in range(8)
        ]
        final_logs = (
            "# Digest: solar panel installation\n"
            "The electrician flagged the roof [L:2].\n\n"
            "Known gaps: no memory records matched."
        )
        engine, llm, _ = build_engine(
            [TOOL_LOGS] * 7 + [TOOL_LOGS, f"<final>{final_logs}</final>"],
            memories=[MEM1], entries=long_entries,
        )
        result = engine.run("solar")
        refusals = [
            m for c in llm.calls for m in c
            if m["role"] == "user"
            and "EVIDENCE BUDGET EXHAUSTED" in m["content"]
        ]
        check("evidence budget refusal surfaced", len(refusals) >= 1)
        check("digest delivered under budget pressure",
              bool(result) and result["success"])
        # The resent transcript's live evidence stays within budget +
        # one observation slack (older results are collapsed; the sum
        # over all call contexts would double-count the resends).
        live_evidence = sum(
            len(m["content"]) - len("TOOL RESULT:\n")
            for m in llm.calls[-1]
            if m["role"] == "user"
            and m["content"].startswith("TOOL RESULT:\n")
            and "collapsed to bound context" not in m["content"]
        )
        check("live evidence bounded",
              live_evidence < MAX_EVIDENCE_CHARS + 2 * MAX_OBS_CHARS,
              f"({live_evidence})")

        # Ledger trim: only the last EVIDENCE_LEDGER_KEEP observations
        # stay full in the resent transcript.
        engine, llm, _ = build_engine(
            [TOOL_MEMS, TOOL_LOGS, TOOL_MEMS, TOOL_LOGS, TOOL_MEMS,
             f"<final>{FINAL}</final>"],
            memories=[MEM1], entries=[LOG1],
        )
        result = engine.run("solar")
        check("ledger trim keeps digest flowing",
              bool(result) and result["success"])
        tool_msgs = [
            m for m in llm.calls[-1]
            if m["role"] == "user"
            and m["content"].startswith("TOOL RESULT:")
        ]
        collapsed = sum(
            "collapsed to bound context" in m["content"]
            for m in tool_msgs
        )
        check("5 tool observations in final context", len(tool_msgs) == 5)
        check("oldest observations collapsed", collapsed == 2)
        check("recent observations stay full",
              all("collapsed" not in m["content"]
                  for m in tool_msgs[-3:]))
        check("collapsed marker lists valid handles", any(
            "remains cited and valid: L:2, M:1" in m["content"]
            for m in tool_msgs))
    finally:
        _restore_config_isolation(dr, original)


def main():
    test_core_skill_adapter()
    test_happy_path()
    test_batched_tool_calls()
    test_exact_mode_and_window_bounds()
    test_timeframe_passthrough()
    test_protocol_recovery_and_failures()
    test_evidence_budget_and_grace()
    test_disabled()
    test_trail_and_persistence_helpers()
    test_green_digest_turn_exclusion()
    print(f"\n{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
