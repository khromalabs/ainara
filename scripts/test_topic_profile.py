"""Component tests for Reflex Recall (framework/topic_profile.py) and
the shared citation contract (framework/citations.py).

Fully offline: the engine runs against a stub green_memories (embedding
model, retrieval, LLM chain) and stub LLM backends, so every gate,
the single-flight contract, the anti-fabrication validator, the
budget/condense path and the staleness gate are exercised without any
provider. Run:

    python scripts/test_topic_profile.py
"""

import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ainara.framework.citations import (  # noqa: E402
    CITATION_RE,
    CitationRegistry,
)
from ainara.framework.template_manager import TemplateManager  # noqa: E402
from ainara.framework.topic_profile import (  # noqa: E402
    ARTIFACT_ROLE,
    TopicProfileEngine,
)

failures = []


def check(name, condition, detail=""):
    if condition:
        print(f"  ok: {name}")
    else:
        failures.append(f"{name} {detail}")
        print(f"  FAIL: {name} {detail}")


# --- test doubles -----------------------------------------------------

class StubEmbedder:
    """Deterministic 2-D embeddings: [1,0] for 'japan', [0,1] for
    'cooking', blended vectors for drift variants."""

    VECTORS = {
        "trip to japan planning": [1.0, 0.0],
        "japan vacation prep": [0.95, 0.31],  # cosine ~0.95 vs japan
        "cooking pasta": [0.0, 1.0],
        "baking bread": [0.1, 0.99],
        "japan travel": [1.0, 0.0],
    }

    def embed(self, texts):
        for t in texts:
            yield self.VECTORS.get(t, [0.7, 0.7])


class StubGreenMemories:
    def __init__(self):
        self.topic_matcher_model = StubEmbedder()
        self.all_topics = []
        self.vocab_labels = ["japan travel"]
        self.hits = [
            {
                "id": "mem-1",
                "topic": "japan travel",
                "created_at": "2026-09-17T09:01:00",
                "content": "User plans a two-week trip to Japan in spring.",
            },
            {
                "id": "mem-2",
                "topic": "japan travel",
                "created_at": "2026-10-02T14:00:00",
                "content": "User prefers rural stays over city hotels.",
            },
        ]
        self.llms = [StubLLM(valid=True)]

    def get_topics_similar_to_label(self, label, max_topics=1,
                                    min_similarity=0.3):
        # Mechanically mirrors GREEN's real contract: the vocab probe
        # is similarity-thresholded at the caller's min_similarity.
        # One stored topic vector, aligned with "japan"-ish labels.
        sim = 0.9 if "japan" in label.lower() else 0.1
        if sim >= min_similarity:
            return self.vocab_labels[:max_topics]
        return []

    def get_relevant_memories(self, query, top_k=None, topic_boost=False):
        if "japan" in query.lower():
            return self.hits
        return []

    def get_memory_llm_chain(self):
        return [(llm, None) for llm in self.llms]


class StubLLM:
    """Replies with a citation-valid digest once, then a fixed script."""

    def __init__(self, valid=True, over_budget=False):
        self.valid = valid
        self.over_budget = over_budget
        self.calls = 0

    def add_msg(self, text, history, role):
        history.append({"role": role, "content": text})

    def chat(self, chat_history=None, stream=False, reasoning_effort=None,
             **kwargs):
        self.calls += 1
        prompt = chat_history[-1]["content"]
        if "Condense it" in prompt:
            return "Short [M:1] Known gaps: none."
        if self.valid and not self.over_budget:
            return (
                "The user is planning a spring trip to Japan [M:1] and"
                " prefers rural stays [M:2].\nKnown gaps: budget."
            )
        if self.over_budget:
            body = "x" * 5000
            return f"Plan details {body} [M:1]\nKnown gaps: budget."
        return "Invented fact with no citation at all."


# --- citation contract ------------------------------------------------

