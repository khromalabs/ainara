# GREEN Memories — Two-Phase Consolidation

How conversation history becomes persistent memory. Related:
`ainara/framework/green_memories.py`, `framework/grounds_bootstrap.py`,
`docs/architecture/orakle-skills.md`
(anti-fabrication contract), Deep Recall agent-tier refactor.

## The two phases

Consolidation splits into two phases with different points of view. The
root cause of the legacy design's failure mode — thread fragmentation —
was that the extraction LLM judged each chat turn through a 2-turn
keyhole; a subject discussed across 15 turns became several shard
memories patched downstream by batch context, temporal/topic sibling
expansion and post-hoc duplicate consolidation. That machinery still
exists (it reconciles against the *historical* shard store), but the
per-turn keyhole is gone.

### Phase A — holistic candidate extraction (no store access)

One LLM call over the **whole new-conversation batch**, rendered as a
single pruned conversation view. Purely extractive: no vector search,
no retrieval, no store interaction — the template carries **no store
vocabulary and no IDs**, so there is nothing to fabricate. Standing
context comes from the synthesized user profile summary.

Output: a candidate list — `text` (written once with the full thread in
view), `topic_hint` (existing topic vocabulary provided), `refs`
(message references for source attribution) and `is_correction` (an
explicit user correction of established fact — flagged only; Phase A
cannot resolve it without store access).

Because the model sees the whole arc, **intra-batch supersession
resolves at extraction time**: "subject opened in turn 3, closed in
turn 15" yields one candidate describing the closed outcome. The
intermediate states never exist as memories at all.

### Phase B — per-candidate assimilation (all store-safety logic, deliberately)

Each candidate goes through `_extract_and_assimilate_memory`:
semantic search against the store, then the single fused decision
`ignore / create / reinforce / retract`, validated status transitions,
wide-ground snapping. The fail-closed `_filter_transition_ids` validator,
retraction's high bar, duplicate consolidation and reserved-field
contracts are untouched — Phase B is where store safety lives.

The batch's **remaining (not-yet-assimilated) candidates** join the
decision context (no IDs — nothing stored yet), so candidate-vs-
candidate conflicts resolve regardless of Phase B ordering.
Temporal/topic sibling expansion and duplicate handling remain for
**cross-batch** reconciliation against the historical shard store.

## Context budget: holistic-first, chunked-fallback

The extraction budget derives from the **memory LLM's own context
window** (`_extraction_budget_chars`): ~3.5 chars/token × half the
window (the rest is template scaffold + candidate-list headroom). An
8K local model gets a proportionally small budget and chunks
automatically; a 128K+ model takes the whole batch in one call. No
configuration needed — low-spec setups are supported by construction,
not by a fixed default that would hand them an impossible prompt.

`user_profile.green_memories.max_extraction_chars` is an **optional
hard cap** for users who want to bound even a capable model (0 =
derive from context window). The legacy `extraction_context_turns`
knob is retired; its semantics do not transfer, so the value is
ignored with a logged deprecation notice.

**Chunking seams are purely budget-bound** (greedy fill) — never
artificial time-gap splits. The batch is extracted as one view
whenever it fits; when it does not, prior candidates are
forward-carried into the next chunk's prompt for cross-chunk dedup, so
a mid-thread cut still resolves. One caveat: the budget is derived
from the *primary* memories provider; a fallback provider with a
smaller window may receive an oversized chunk (Phase A failure skips
the chunk, retried next run — same poison-pill shape as the legacy
path).

## Input hygiene: the pruned view

Raw data blobs and code blocks dominate the token budget while
carrying near-zero lasting-fact value. The Phase A view is pruned
mechanically (`_prune_extraction_text`, presentation-only — the store
and every other consumer keep full content):

- fenced code blocks ≥ `extraction_pruning.code_block_min_lines`
  (default 6) → `[code block: ~N lines, lang]`
- single lines > `extraction_pruning.max_line_chars` (default 400;
  pasted JSON dumps, logs, tables) → `[long line truncated: ~N chars]`

Each view line is prefixed `[role <message-id> | <timestamp>]` — the
ref is what candidates cite.

## Durability: the timestamp is the only anchor

The processed timestamp advances **ahead of processing, per chunk** —
before the chunk's Phase A call. This is the legacy poison-pill
guarantee restored at chunk granularity: a memory once stalled
production for days, so the pipeline is designed so that **any
failure can only skip work forward, never block, re-loop or
re-process**. Worst case per interruption: one chunk of conversation
goes unconsolidated; committed memories are never corrupted (all
writes are single SQLite transactions) and SQLite↔vector divergence
is repaired by the startup drift-repair machinery.

Per chunk: timestamp advance → Phase A call → Phase B per candidate.

Failure shapes:

- **Phase A all-providers-failed** → the chunk is skipped forward
  (its turns are consumed) and counted in the loss ledger; the run
  continues with the next chunk.
