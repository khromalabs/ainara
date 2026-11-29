# Proposal: Deep Recall search quality — evidence, echo hygiene, fusion

**Status:** Draft — idea captured directly as a proposal; no issue opened yet (open one when implementation starts, per the proposals-first workflow in `AGENTS.md`).
**Implementation status (2026-11-29):** §1.1 (P0 score-space fix) is implemented on the dev branch: `vector_base.py` contract, `chroma.py` normalization + probe, `vector_recipe.py` epoch, `_SemanticFloorBreaker`, guard tests. §1.2/§1.3 and §2 are design-only.
**Author:** Rubén Gómez
**Date:** 2026-11-29
**Related:** `ainara/framework/deep_recall.py` (engine + tools), `ainara/framework/green_memories.py` (`get_relevant_memories`, semantic floor), `ainara/framework/storage/chroma.py` (similarity conversion), `docs/proposals/deep-recall-inner-links.md`
**Reproduction scripts:** `notes/deep_recall_replay_eval.py`, `notes/deep_recall_search_eval.py` (offline, read-only, against the real corpus)

---

## 1. Motivation: the recall that failed

Repeated requests to recover the token-migration plan ("move the
$AINARA token from Solana to Arbitrum", designed in conversation on
2026-10-13/14 and refined 2026-10-16) returned no results. The corpus
was investigated offline (real stores, read-only) and the failure was
reproduced and root-caused. It is NOT one bug but THREE stacked
failures, in this order of severity:

### 1.1 P0 regression — invalid similarity space × injection floor (2026-11-21, #33)

The vector index stores **unnormalized** embeddings (norm ≈ 3–4.2,
every doc since 2024-10 — verified across the whole `persona-default`
collection) with Chroma's default L2 metric. The retrieval code
converts distances with `similarity = 1 - distance/2`, which is only
valid for **normalized** vectors (squared-L2 between unit vectors).
On this index the formula yields deeply negative values (−2 to −9)
for every candidate.