def test_citation_contract():
    print("citation contract (framework/citations.py):")
    reg = CitationRegistry()
    h1 = reg.register("M", "mem-1", "2026-09-17T09:01:00")
    h2 = reg.register("L", "log-7")
    h3 = reg.register("M", "mem-1", "2026-09-17T09:01:00")
    check("handle dedupe", (h1, h2, h3) == ("1", "2", "1"))
    check("valid citations accepted",
          reg.valid_citations(CITATION_RE.findall("[M:1] and [L:2]")))
    check("list citations accepted",
          reg.valid_citations(CITATION_RE.findall("[M:1 @ x]")))
    check("unknown handle rejected",
          not reg.valid_citations(CITATION_RE.findall("[M:9]")))
    check("kind mismatch rejected",
          not reg.valid_citations(CITATION_RE.findall("[L:1]")))
    expanded = reg.expand("fact [M:1] end")
    check("expand rewrites real ids",
          expanded == "fact [M:mem-1 @ 2026-09-17T09:01:00] end", expanded)
    check("handle_list sorted", reg.handle_list() == "L:2, M:1")


def test_deep_recall_delegation():
    print("deep_recall._Attempt delegates to the shared contract:")
    from ainara.framework.deep_recall import _Attempt

    a = _Attempt()
    a.register("M", "mem-1", "2026-09-17T09:01:00")
    check("valid through delegation",
          a.valid_citations(CITATION_RE.findall("[M:1]")))
    check("expand through delegation",
          a.expand("[M:1]") == "[M:mem-1 @ 2026-09-17T09:01:00]")


# --- engine gates ------------------------------------------------------

def make_engine(green):
    engine = TopicProfileEngine.__new__(TopicProfileEngine)
    engine.green_memories = green
    engine.template_manager = TemplateManager()
    engine._executor = None
    engine._lock = threading.Lock()
    engine._in_flight = None
    engine._pending = None
    engine._ready = None
    engine._artifact_subjects_provider = None
    return engine


def run_gate(engine, label):
    """Run the gate section of _profile by stubbing synthesis out."""
    captured = {}

    def fake_synthesize(subject, hits):
        captured["subject"] = subject
        captured["hits"] = hits
        return {"subject": subject, "report": "r", "citations": [],
                "topics": []}

    engine._synthesize = fake_synthesize
    return engine._profile(label), captured


def test_gates():
    print("gates:")
    from ainara.framework.config import config as app_config
    # The default stub corpus holds only 2 hits; keep gate 3c from
    # skipping below its production default of 3.
    app_config.set(
        "memory.injection.topic_profile.content_relevance.min_hits", 2
    )
    green = StubGreenMemories()
    engine = make_engine(green)

    # Gate 2: dedupe against in-history artifacts (similarity, not
    # string equality)
    engine._artifact_subjects_provider = (
        lambda: ["trip to japan planning"]
    )
    report, _ = run_gate(engine, "japan vacation prep")
    check("dedupe skips drifted same-subject label", report is None)

    engine._artifact_subjects_provider = lambda: ["cooking pasta"]
    report, captured = run_gate(engine, "japan vacation prep")
    check("different subject passes dedupe", report is not None)
    check("synthesis received the label", captured.get("subject")
          == "japan vacation prep")

    # Gate 3a: vocabulary probe threshold
    green.vocab_labels = []
    green.get_topics_similar_to_label = (
        lambda label, max_topics=1, min_similarity=0.3: []
    )
    report, _ = run_gate(engine, "japan vacation prep")
    check("no stored topic above threshold skips", report is None)

    # Gate 3b: empty content retrieval skips
    green.get_topics_similar_to_label = (
        lambda label, max_topics=1, min_similarity=0.3: ["japan travel"]
    )
    green.get_relevant_memories = lambda query, top_k=None, topic_boost=False: []
    report, _ = run_gate(engine, "japan vacation prep")
    check("empty retrieval skips", report is None)
    app_config.set(
        "memory.injection.topic_profile.content_relevance.min_hits", 3
    )