- **Phase A malformed output** → `ValueError` feeds provider fallback;
  per-item validation rejects malformed entries individually (logged
  count), duplicate texts dropped, refs fail-closed against the ids
  shown in the view, candidate count capped
  (`_EXTRACTION_MAX_CANDIDATES_PER_CHUNK`) as the over-extraction
  backstop behind the template's salience bar.
- **Phase B all-providers-failed for one candidate** → that candidate
  is skipped forward and counted; the chunk continues.
- **Crash/kill mid-run** → the in-progress flag survives; the next
  run's start converts it into a ledger loss event (the crash itself
  cannot do the accounting). Loss magnitude: at most the interrupted
  chunk.
- **Overlap re-processing never happens** — the timestamp never moves
  backwards, so no run ever sees already-consumed turns. There is no
  staging journal: nothing persists between the phases, and there are
  no recovery loops by design.

## Wide grounds: the topic contract

Topic is a wide, inclusive concept naming an AREA of life or activity —
"Employment", "User environment", "Ainara Project" — never a per-memory
facet ("Domain Registration", "Token Naming"). The original intent was a
common ground for memories; free-form per-memory minting drifted it into
facet labels (~1 topic per 2-3 memories in the live store), which
fragmented exactly the story clusters that supersession needs to traverse.
The contract, restored:

- **Write time (minting)**: Phase A's topic section assigns ONE wide
  ground — reuse-widest from the rank-matched existing vocabulary, or
  propose a new one only for a genuinely new important concept, phrased
  wide. No abstain: anything that survived the ignore gates has a home
  (standalone facts land in wide stable grounds). The minting prompt
  reads the CONVERSATION, not the memory text alone — memories minted
  mid-story inherit the story's ground even when their text names none
  of the story's entities.
- **Label identity is framework-owned**: `_snap_topic` merges
  near-duplicate proposals onto the canonical string (embedding
  similarity ≥ `topic_snap_min_similarity`). The LLM judges meaning; the
  framework owns identity — the same split as every anti-fabrication
  contract.
- **Registry is derived**: the open grounds are simply the distinct
  topic set of `current` memories — no registry table, no new persistent
  structures. An explicit registry (with retirement states) is deferred
  until ground churn makes it necessary.
- **Bootstrap** (`_bootstrap_grounds`, flag `grounds_bootstrap_v1`,
  idempotent, background thread after `_consolidate_topic_vocabulary`):
  one-time heal of a fragmented vocabulary. Labels backed by ≥ 5
  memories are ESTABLISHED wide grounds; every other label snaps onto
  its nearest established ground at embedding similarity ≥ 0.6 (pure
  planner: `framework/grounds_bootstrap.py`; validated on the live
  store: 1,415 labels → 910 grounds, 423 mechanical snaps). Unsnapped
  labels cluster among themselves (≥ 0.7) and are LLM-named in batched
  calls (reuse established / propose wide / reject — fail-forward per
  batch). Writes go through `_apply_topic_relabel` (SQLite + vector
  mirror, logged, reversible). Unmatched labels keep their label; the
  residual one-off tail ages out via relevance decay.

The retrieval side is unchanged: session-topic detection stays free-form
and ephemeral (correct for boost), and the lexical entity-anchor
machinery remains the precision signal. The `topic` column keeps its
name (schema stability); its contract is the ground label.

## The supersession sweep

Supersession used to be retrieval-bounded and voluntary: Phase B could
enumerate `past_memory_ids`, but only for memories it happened to see
(a recorded reversal left 12 of 14 stale plan memories invisible at the
most generous retrieval window), and nothing mechanically guaranteed
coverage. The sweep makes coverage a framework guarantee.

- **Trigger (write time, Phase B only)**: a decision that CHANGES stored
  state — non-empty `past_memory_ids` or a `retract` — records a sweep
  event `{id, seed_id, reason, attempts, first_seen_at,
  processed_candidate_ids}` under the `green_sweep.events` metadata key.
  The seed is the correcting memory; identical seeds deduplicate.
  Recursion is structurally impossible: the recorder's only call sites
  live in the Phase B assimilation flow, so sweep-attributed changes
  can never spawn events. Reinforces and plain creates never trigger.
