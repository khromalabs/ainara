# GREEN Memory Benchmark — measuring the memory system against the field

**Status:** Draft — spun off 2026-12 from a memory-architecture review
against the 2025–2026 research landscape. Not yet implemented.
**Related:** `docs/proposals/orakle-routing-benchmark.md` (the Orakle
sibling — same doctrine, different subsystem),
`scripts/evaluation/recall_benchmark/` (retrieval-stage micro-harness
whose dataset conventions this proposal reuses),
`docs/architecture/green-memories-consolidation.md`,
`ainara/framework/green_memories.py`, `ainara/framework/deep_recall.py`.

## Motivation

GREEN has rich *observability* (`[GREEN]` decision traces, injection
floor breaker, processing-health ledger) but no *ground truth*. Every
tuning decision today is judged by reading logs — which means the
framework's single most important question, "is this memory system
actually good at remembering?", is currently unanswerable with data.
Three consequences motivate this proposal:

1. **Tuning without instruments.** Every mechanism GREEN carries
   (semantic floor, topic boosts, decay constants, supersession) is a
   hand-tuned bet. A benchmark converts those bets into before/after
   numbers, the same way `recall_benchmark` already gates the lexical
   boost (hit@3 0.75 → 1.00, zero regressions).
2. **Borrow-with-proof.** The 2025–2026 field has converged on
   mechanisms GREEN partially has and partially lacks: bi-temporal
   validity (Graphiti), versioned belief selection (BELIEFMEM),
   contradiction handling (the STALE benchmark found even the strongest
   models at ~55% accuracy on memory validity). An eval harness is the
   anti-NIH instrument: adopt-or-reject external ideas by measurement
   on *our* workload, never by fashion.
3. **A legible artifact for outsiders.** After 23 months with zero
   external developer feedback despite steady silent clones, the
   project needs something a stranger can understand in one minute. A
   reproducible benchmark number with an open method is the cheapest
   such artifact; a framework architecture is not. This pairs with the
   routing benchmark's stated ambition (H-track: "carry to public
   benchmarks as a contribution").

## Strategy: two tiers, one harness

### Tier B (first): private golden set over real sessions

A LongMemEval-shaped harness living in
`scripts/evaluation/memory_benchmark/`, following the established
`recall_benchmark` conventions: golden cases in the private
`ainara-private-datasets` sibling checkout (personal data never enters
this repo), offline selftest, exit-code regression gate.

Dataset schema (one case per file — a *session series*, not a single
collection):

```json
{"id": "...", "description": "...",
 "sessions": [{"turns": [{"role": "...", "text": "..."}]}],
 "questions": [{"id": "...", "question": "...",
                "expect": {"answer": "...", "memory_ids": ["..."],
                           "type": "single_hop | temporal | update | abstention | multi_session"},
                "note": "..."}]}
```

Each question is scored on **three separate stages** — retrieval (were
the `memory_ids` surfaced?), decision (did the model consult memory vs
answer from parametric memory?), answer (LLM-judged correctness or
correct abstention). This mirrors the routing benchmark's stage
attribution and Deep Recall's reflex/deliberative split; a single
accuracy number would hide exactly the failures that matter (a perfect
retrieval wasted by a silent-memory answer is GREEN's success and the
assistant's failure).

Question types map onto GREEN's mechanisms under test:

| Type | Mechanism under test | Field reference |
|---|---|---|
| `update` | `_retract_memory`, supersession sweep proposal | STALE, BELIEFMEM, LongMemEval "knowledge updates" |
| `abstention` | `MIN_RELEVANCE_THRESHOLD`, semantic floor, fail-to-silence | LongMemEval abstention category |
| `temporal` | timestamp-first doctrine, temporal siblings | LongMemEval temporal reasoning |
| `multi_session` | Deep Recall deliberative tier (on/off arm) | LongMemEval multi-session |
| `single_hop` | reflex-tier retrieval + lexical boost | recall_benchmark, one level up |

Cases are harvested exactly like the peluquero case: real live-session
misses and successes, reconstructed faithfully with the session/date
context in the note. The private golden set grows with every real
anomaly; that is its compounding value.

### Tier A (second): LongMemEval for external comparability

LongMemEval (ICLR 2025) is the one public benchmark whose data *and*
judge script are open; its categories (extraction, knowledge updates,
temporal reasoning, abstention, multi-session) map almost one-to-one
onto GREEN's mechanisms. LoCoMo is avoided as the primary instrument
(known labeling errors). Run order:

1. Adapter: ingest LongMemEval's session dialogues as ChatMemory turns
   through the ordinary GREEN assimilation path (no special casing —
   the benchmark must exercise the real pipeline, including the
   derived-content exclusion).
2. Stratified subset first (~50–100 questions, cost-honest; the full S
   split is ~115K tokens × 500 questions and the answer model +
   judge both bill).
3. Report accuracy, Recall@k and NDCG@k for the retrieval stage,
   tokens per question, wall-clock. Cost numbers always published —
   same honesty rule as the routing benchmark's H6.

Caveat stated up front: LongMemEval dialogues are synthetic and
English-centric; GREEN is tuned for real es/en personal corpora. Tier
A is for *external comparability*, Tier B for *truth about our
workload*; neither substitutes the other.

## Comparison arms

- **GREEN baseline** (lexical boost on/off — it is already proven at
  the retrieval stage; end-to-end effect needs measuring).
- **Deep Recall on/off** (`deep_recall.max_turns = 0`): isolates the
  deliberative tier's contribution — currently the project's
  strongest untested architectural bet.
- **Mem0 (OSS, self-hosted)** as the external reference point: it is
  pip-installable, runs against local models, and implements the
  same extract-then-assimilate family GREEN belongs to. Beating,
  losing to, or trading differently against Mem0 on identical
  questions is the most direct answer to "was building GREEN worth
  it". Zep/Graphiti and Letta are deliberately out of scope as arms
  (external service + Neo4j; full agent server) — noted, not built.

## Phasing

1. **Harness skeleton** — `scripts/evaluation/memory_benchmark/`
   (runner, metrics module reusing `scripts/evaluation/metrics.py`,
   dataset resolution via the `recall_benchmark` conventions, offline
   selftest, flake8-clean; golden cases from live sessions in the
   private datasets repo).
2. **LongMemEval adapter + stratified subset run** — first external
   number, kept private until it is honest.
3. **Mem0 arm + public write-up** — README in the repo with method,
   numbers and cost, published as the outreach artifact (mirrors the
   routing benchmark's "contribution, not just regression suite"
   ambition).
4. **Regression gate** — golden-set run gates every GREEN-facing
   change (supersession sweep, context clusters, self-healing), the
   same way `recall_benchmark` gates the lexical boost today.

## Deliberately out of scope

- Turning the harness into a public leaderboard entry (later ambition,
  not a phase-1 goal).
- Multimodal memory evaluation (MemoryAgentBench territory; GREEN is
  text-first).
- STALE-style adversarial validity probing as a separate suite — its
  spirit (contradiction/invalidation cases) is folded into the Tier B
  `update` type instead.
