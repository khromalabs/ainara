# Proposal: Deep Recall retrieval gap — lexical anchoring & variant bridging

**Status:** Phase 1 implemented (2026-12-18): mechanical lexical-coverage
fusion at the shared storage layer + golden-set harness. C/D
implemented (2026-12-18): persistence rule in the investigator
protocol + mechanical zero/thin-hit hints + strengthened surrender
guardrail. See "Implementation decisions" below. Stage B DESIGNED
(2026-12-18, full-store scan variant — supersedes the two-route §B
sketch), not yet implemented. Real-session validation pending.
**Related:** `docs/architecture/green-memories-consolidation.md`,
`docs/proposals/green-context-clusters.md`,
`docs/proposals/green-supersession-sweep.md` (complementary, separately
tracked; its supersession sweep now traverses memory grounds rather than
searching, and its bootstrap reuses this proposal's Stage-B machinery,
see §6)
`ainara/framework/deep_recall.py`, `ainara/framework/chat_memory.py`,
`ainara/framework/green_memories.py`

## Case study: the 2026-12-16 "peluquero" recall miss

A live session produced a full failure chain that survived the
subject-mixing fix shipped the same day (see `orakle: resolve subjects in
skill selection via identity context`, commit `a274043a`). The selection
layer behaved correctly; the recall layer still missed a target that was
**in the corpora all along**.