Before 2026-11-21 this was latent: negative scores only distorted
ordering, and recency/importance boosts kept memories surfacing.
Commit 46c674c0 (`green: semantic-only injection floor`, #33) added
`semantic_floor = 0.15` as a hard gate — turning every negative score
into a prune. Result, from the logs (259 events, 2026-11-21 → today):

```
Semantic floor 0.15 pruned 60/60 contextual candidates   (100.0%)
```

**Every** contextual memory retrieval since 2026-11-21 returned zero
candidates. The reflex tier has been blind and Deep Recall's
`search_memories` tool could never return a single memory. With
correct cosine math the plan memories rank at the top (cos 0.50–0.64
for "plan para migrar el token de Solana a Arbitrum") — the corpus was
never the problem.

**Fix (implemented 2026-11-29 — a contract, not a patch):**
- **Single score-space contract** in `framework/storage/vector_base.py`:
  `SCORE_SPACE_VERSION` ("l2-unit"), `to_unit_vector()` (write-time
  and query-time normalization) and `similarity_from_distance()` —
  the ONE conversion point. Consumers must never convert distances by
  hand; the historical duplicated `1 - dist/2` formulas (chroma.py,
  green_memories.py) now call the shared method. Keeping the default
  L2 metric + normalizing both sides means consumers needed zero
  formula changes.
- **Recipe bump + score-space epoch**: `vector_recipe.FAMILY_RECIPES`
  chat 2→3, profile 3→4; the marker now records `score_space`, and a
  contract mismatch alone marks the mirror stale. This is the one-time
  rebuild trigger (~28k chat docs + ~3k memories re-embedded from the
  relational source of truth; disposable mirror, no data at risk).
  Documented migration policy in the module docstring: vector changes
  (model/normalization/metric) always rebuild; METADATA changes should
  prefer in-place backfill (collection.update, no re-embedding) so a
  schema addition never costs a 20-minute rebuild again.
- **Startup probe** (`ChromaVectorStorage._verify_score_space`): one
  embed call at init asserts stored vectors are unit-normalized AND
  re-embedding a stored text reproduces its direction — catches both
  a stale unnormalized index and embedding-model drift, loudly
  (CRITICAL) instead of silently.
- **Floor circuit breaker** (`_SemanticFloorBreaker` in
  green_memories.py): 5 consecutive retrievals pruning 100% of a
  non-empty candidate set trip the breaker — the floor fails OPEN and
  a CRITICAL is logged — until any retrieval keeps a candidate. A
  gate that fires always is a defect, and that is now mechanically
  detectable.
- **Guard tests** (`scripts/test_vector_similarity_space.py`, 16
  checks): conversion roundtrip, unit-norm write, probe detection of a
  simulated unnormalized collection, marker score-space epoch, breaker
  trip/restore.

Side benefit: GREEN's duplicate-detection paths treat `score < 0.1`
as "very similar" in distance terms — with unnormalized vectors
(norm ≈ 4) that required cos > 0.997, effectively disabling dedup;
unit vectors make the threshold behave as designed.

### 1.2 Recall-echo pollution — failed recalls poison future recalls

Deep Recall's conversational surface (skill_intention sentences,
digests, retry speech) is stored as ordinary assistant messages in the
chat corpus. Fusing the **45 topic-relevant queries the loop actually
issued** (extracted from logs) into one RRF pool, the top 8 slots are
ALL echoes ("Claro, déjame buscar en la memoria todo lo que tengamos
sobre eso…", 2026-11-28/29) with coverage=26/45 — the echoes match
recall queries almost verbatim and crowd out the real evidence. The
failure is self-reinforcing: failed recall → echoes stored → echoes
outrank evidence → next recall fails harder.

This also invalidates pure coverage-completeness ranking as
originally conceived: echo text trivially matches every subject, so
"more subjects matched" amplifies pollution, not findings.

**Fix:** mechanically tag framework-generated recall surface records
at write time (the framework knows when it emits the deep_recall
intention sentence and stores the `_orakle_offload_digest_` trail) and
exclude tagged records from Deep Recall's own `search_logs` results.
Framework-level tagging, not content heuristics — the same
authorization-doctrine logic: classification is a framework
responsibility.

### 1.3 Query formulation — keyword soup underperforms natural language

The loop's actual queries (logs) are telegraphic keyword soup, mostly
English-flavored for a Spanish corpus: "AINARA token migration V2
Arbitrum Kleros", "Arbitrum migración token AINARA razones pasos
planificados cronograma estado". Replayed against the real corpus and
scored against the manually located ground truth (60 plan-bearing
messages, 2026-10-13/14 + 2026-10-16):

| Approach | GT hits@8 | ≥1 hit | zero-hit |
|---|---|---|---|
| 45 replayed production queries (L2 rank) | mean 0.40 | 27% | 73% |
| same, proper cosine | mean 0.31 | 24% | 76% |
| natural-language compound queries (ES) | 1–3 / 8 | — | — |
| subject-atomized fused search (arbitrary subjects) | 1 / 8 | — | — |

Findings:
- **Language is not the failure mode** (ES 0.47 vs EN 0.37 mean hits —
  the multilingual embedder copes).
- **The index metric is not the failure mode** (cosine ≈ L2 ranking).
- **Naive atomization is WORSE than a good compound query** (1/8):
  keyword-subject queries dilute embedding space and the plan lives in
  long conversational messages (doc-level dilution). The instinct
  "atomize to avoid phrasing issues" is not supported by the data;
  phrasing *quality* (complete declarative questions) is what matters.
- Even the best production query (3/8) surfaced evidence the loop
  never assembled into a digest — 106 investigations → 21 digests
  (~80% fail) in the retained logs, with heavy query redundancy across
  turns and provider failovers (45 near-duplicate queries for one
  topic).

---

## 2. Design sketch (post-fix improvements, in order)

### 2.1 Investigator prompt: queries are questions, not keywords
The investigator system prompt should state the query contract
mechanically: queries are complete declarative questions in the
conversation's language, one aspect per query ("¿qué secuencia acordamos
para migrar el token a Arbitrum?"), never keyword lists; exact/FTS mode
is the only keyword-shaped tool. This is a prompt change plus a nudge:
the tool observation may append a one-line reminder when a query looks
like a keyword dump (heuristic, advisory only).

### 2.2 Per-attempt evidence fusion (the coverage idea, corrected)
Keep the loop's autonomy, but accumulate evidence mechanically: every
search registers its hits in the attempt's citation registry (already
exists). The final synthesis instruction includes a framework-computed
evidence pool ranked by RRF over per-query ranks + a subject-coverage
bonus — applied to the loop's OWN query stream, not to pre-atomized
subjects. Post echo-suppression (1.2), coverage becomes a meaningful
completeness signal again. The model words the digest; coverage
numbers are injected data, never model-computed.

### 2.3 Evidence survival across provider failover
Each provider attempt starts with a fresh citation registry, discarding
everything prior searches found. Handing the accumulated handle registry
+ evidence pool headers to the next attempt is mechanical state, not
model memory, and directly attacks the observed redundancy (45
near-identical queries across 6–7 attempts for one topic).

### 2.4 Regression eval harness
Promote the reproduction scripts into `scripts/evaluation/tests/` with
this incident as the first labeled case (query log → GT window +
content gate → hits@k report per approach). Any future retrieval
change (embedding model, metric, floor, fusion) replays the same
labeled cases. The eval runs offline against the user's stores; CI
skips it when stores are absent.

---

## 3. Non-goals

- No change to the reflex tier's latency budget: 1.1 is a correctness
  fix, not a new pipeline; fusion (2.2) lives in Deep Recall only.
- No LLM-based query decomposition: the loop LLM already decomposes;
  batching its own natural-language queries (2.1/2.2) beats an extra
  decomposition pass, and free-form atomizers were the *worst*
  performer in the data.
- No re-embedding with a larger model in this proposal: doc-level
  dilution (long conversational messages) is a real second-order
  limitation, measurable once 1.1–1.3 land, and deserves its own
  proposal with fresh numbers.

## 4. Open questions

- Similarity-space fix: normalize-on-write + rebuild, or `cosine`
  collection metric? (Rebuild cost ~27.8k docs, minutes; both fix the
  score space. Normalization keeps the existing L2 index format.)
- Echo tagging: metadata flag on the message row (SQLite) vs. filtering
  at query time by marker regex? Row-level flag is authoritative and
  survives marker renames.
- Floor circuit-breaker policy: fail-open vs. CRITICAL-log-only?
  Doctrine says the floor is a weak gate; a sustained 100% prune is a
  defect, so fail-open matches the doctrine's spirit.
