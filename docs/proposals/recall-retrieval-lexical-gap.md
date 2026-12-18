# Proposal: Deep Recall retrieval gap — lexical anchoring & variant bridging

**Status:** Draft — opened 2026-12-16 after live-session case study; left
open for further analysis before any implementation
**Related:** `docs/architecture/green-memories-consolidation.md`,
`docs/proposals/green-context-clusters.md`,
`docs/proposals/green-supersession-sweep.md` (§B here benefits GREEN's Phase B
assimilation retrieval, but the sweep's full-store scan is deliberately
retrieval-independent),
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
- No regression on the existing reflex-tier latency budget.
- Investigator surrender digests only after widened + variant retries
  (observable in `turns` and tool-call counts in trace records).

## Non-goals

- No LLM-in-the-loop query rewriting at the engine level (agent-tier
  machinery stays in the investigator; the engine stays mechanical).
- No re-embedding migration triggered casually: any model swap must come
  with the evaluation harness numbers and an explicit re-embed plan.