def test_content_relevance_floor():
    print("gate 3c content-relevance floor:")
    from ainara.framework.config import config as app_config
    green = StubGreenMemories()
    engine = make_engine(green)
    synthesis_called = []

    def fail_synthesize(subject, hits):
        synthesis_called.append((subject, hits))
        return {"subject": subject, "report": "r", "citations": [],
                "topics": []}

    engine._synthesize = fail_synthesize

    # (a) The corpus retrieves only tangential neighbors (cooking
    # topics against a japan subject, cosine ~0.31/0.40 < 0.35): the
    # run must be dropped BEFORE synthesis — no hollow report.
    green.hits = [
        {"id": "mem-c1", "topic": "cooking pasta",
         "created_at": "2026-09-17T09:01:00",
         "content": "User cooks pasta on Sundays."},
        {"id": "mem-c2", "topic": "cooking pasta",
         "created_at": "2026-09-18T09:01:00",
         "content": "User bakes sourdough on weekends."},
        {"id": "mem-c3", "topic": "cooking pasta",
         "created_at": "2026-09-19T09:01:00",
         "content": "User prefers fresh pasta over dried."},
    ]
    report = engine._profile("japan vacation prep")
    check("tangential-only retrieval skips before synthesis",
          report is None and synthesis_called == [])

    # (b) Mixed retrieval: only genuinely relevant candidates reach
    # synthesis.
    green.hits = green.hits + [
        {"id": "mem-j1", "topic": "japan travel",
         "created_at": "2026-09-17T09:01:00",
         "content": "User plans a two-week trip to Japan in spring."},
        {"id": "mem-j2", "topic": "japan travel",
         "created_at": "2026-10-02T14:00:00",
         "content": "User prefers rural stays over city hotels."},
    ]
    app_config.set(
        "memory.injection.topic_profile.content_relevance.min_hits", 2
    )
    report = engine._profile("japan vacation prep")
    check("mixed retrieval synthesizes", report is not None)
    check("only relevant candidates reached synthesis",
          synthesis_called
          and {h["id"] for h in synthesis_called[0][1]}
          == {"mem-j1", "mem-j2"},
          str(synthesis_called and [h["id"]
                                    for h in synthesis_called[0][1]]))

    # (c) Fail open: without an embedding model the floor cannot run
    # and every candidate passes (advisory layer; a rare extra profile
    # beats silencing genuine coverage).
    green.topic_matcher_model = None
    green.hits = green.hits[:3]  # the cooking-only trio again
    synthesis_called.clear()
    report = engine._profile("japan vacation prep")
    check("no embedding model fails open",
          report is not None and len(synthesis_called[0][1]) == 3)
    app_config.set(
        "memory.injection.topic_profile.content_relevance.min_hits", 3
    )


def test_artifact_cap_policy():
    print("artifact cap (adaptive sizing + eviction plan):")
    from ainara.framework.config import config as app_config
    green = StubGreenMemories()
    engine = make_engine(green)

    check("adaptive cap <=8k window", engine.artifact_cap(4096) == 1)
    check("adaptive cap <=32k window", engine.artifact_cap(16384) == 2)
    check("adaptive cap >32k window", engine.artifact_cap(65536) == 3)
    check("missing window defaults conservative",
          engine.artifact_cap(None) == 1)
    app_config.set("memory.injection.topic_profile.artifacts.max", 5)
    check("explicit override wins", engine.artifact_cap(4096) == 5)
    app_config.set("memory.injection.topic_profile.artifacts.max", 0)

    japan = {"role": "reflex_profile", "subject": "trip to japan planning",
             "content": "[Reflex profile: trip to japan planning]"}
    cooking = {"role": "reflex_profile", "subject": "cooking pasta",
               "content": "[Reflex profile: cooking pasta]"}

    # Room available: nothing evicted.
    check("under cap evicts nothing",
          engine.plan_artifact_evictions([japan], 2, "japan vacation prep")
          == [])

    # At cap: the drifted subject (cooking, cosine 0.31 vs the live
    # japan topic) goes first — the incoming report is, by the
    # staleness gate, the live subject.
    evict = engine.plan_artifact_evictions(
        [japan, cooking], 2, "japan vacation prep")
    check("drifted subject evicted first", evict == [cooking], str(evict))

    # Cap 1 with two in history: both go (room for one incoming).
    evict = engine.plan_artifact_evictions(
        [japan, cooking], 1, "japan vacation prep")
    check("shrunken cap evicts down to room", set(map(id, evict))
          == {id(japan), id(cooking)})

    # Without an embedding model: degrade to oldest-first.
    green.topic_matcher_model = None
    evict = engine.plan_artifact_evictions(
        [japan, cooking], 2, "japan vacation prep")
    check("no embedder degrades to oldest-first", evict == [japan])
    # No current topic: same degradation.
    green.topic_matcher_model = StubEmbedder()
    evict = engine.plan_artifact_evictions(
        [japan, cooking], 2, None)
    check("no current topic degrades to oldest-first", evict == [japan])