- **Orchestration**: `_process_sweep_events()` runs at BOTH ends of the
  consolidation run — a prefix before the new-messages pipeline (drains
  the standing queue, running even when there are no new messages) and
  a suffix after Phase B completes, so events recorded by THIS run's
  decisions are swept in the SAME run: the store is clean before the
  user chats with it, closing the residual-surfacing loop (stale
  memories that stay retrievable can surface mid-conversation and find
  their way back into the next consolidation's memories). Per-run
  budget (2 events, oldest first), attempts cap 2 with a `given_up`
  counter, fail-forward throughout. `processed_candidate_ids` makes
  the shortlist cap honest across runs: judged candidates are never
  re-judged, the remainder stays queued, and the event drains when
  traversal yields nothing new.
- **Phase 1 — mechanical traversal (not search)**: ALL current memories
  sharing the seed's ground — complete by construction, no thresholds,
  no rankings — plus the entity-anchor backstop: cross-ground strays
  sharing ≥ `min_anchors` (2) rare seed anchors (df fraction ≤ 0.05,
  `lexical_boost` machinery). Ranked by anchor overlap, then
  accumulated relevance; shortlist capped per run (25). The cap is a
  per-run bound, not a completeness bound.
- **Phase 2 — batched judgment**: one LLM call over the visible
  shortlist, with the seed text and reversal reason in view, emitting
  one verdict per candidate: **supersede** (asserts the dead state →
  `past`), **rewrite** (compound: durable content welded to a dead claim
  → mechanically apply an LLM-proposed rewrite shedding ONLY the dead
  clause), **unaffected** (mere references → untouched).
  Over-supersession is the primary risk; the three-verdict form and the
  ground traversal that deliberately includes unaffected memories are
  what prevent it. Anti-fabrication: verdict ids validated against the
  shortlist actually shown (unknown dropped, logged); silence defaults
  to unaffected (fail-safe: untouched); a rewrite without usable,
  distinct text degrades to unaffected.
- **Phase 3 — mechanical application**: framework write paths only
  (`_set_memories_status`, `_update_memory`). The relevance-inheritance
  rule: the correcting memory absorbs the accumulated relevance of what
  it superseded — capped per EVENT across runs (`relevance_transfer_cap`),
  so truth never stays out-ranked by what it replaced. Every
  sweep-attributed change is `[GREEN]`-logged with the seed id. Nothing
  is deleted; verdict reversal is manual via existing edit surfaces.
- **Product policy**: sweeps never surface in conversation. The
  user-visible outcome of a healthy sweep is simply that the assistant
  stops suggesting cancelled things. The ONE sanctioned surface is the
  startup progress bar: sweep events report a mechanical phase label
  through the same progress channel as chunks and candidates — its
  judgment calls are LLM work, and without a label the bar would sit
  frozen for tens of seconds on local models. The label carries
  candidate-level progress ("Sweeping superseded memories... (25/76)",
  "Resuming memory sweep... (250/260)" when the boot continues an
  event that already had persisted progress); the judged/pool counts
  are framework-computed (the pool denominator is persisted on the
  event as `pool_size` and is a live count, never a promise of
  remaining work) and the bar maps the judged/pool fraction into its
  window so a multi-boot drain reads as forward motion. Beyond that,
  diagnostics only: `get_processing_health()` reports `sweep_queued` /
  `sweep_given_up`.
- **Seeding pre-existing corrections**: write-time triggers only fire on
  new decisions; `scripts/evaluation/seed_sweep_events.py` queues the
  store's pre-existing cancellation memories (copy-first by default,
  `--live` deliberate).

## Processing-health ledger

Every skip is visible — to the *system*, never to the conversation (this
application is a natural conversational experience: technical issues are
solved by the system or quietly logged, never surfaced for user feedback).
`_record_processing_loss()` writes cumulative metadata
(`green_processing_health.loss_events`, `last_loss_at`,
`last_loss_reason`); `get_processing_health()` exposes the ledger plus
run state (`run_in_progress`, `run_started_at`) and the sweep queue
counters (`sweep_queued`, `sweep_given_up`) as a developer/support
diagnostics surface (same tier as the `[GREEN]` log tag). Manual recovery
flows can build on the same keys later.

Self-healing of recorded losses (deferred consolidation — re-running the
same pipeline over the recorded gap, duplicate-free for the precisely
recorded event types) is drafted in
`docs/proposals/green-memories-self-healing.md`; implementation deferred
until this pipeline has been observed in daily use.

## Source attribution

Candidates carry `refs` validated mechanically at extraction time
(`refs ⊆ message ids shown in the view` — same anti-fabrication stance
as digest citations: attribution can only point at lines the LLM
read). The framework merges them into the memory's
`source_message_ids` in one write, exactly as the reinforcement path
does; `_create_new_memory`, `_update_memory` and
`_find_and_handle_duplicate` take a `source_ids` list instead of a
message pair.

## Derived-content exclusion

Turns whose assistant message carries a mechanical trail marker are
never re-assimilated: `group_extraction_turns()` skips them (counted
as skipped trail turns). The skip set `_DERIVED_TRAIL_MARKERS` holds
`_orakle_offload_digest_` (offload + skill-side analysis digests) and
`_orakle_agent_dossier_` (agent dossiers) — both are derived, cited
views of data the framework already processed, often of this very
memory store; re-assimilating them would be self-referential drift.
New mechanical trail markers must join the tuple.

## Cost shape

The legacy path cost one full decision call per turn — even for
`ignore`. Two-phase costs one call per chunk + K consolidation calls,
where K (real candidates) ≪ turn count; single-turn batches are
near-identical. Over-extraction (everything looks story-worthy when
seen holistically) is guarded by the Phase A template's explicit
salience bar, Phase B's `ignore` as a second gate, and the per-chunk
candidate cap as the mechanical backstop.

## Deliberately out of scope

Retrieval, boosting, decay and the GREEN embedding network itself;
cross-session long-horizon synthesis (the profile summarizer's job);
any change to the anti-fabrication validator contracts (they transfer
to Phase B as-is).
