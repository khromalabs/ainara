# GREEN Context Clusters — explicit contextual sibling tagging

**Status:** Draft
**Related:** `docs/architecture/green-memories-consolidation.md`,
`ainara/framework/green_memories.py`, Deep Recall agent-tier refactor.

## Motivation

GREEN currently has two sibling mechanisms, both *derived* groupings:

- **Temporal siblings** (`_expand_with_temporal_siblings`): memories
  created within a ±time window are treated as thread fragments. The
  grouping signal is **positional** — co-occurrence in time, not
  meaning.
- **Topic siblings** (`_expand_with_topic_siblings`): exact-label
  equality on `topic`. The grouping signal is **subject**, kept whole
  by `_snap_topic`'s embedding-snap on new labels.

Neither answers the question that matters most at retrieval time: *which
memories belong to the same story?* A conversation that plans a trip
touches flights, lodging and budget — three topic labels, one narrative
arc. When a later query hits the lodging memory, the topic machinery
cannot surface the flights and budget facts, and the temporal window
cannot be trusted to span them reliably either.

The holistic Phase A processor is now the one component that actually
sees the arc while memories are being formed. That is the right place
to capture the grouping explicitly, at birth, instead of reconstructing
it statistically after the fact.

### The idea

Phase A tags which of its candidates are **context siblings** — members
of the same episode. The tag is stored as a first-class field and
becomes the expansion axis for injection: a very-high-ranking hit
expands to its cluster, so the model receives the surrounding episode,
not an isolated fact.

This is the "Evolving Embeddings Network" reading of the acronym:
clusters form at extraction, merge across sessions when they continue
the same thread, and evolve as retrieval units.

## Design

### 1. Phase A emits batch-local group tags

Candidates gain an optional `group` field — a short batch-local label
(`"A"`, `"B"`, ...). The extraction template
(`framework.green_memories.holistic_candidate_extraction_system.mu`)
instructs: group candidates that belong to the same episode or
narrative arc; leave singles untagged; one conversation may yield zero,
one or several groups.

Anti-fabrication is trivial here: a group references nothing outside
the batch — there are no IDs to fabricate. `_parse_extraction_candidates`
only validates shape (short string; absent = untagged). Untagged
candidates are singletons; the system degrades to today's behavior.

### 2. Framework owns cluster identity

Group labels are ephemeral. At Phase B assimilation, every candidate of
a tagged group receives one framework-generated
`context_cluster_id` (e.g. `cctx_<uuid>`); untagged candidates get
their own singleton id.

**Cross-batch continuation (the merge rule):** if any member of a
batch-group goes through the normal reinforce path against an existing
memory that carries cluster `C`, the **whole group adopts `C`** — the
processor judged the group contextually coherent, and "this batch
continues an existing thread" is an identity statement, not a
per-fact one. The alternative (per-member adoption) forks the group and
is rejected: it would split one episode across two clusters on a
similarity coin-flip.