def test_anti_fabrication():
    print("anti-fabrication validator:")
    green = StubGreenMemories()
    green.llms = [StubLLM(valid=False)]
    engine = make_engine(green)
    hits = green.hits
    report = engine._synthesize("japan vacation prep", hits)
    check("uncited synthesis dropped (fail to silence)", report is None)


def test_budget_condense():
    print("budget / condense:")
    green = StubGreenMemories()
    from ainara.framework.config import config as app_config
    app_config.set("memory.injection.topic_profile.report_max_chars", 1000)
    green.llms = [StubLLM(valid=True, over_budget=True)]
    engine = make_engine(green)
    report = engine._synthesize("japan vacation prep", green.hits)
    check("over-budget report condensed", report is not None
          and len(report["report"]) <= 1000,
          f"len={len(report['report']) if report else None}")
    check("citations survive condensing", report is not None
          and "[M:" in report["report"])
    app_config.set("memory.injection.topic_profile.report_max_chars", 4000)


def test_staleness():
    print("staleness gate:")
    green = StubGreenMemories()
    engine = make_engine(green)
    check("same subject accepted",
          engine._staleness_gate("trip to japan planning",
                                 "japan vacation prep"))
    check("different subject rejected",
          not engine._staleness_gate("trip to japan planning",
                                     "cooking pasta"))
    check("topic degraded to none is stale",
          not engine._staleness_gate("trip to japan planning", None))


def test_budget_post_expansion():
    print("budget measured on the expanded (injected) text:")
    green = StubGreenMemories()
    long_id = "mem-" + "a" * 60
    green.hits = [{
        "id": long_id,
        "topic": "japan travel",
        "created_at": "2026-09-17T09:01:00",
        "content": "User plans a two-week trip to Japan in spring.",
    }]
    llm = StubLLM(valid=True)

    def chat(chat_history=None, stream=False, reasoning_effort=None,
             **kwargs):
        llm.calls += 1
        prompt = chat_history[-1]["content"]
        if "Condense it" in prompt:
            return "Short [M:1] Known gaps: none."
        # Within handle-space budget (the [M:1] handle is 5 chars) but
        # expansion rewrites it into a ~90-char real-id citation and
        # pushes the injected text past the cap.
        return "x" * 970 + " [M:1]\nKnown gaps: budget."

    llm.chat = chat
    green.llms = [llm]
    from ainara.framework.config import config as app_config
    app_config.set("memory.injection.topic_profile.report_max_chars", 1000)
    engine = make_engine(green)
    report = engine._synthesize("japan vacation prep", green.hits)
    check("expansion-inflated report triggered condense", llm.calls == 2)
    check("final report within budget",
          report is not None and len(report["report"]) <= 1000,
          f"len={len(report['report']) if report else None}")
    check("expanded real-id citation present",
          report is not None and f"[M:{long_id}" in report["report"])
    app_config.set("memory.injection.topic_profile.report_max_chars", 4000)


def test_transition_gate():
    print("transition gate (trigger_on_transition):")
    green = StubGreenMemories()
    engine = make_engine(green)
    engine._executor = ThreadPoolExecutor(max_workers=1)
    fired = []
    engine.trigger = lambda label: fired.append(label)
    engine._already_profiled = lambda label: False

    # Same subject, re-worded label (cos ~0.95 >= 0.7): no fire.
    engine.trigger_on_transition(
        "japan vacation prep", "trip to japan planning"
    )
    check("re-wording of live subject does not fire", fired == [])
    # Genuine transition (cos 0.0 < 0.7): fires.
    engine.trigger_on_transition("cooking pasta", "trip to japan planning")
    check("genuine transition fires", fired == ["cooking pasta"])
    # First computation (no previous label): always a transition.
    engine.trigger_on_transition("trip to japan planning", None)
    check("first computation fires",
          fired == ["cooking pasta", "trip to japan planning"])
    # Artifact-dedupe backstop still blocks repeats.
    engine._already_profiled = lambda label: True
    engine.trigger_on_transition("cooking pasta", "trip to japan planning")
    check("already-profiled backstop blocks", len(fired) == 2)
    engine._executor.shutdown(wait=True)