The target: a rich 2026-12-05 conversation about a young hairdresser and
AI agents for viral content ("una charla que tuve hace un par de días en
la **peluquería**... dos chicos muy jóvenes... el que me cortó el pelo"),
followed by an assistant turn even invoking `search_web` for AI-content
statistics.

Three attempts failed before one succeeded:

1. **Timeframe over-tightening.** The user asked "hace unos días" (a few
   days ago); the extracted timeframe scoped the investigation to
   2026-12-13 → 2026-12-16. The conversation was 11 days back. Every
   search was scoped to a window that excluded the target by construction.
2. **Morphological-variant miss (the core one).** With a correct 30-day
   window and a Spanish query ("peluquero joven agentes IA contenido
   viral"), the semantic search still failed to surface the Dec 5 message.
   The target text says "peluquería"; the query says "peluquero". The user
   found the conversation instantly with the UI's literal history search
   for "peluquería". Only a Deep Recall query for "peluquería" itself
   found it.
3. **Thin-evidence early surrender.** The failing investigation spent
   1 `search_memories` + 1 `search_logs` call in 2 turns and emitted a
   "not found" digest. The investigator protocol mandates reformulation
   (synonyms, related topics, the other corpus, another phrasing) when
   results are thin; in practice it barely tried. Absence of evidence was
   reported — honestly, per the anti-fabrication contract — as
   evidence of absence.

Side observation: the honest-surrender behavior worked as designed at
every step. The failure is retrieval, not fabrication.

## Why the semantic layer misses this (analysis, open for revision)

The corpus backends are ChromaDB collections embedded with
`paraphrase-multilingual-MiniLM-L12-v2` (ONNX-quantized, 384-dim), chosen
for local-first latency. Expecting disappointment here is reasonable, but
the blame is structural, not a ChromaDB defect:

- **Bi-encoder geometry vs lexical anchoring.** A single 384-dim vector
  must carry the whole message's meaning. In a long conversational
  message, the salient rare word ("peluquería") contributes a small share
  of the embedding; the query's dominant terms ("agentes IA contenido
  viral") pull similarity toward other, more "on-topic" messages. Bi-
  encoders are known-weak at rare-term and morphological-variant anchoring
  — this is the classic gap hybrid retrieval (BM25 + dense) exists for.
- **Quantization + model size.** The ONNX-quantized MiniLM loses
  precision exactly where fine lexical distinctions live.
- **Retrieval-set dilution.** `search_logs` returns hits ranked within the
  window and clipped (LOG_HIT_CLIP = 400 chars per hit, limited result
  count); a message that ranks just below the cut never reaches the
  investigator, and the digest cannot cite what it never saw.
- **"a few days ago" resolution.** `resolve_date_bound` mapped the
  phrase to a tight window with no fallback widening — correct per its
  contract, wrong for recall, where a failed scoped search should widen,
  not conclude.

## Design sketch (candidate directions, deliberately not yet agreed)

Doctrine anchors: skills are deterministic pills — query expansion and
window-widening should be **mechanical, framework-computed**, not model
discipline; facts injected as data. The investigator keeps judging, the
engine guarantees the options exist.

### A. Mechanical stem-variant expansion (engine level)

At the semantic route of `chat_memory.search_entries` (and GREEN's
`get_relevant_memories`): before embedding, expand the query with stem
variants (light, language-aware stemming — "peluquer*" → peluquero,
peluquería, peluquerías...). Embed 1..N variants, merge rankings (e.g.
reciprocal-rank fusion). Deterministic, benefits every consumer of the
corpora (Deep Recall, GREEN reflex tier, contextual injection).

Open question: does stem expansion help or hurt multilingual embeddings?
Needs measurement before committing (see F).

### B. Hybrid literal OR-union

> **SUPERSEDED (2026-12-18)** by the full-store-scan design in
> "Stage B" under Implementation decisions below: the same goal —
> exact-word hits never vanish under embedding geometry — achieved
> without a second route or backend.

Run the existing text route (include/exclude term machinery already
implemented in `search_entries`) alongside the vector route and merge
results. Exact-word hits — like the user's successful "peluquería" search
— can then never vanish under embedding geometry. The surface contract
stays one ranked list; the two routes are an engine-internal detail.

Open question: ranking merge weights; how to present dual-route provenance
in tool-result headers without confusing the investigator's citation
protocol.

### C. Investigator persistence rule (prompt + mechanical nudge)

When a scoped search returns zero/thin hits, the investigator MUST (a)
widen the window or drop date scope once, and (b) reformulate with lexical
variants once, before any surrender digest. Pair the prompt rule with a
mechanical hint in the tool-result header: "0 hits in this window — the
framework suggests widening scope or trying stem variants" — the engine
offers the option as data; the model still chooses.

### D. Timeframe fallback widening

When a timeframe-derived window yields nothing across both corpora, the
investigator (or the engine) retries unscoped. "hace unos días" resolves
tight; recall is the one place where a miss should escalate the window,
not conclude the gap.

### E. Wider targets

GREEN's reflex tier and per-turn contextual injection share the same
embedding geometry — the same variant miss silently degrades the
"20 dynamically retrieved memories" injected per turn. A/B should be
implemented at the shared storage layer so all consumers inherit them.

### F. Evaluation before implementation

A small golden-set harness (recall queries with known target messages,
including Spanish morphological-variant pairs, multi-word paraphrases,
rare-name lookups) measuring hit@k for: current semantic, stem-expanded,
hybrid union. Also the natural place to evaluate a stronger embedding
model (e.g. multilingual-e5, bge-m3) under local-first latency budgets —
a model swap is the bluntest instrument and must not be chosen without
numbers. Anchors into the benchmarking effort sketched in
`docs/proposals/orakle-routing-benchmark.md`.

## Success criteria

- The case-study query ("peluquero joven agentes IA contenido viral",
  30-day window) retrieves the Dec 5 conversation at hit@3.
  **MET by Phase 1 on the synthetic reconstruction** (baseline MISS →
  hit@2); real-corpus validation pending.
- No regression on the existing reflex-tier latency budget. **MET**:
  ~+12 ms/query for the coverage pass, well inside the reflex budget.
- Investigator surrender digests only after widened + variant retries
  (observable in `turns` and tool-call counts in trace records).
  **Mechanism landed** (persistence mandate + hints + surrender
  guardrail); behavior verification pending real sessions.

## Implementation decisions (agreed 2026-12-18, Phase 1)

Landed in `ainara/framework/storage/lexical_boost.py`, wired inside
`get_vector_backend()` so every consumer of the corpora inherits it;
harness in `scripts/evaluation/recall_benchmark/`.

- **Mechanism**: deterministic content-term extraction (stopword drop
  + light es/en stemming + accent folding) → IDF-weighted term
  coverage per fetched document (term weight = window rarity, so the
  salient rare anchor outweighs common terms shared by every on-topic
  distractor) → final order = dense similarity + scale × coverage
  (default 0.4, chosen by harness sweep; config
  `memory.vector_storage.lexical_boost.{enabled,scale}`).
- **Prefix tolerance bridges derivation**: 5-char shared-prefix rule
  (with 0.75 ratio) matches peluquero/peluquería while rejecting
  false cognates (agencia ⊄ agentes). Light stemming bridges
  inflection (corriendo/correr). Irregular morphology stays out of
  scope; a stronger embedding model remains direction E/F territory.
- **Score-space contract untouched**: the blend affects ORDER only;
  returned similarities/distances stay true dense values, so GREEN's
  semantic floor and every consumer threshold keep working unchanged
  (verified by `scripts/test_vector_similarity_space.py`).
- **Direction A (stem expansion) rejected as specified** — variant
  enumeration proved unnecessary; the coverage blend achieves the
  anchoring mechanically. **RRF evaluated and rejected** for this
  re-ranking role: rank fusion flattens the coverage-magnitude gap
  and cannot rescue a buried anchor at any K. Stage B (full-store
  scan) keeps a single score space, so RRF has no role there either.
- **Harness**: `scripts/evaluation/recall_benchmark/` (golden.jsonl —
  personal data, kept in the private `ainara-private-datasets` repo;
  cases: faithful peluquero reconstruction, morph-verbs, rare-name,
  regression-control; offline `--selftest` for the term machinery;
  strict regression gate where a baseline MISS improved by the boost
  is an improvement, not a regression). Results: hit@3 0.75 → 1.00,
  hit@5 0.88 → 1.00, MRR 0.71 → 0.88, zero regressions.

### Stage B — DESIGNED (2026-12-18), not yet implemented

**Problem with the current coverage blend.** It re-ranks only what the
dense route surfaced inside the over-fetch window (4× limit, capped
by collection size). In the ~23-doc golden corpus that covers
everything; in a real corpus of thousands of messages a target at
dense rank #400 is invisible no matter how good the re-ranking is.
Retrieval-set dilution (§ analysis above) has a floor: what never
enters the window can never climb.

**Redesign: full-store candidate generation in the wrapper** — the
Phase-1 candidate-generation philosophy from
`green-supersession-sweep.md` (mechanical, exhaustive, over the
whole store), applied to RANKING instead of that proposal's judgment
verdicts. The sweep remains a separate, complementary fix: it needs
LLM judgment because its actions mutate state; §B needs only ranking
— no LLM in the loop, doctrine-clean. (2026-12-18 update: the sweep
was redesigned around memory grounds and now traverses rather than
searches — this full-store-scan machinery feeds that proposal's
bootstrap clustering instead of its runtime; the ranking role here is
unchanged.)

Mechanism, all inside `LexicalBoostStorage` (same seam, every
consumer inherits):

1. **Whole-window fetch**: replace the bounded `collection.query`
   with `collection.get(where=...)` — same where-clause semantics
   (metadata filters, `ts_key` bounds), returning every document in
   scope with its embedding. The over-fetch window problem
   disappears: every doc in the date range is a candidate.
2. **In-process dense ranking**: one matmul of the query unit vector
   against the stored unit-vector matrix (score-space contract
   guarantees unit-normalized vectors, so cosine = dot product).
   O(N) per query, bypassing HNSW — fine at local-first scale (the
   sweep measured the same pattern as "trivially cheap" at 3.3k
   docs); the where-clause bounds N per query.
3. **Embedding cache**: the wrapper already intercepts
   `add_documents`/`delete`/`reset`, so it maintains the unit-vector
   matrix (+ doc texts) in memory, invalidated on write — sub-ms
   dense+coverage per query after warmup, likely faster than
   Chroma's query path. Bounded: full scan up to a large-N cap,
   falling back to the bounded query beyond it.
4. **Literal anchor match over the full window**: documents matching
   ANY query content term (the existing prefix-tolerant, stem-aware
   machinery) are candidates even at zero dense similarity — the
   exact-word guarantee the original §B sketch wanted.
5. **One ranking**: candidates scored by the existing blend (dense
   similarity + scale × IDF coverage; IDF now computed over the full
   window — corpus-global, more principled than window-local). No
   RRF: there is one score space, no routes to fuse.

Why this beats the original two-route sketch:

- No dependency on a text-search path in GREEN's SQLite store (the
  pending verification §B previously required — moot).
- No scope asymmetry to normalize (vector route context-agnostic vs
  text route context-scoped): one collection, one where-clause
  semantics.
- No merge layer or dual-route provenance: the surface contract —
  one ranked list, original dense scores untouched — is unchanged
  from Phase 1.

Acceptance criteria:

- New golden case with enough filler documents to bury the target
  below the current dense window (the current dataset cannot
  exercise this stage); target must be retrieved at hit@3 with the
  full-scan arm and must MISS with the bounded-query arm.
- No regression on the existing golden cases or the negative
  control.
- Per-query latency at real-corpus scale (thousands of docs) inside
  the reflex-tier budget, measured with the cache warm.

### C/D — implemented (2026-12-18)

D folded into C as one persistence rule, three mechanical layers in
`ainara/framework/deep_recall.py` + the investigator template:

- **Template mandate**: a PERSISTENCE RULE bullet in
  `framework.deep_recall.investigator_system.mu` — before any 'not
  found' conclusion the investigator must have tried (a) one widened
  or dropped date scope and (b) one reformulation with lexical
  variants (peluquero→peluquería, singular/plural, synonyms);
  timeframes resolve tight ('a few days ago' is a guess) — if scoped
  searches fail, retry once UNSCOPED before concluding (D).
- **Mechanical hints as data**: `search_memories` 0-hit windows carry
  a `HINT (framework)` line (widen scope once, word variants, other
  corpus); thin windowed hits (< 3) carry a widening hint;
  `search_logs` 0-hits and empty `browse_logs` periods carry the
  widening/variant hint. The engine offers the options; the model
  still chooses.
- **Strengthened surrender guardrail**: the engine tallies semantic
  hits across the attempt (`retrieval`); a digest citing nothing when
  EVERY search returned zero hits — the 2026-12-16 signature — is
  nudged once with the persistence instruction (widened + variant
  retries), exactly like the existing no-retrieval-at-all nudge.
  Observable in `turns`/tool-call counts in trace records per the
  success criteria.

## Non-goals

- No LLM-in-the-loop query rewriting at the engine level (agent-tier
  machinery stays in the investigator; the engine stays mechanical).
- No re-embedding migration triggered casually: any model swap must come
  with the evaluation harness numbers and an explicit re-embed plan.
