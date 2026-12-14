# GREEN Memories — Two-Phase Consolidation

How conversation history becomes persistent memory. Related:
`ainara/framework/green_memories.py`, `docs/architecture/orakle-skills.md`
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
topic snapping. The fail-closed `_filter_transition_ids` validator,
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

## Processing-health ledger

Every skip is visible — to the *system*, never to the conversation (this
application is a natural conversational experience: technical issues are
solved by the system or quietly logged, never surfaced for user feedback).
`_record_processing_loss()` writes cumulative metadata
(`green_processing_health.loss_events`, `last_loss_at`,
`last_loss_reason`); `get_processing_health()` exposes the ledger plus
run state (`run_in_progress`, `run_started_at`) as a developer/support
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