def test_single_flight():
    print("single-flight / pending slot:")
    green = StubGreenMemories()
    engine = TopicProfileEngine.__new__(TopicProfileEngine)
    engine.green_memories = green
    engine.template_manager = TemplateManager()
    from concurrent.futures import ThreadPoolExecutor
    engine._executor = ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="test"
    )
    engine._lock = threading.Lock()
    engine._in_flight = None
    engine._pending = None
    engine._ready = None
    engine._artifact_subjects_provider = lambda: []

    gate_delay = threading.Event()
    first_started = threading.Event()

    def fake_profile(label):
        if label == "first subject":
            first_started.set()
            gate_delay.wait(timeout=5)
        return {"subject": label, "report": f"r-{label}",
                "citations": [], "topics": []}

    engine._profile = fake_profile
    engine.trigger("first subject")
    first_started.wait(timeout=5)
    engine.trigger("second subject")
    engine.trigger("third subject")  # latest-wins overwrite
    with engine._lock:
        check("pending slot holds latest trigger",
              engine._pending == "third subject")
    gate_delay.set()
    deadline = time.time() + 5
    while time.time() < deadline:
        with engine._lock:
            if engine._ready and not engine._in_flight:
                break
        time.sleep(0.05)
    with engine._lock:
        check("in-flight drained", engine._in_flight is None)
        check("latest pending subject won",
              engine._ready is not None
              and engine._ready["subject"] == "third subject",
              str(engine._ready and engine._ready["subject"]))

    # take_ready_report empties the slot atomically
    report = engine.take_ready_report("third subject")
    check("take returns the report", report is not None)
    check("slot empty after take",
          engine.take_ready_report("third subject") is None)
    engine.shutdown()


def test_artifact_role_sanitize():
    print("provider sanitization (user role + system_hint wrapper):")
    from ainara.framework.llm.ollama import OllamaLLM
    from ainara.framework.utils import reflex_artifact_provider_message

    raw_artifact = {
        "role": ARTIFACT_ROLE,
        "content": "[Reflex profile: japan trip]\n\nBody here.",
        "subject": "japan trip",
        "tokens": 42,
    }
    wire = reflex_artifact_provider_message(raw_artifact)
    check("mapped to user role (broad provider compatibility)",
          wire["role"] == "user")
    check("content wrapped in system_hint tags",
          wire["content"].startswith("<system_hint>\n")
          and wire["content"].endswith("\n</system_hint>"))
    check("metadata keys dropped", set(wire.keys()) == {"role", "content"})

    # ollama path: the artifact is replaced wholesale, other messages
    # pass through untouched
    prep = OllamaLLM._prepare_messages_for_ollama
    history = [
        {"role": "user", "content": "hi"},
        raw_artifact,
    ]
    msgs = prep(SimpleNamespace(), history)
    check("reflex_profile mapped to user via wrapper",
          msgs[-1]["role"] == "user"
          and "<system_hint>" in msgs[-1]["content"])
    check("other messages untouched", msgs[0] == {"role": "user",
                                                  "content": "hi"})


def test_artifact_never_persisted():
    print("chat-memory guarantee (structural, not behavioral):")
    # The artifact enters the corpus only through chat_memory.add_entry.
    # Verify chat_manager's persistence call sites carry no artifact
    # role: the only add_entry calls in the codebase pass explicit
    # user/assistant text, never history entries.
    import inspect

    from ainara.framework import chat_manager as cm
    src = inspect.getsource(cm)
    add_entry_calls = [
        line.strip() for line in src.splitlines()
        if "chat_memory.add_entry" in line
    ]
    check("every add_entry call passes an explicit user/assistant role",
          all('"user"' in c or '"assistant"' in c
              for c in add_entry_calls),
          str(add_entry_calls))
    check("no persistence path references the artifact role",
          "reflex_profile" not in
          "".join(add_entry_calls))


def main():
    test_citation_contract()
    test_deep_recall_delegation()
    test_gates()
    test_content_relevance_floor()
    test_anti_fabrication()
    test_budget_condense()
    test_budget_post_expansion()
    test_staleness()
    test_transition_gate()
    test_single_flight()
    test_artifact_cap_policy()
    test_artifact_role_sanitize()
    test_artifact_never_persisted()
    print()
    if failures:
        print("FAILED:")
        for failure in failures:
            print(f"  - {failure}")
        sys.exit(1)
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
