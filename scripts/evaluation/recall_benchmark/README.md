# Recall Benchmark (lexical gap)

Golden-set harness for the Deep Recall retrieval gap:
*does the deterministic lexical-coverage fusion on dense retrieval
surface targets that bi-encoder geometry alone buries, without
regressing queries the baseline already answers?*

Background and case study:
`docs/proposals/recall-retrieval-lexical-gap.md`. The boosted arm is
the `LexicalBoostStorage` wrapper (`ainara/framework/storage/lexical_boost.py`)
installed inside `get_vector_backend()`, so these numbers apply to
every consumer of the corpora (Deep Recall, GREEN's reflex tier,
contextual injection).

## Mechanism under test

For every query, mechanically (no LLM in the loop):

1. Content terms: stopword drop + light es/en stemming + accent
   folding; prefix-tolerant matching so "peluquer" bridges
   peluquero/peluquería (with a 5-char floor that rejects false
   cognates like agencia/agentes).
2. Each fetched document is scored by IDF-weighted term coverage —
   each term weighted by its rarity in the fetched window, so the
   salient rare anchor outweighs common terms every on-topic
   distractor shares.
3. Final order = dense similarity + `--scale` (default 0.4) ×
   coverage. Returned similarities/distances stay the true dense
   values (score-space contract); the blend affects ORDER only.

## What it measures

Two arms over the same shared Chroma collection:

| Arm | Retrieval |
|---|---|
| `baseline` | dense only (raw `ChromaVectorStorage`) |
| `lexical_boost(scale=S)` | dense + coverage blend |

Per query: rank of the first expected document, hit@1/3/5, MRR, mean
latency (ms, over `--repeat` timed runs after warmup). Exit code 1 if
any query that baseline HIT ranks worse with the boost (strict by
default, `--no-strict` to opt out); a baseline MISS improved by the
boost is the feature under test, not a regression.

## Current results (scale 0.4, first landing)

| Arm | hit@1 | hit@3 | hit@5 | MRR |
|---|---|---|---|---|
| baseline | 0.62 | 0.75 | 0.88 | 0.71 |
| lexical_boost(0.4) | 0.75 | **1.00** | **1.00** | 0.88 |

The headline: the case-study query ("peluquero joven agentes IA
contenido viral") goes from MISS to hit@2; the "chicos jóvenes viral
reels marcas" paraphrase from rank 5 to rank 1; zero regressions,
including the negative-control case. Latency costs ~12 ms/query (the
stemming + coverage pass over the over-fetched window). Scale sweep
found 0.3–0.5 all reach hit@3 = 1.00; 0.4 is the default (headroom for
noisier real corpora). RRF rank-fusion was evaluated and REJECTED: it
flattens the coverage-magnitude gap and cannot rescue a buried anchor
at any K.

## Running

```bash
source venv/bin/activate   # needs the framework venv (chromadb + fastembed)
python scripts/evaluation/recall_benchmark/runner.py            # report + regression gate
python scripts/evaluation/recall_benchmark/runner.py --scale 0.5
python scripts/evaluation/recall_benchmark/runner.py --selftest # offline, no model
```

The first real run loads the local MiniLM embedding model (same one
the framework uses), so expect a slow warmup and fast subsequent runs.

## Dataset

The golden set contains personal information (live-session case
studies) and lives OUT of this repo, in the private
`ainara-private-datasets` sibling checkout (`recall_benchmark/golden.jsonl`
there). Resolution order: `--dataset` flag → `AINARA_PRIVATE_DATASETS_DIR`
env var → `../ainara-private-datasets` → legacy in-repo
`datasets/golden.jsonl` (for local untracked copies).

One case per line:

```json
{"id": "...", "description": "...",
 "documents": [{"id": "...", "text": "..."}, ...],
 "queries": [{"query": "...", "expect": ["<doc id>"], "note": "..."}]}
```

Cases share one collection; runner prefixes ids with the case id to
avoid upsert collisions.

Current cases:

- **peluquero** — the 2026-12-16 live-session miss, faithful
  reconstruction: long message with the "peluquería" anchor buried
  mid-text, drowned by 12 on-topic distractors (AI agents, viral
  content).
- **morph-verbs** — Spanish verbal inflections (correr/corriendo/corrí).
- **rare-name** — one rare proper noun inside generic contract talk.
- **regression-control** — a query the baseline answers reliably that
  the boost must not displace.

## Known limitations

- The blend can only reorder what the dense route surfaced within the
  over-fetch window (4× limit, capped by collection size). A target
  buried BELOW that window needs the Phase-2 literal OR-union
  (proposal §B) — the next step this harness will measure.
- Collections are small (~6–23 docs); real corpora are orders of
  magnitude larger. The harness isolates the boost effect; corpus-scale
  behavior should later be validated against recorded (anonymized)
  real sessions.
- The golden set is hand-written. Add real miss cases as they surface
  in live sessions (in the private `ainara-private-datasets` repo) —
  the peluquero case is the template (query, expected doc, note with
  the session/date context).
- Irregular verb morphology (es/en) is out of scope for the light
  stemmer; the prefix-tolerance window covers derivational pairs
  (peluquero/peluquería) instead.