Guardrails: whole-group adoption only fires through Phase B's existing
store-safe decisions (a validated reinforce — never a bare similarity
score), and group size is capped (`max_group_size`), bounding blast
radius if the extractor over-groups. Note the inheritance: the
reinforce path already skips retracted/wrong memories ("don't
reinforce a hallucination"), so adoption can never enter a cluster
through a hallucinated match — the fail-closed guard comes along at
zero cost. Cluster membership is stored identity, not recomputed
similarity: when a reinforce rewrites a member's text and its embedding
drifts, membership holds — only an explicit merge changes the graph.

### 3. Storage: one nullable column, no cluster table

`user_memories` gains `context_cluster_id TEXT NULL`, mirrored into the
Chroma metadata (required for retrieval-side metadata filtering).
Migration via `_update_schema`; legacy rows stay NULL = "not a cluster
member", and expansion simply skips them. No retroactive LLM pass.

Members ARE the cluster — there is no separate clusters table, hence
nothing to garbage-collect. A cluster whose members all decay, retire
or retract stops surfacing naturally.

### 4. Injection-side cluster expansion (the payoff)

In `get_relevant_memories`, after ranking: when a hit's
`semantic_score` clears `cluster_expand_threshold` (a sibling of the
existing `semantic_floor`), pull up to `cluster_expand_max` same-cluster
members — ranked by **similarity to the current query** (embeddings are
already in Chroma; one metadata-filtered query), not by stored
`relevance` (the episode's historically strongest member is not
necessarily the one this turn needs). Tier caps mirror
`topic_siblings_max` so small-context models are not crowded.

Mechanical only — zero LLM in the retrieval path. Rendered members
keep their per-memory status annotations (`PAST EVENT:`, `RETRACTED
MEMORY:`), which remain attached to the right fact. This is
deliberately the same contract as every other GREEN surface: facts are
framework-computed, the model reads them, it does not reconstruct them.

The gate is **conjunctive**: expansion fires when `semantic_score ≥
expand_threshold` AND the hit's topic is in the relevant/session topic
set. Either signal alone has a failure mode — embedding score alone
drags in lexically-close but topically-drifting hits; topic alone is
too coarse. Tiered bands turn the binary gate into a graduated
depth curve (higher band → more members, up to `expand_max`), so
"one match → one memory" becomes "confidence → episode depth" with no
cliff where one similarity point doubles the injection block.

### 5. Config

Under `user_profile.green_memories` (declared in
`resources/config.schema.json`):

- `context_clusters.enabled` (default `true` — additive retrieval
  behavior, escape hatch for tuning/regression)
- `context_clusters.expand_threshold`
- `context_clusters.expand_max`
- `context_clusters.max_group_size`

### 6. Interplay with the existing expansions

The doctrine: **LLM judgment at birth replaces mechanical reconstruction
where judgment covers; the mechanical layer stays as a fail-open
backstop.** Mechanical expansions are cheap (a SQL query, no LLM) and
are the only coverage when tagging silently degrades (provider drops
the `group` field → parser yields singletons; under-tagging; legacy
rows). Degradation must widen visibility the dumb way, never silently
narrow it — same philosophy as the poison-pill consolidation
guarantee.

- **Temporal siblings — retirement candidate, sequenced.** They are a
  positional proxy for exactly what clusters judge at birth, and
  cluster adoption spans batches, which the ±window never reliably
  did. Path: backfill legacy NULL rows → measure cluster coverage for
  a release or two (expansion applies the cluster first; temporal
  stays only as fallback for untagged/legacy rows) → delete. Not on
  day one: NULL rows and adoption-free new episodes need the fallback
  during transition.
- **Topic siblings — stay, distinct job.** A cluster is an *episode*
  (beginning, end); a topic is the *subject's whole history* across
  episodes and months. Status lifecycle decisions in the
  consolidation context need the subject-wide view — past and wrong
  included, deliberately: judging "the renovation is finished" against
  a cluster from March misses June's contractor episode and last
  year's retracted attempt, both of which the topic view surfaces.
  Episodes also intentionally do NOT span conversations unless a
  reinforce bridges them — a new conversation on an old subject
  correctly starts a new cluster.
- **Fallback-only, not parallel machinery.** When a hit has cluster
  coverage, expansion uses it; the mechanical sibling queries apply
  only for untagged/legacy rows or when the cluster yields too few
  members. This avoids paying for both expansions on every retrieval.
- **Duplicate handling / `_snap_topic`** are untouched; cluster
  adoption rides on top of the reinforce decision, it does not replace
  any Phase B branch.

## Explicit non-goals

- **No stored compressed composites.** A synthesized "expanded memory"
  breaks source attribution (`source_message_ids`), per-memory status
  lifecycle (a wrong fact baked into a narrative cannot be surgically
  retracted) and per-memory reinforcement/decay. Compression, if ever
  wanted, is injection-time rendering only — never persisted.
- **No second grouping axis replacing `topic`.** Clusters and topics
  coexist: episode vs. subject. One axis is LLM-proposed at birth, one
  is framework-snapped vocabulary.
- **No LLM calls in the retrieval path.**

## Failure modes

- **Over-grouping** → `max_group_size` cap; worst case a bloated
  cluster surfaces bounded extra members.
- **Under-grouping** → untagged candidates behave exactly as today.
- **Wrong cross-batch adoption** → only through a validated reinforce,
  i.e. behind the existing anti-fabrication validator; retraction of
  the anchor memory does not dissolve the cluster (members stay
  individually lifecycled).
- **Provider regression on the `group` field** → parser drops it,
  singletons, silent degradation with a logged malformed count.

## Sketch of the work

1. Template + `_parse_extraction_candidates` (group field, validation).
2. Schema column + Chroma metadata mirror + `_update_schema` migration.
3. Phase B cluster assignment + whole-group adoption on reinforce.
4. Injection expansion in `get_relevant_memories` + config keys.
5. Offline tests: parser group validation, adoption logic, expansion
   caps, migration with legacy NULL rows.
6. Fold the durable decisions into
   `docs/architecture/green-memories-consolidation.md` and delete this
   proposal when it lands.

## Future directions (not this proposal)

- **Cluster-aware decision contexts (update-side propagation, by
  judgment).** When Phase B decides anything about memory M, the
  decision context expands to M's cluster — the LLM sees the
  surrounding episode and may emit individually-validated sibling
  transitions ("the July 12th booking supersedes the old flight AND
  the lodging booked around it, not the passport memory").
  Visibility expands mechanically; effects propagate only as
  per-member judgments through the existing fail-closed validator.
  Algorithmic auto-mutation of siblings (retract M → auto-demote
  cluster-mates) is rejected: LLM-free state mutation, against
  doctrine.
- **Cluster-level reinforcement (Hebbian).** Every expansion event is
  the cluster firing. A mechanical co-retrieval counter per member
  becomes a usage-derived edge weight: members that historically
  co-fire with a hit rank higher at expansion time, and
  frequently-fired episodes earn tempered decay — strong neighborhoods
  strengthen as wholes. The network's structure accumulates from use,
  not authorship; this is the "Generatively Reinforced" reading made
  literal. Standing propagation is bounded: a reinforce on one member
  grants a fraction of its bump to `current`-status siblings, capped —
  reinforcement and decay are standing signals (mechanically safe
  today), unlike epistemic ones (create/update/retract), which stay
  judgment-only.
- Optional one-time backfill pass over legacy NULL rows (cheap, since
  it can reuse the consolidation context already assembled for Phase B).
- The structural metaphor (graph-ANN neighbor traversal, adjacency
  propagation) borrows retrieval *structure* only. What GREEN keeps
  that raw embedding networks lack is epistemic state —
  `current/past/wrong`, retraction, source attribution. Structure is
  borrowed; the lifecycle semantics are never traded away for
  retrieval elegance.
