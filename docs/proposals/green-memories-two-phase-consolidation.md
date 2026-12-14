# Proposal: GREEN Memories — Two-Phase Consolidation (holistic extraction, per-candidate assimilation)

**Status:** Draft — discussion pending
**Author:** Rubén Gómez (original observation), drafted with AI assistance
**Date:** 2026-12-09
**Related:** `ainara/framework/green_memories.py`, `ainara/templates/framework.green_memories.consolidated_memory_processing.mu`, `docs/architecture/orakle-skills.md` (anti-fabrication contract), Deep Recall agent-tier refactor

---

## 1. Problem

GREEN Memories consolidates conversation history into persistent memories by
processing **one chat turn at a time** through a narrow window
(`extraction_context_turns`, default 2 previous turns + current). Each turn
gets a single fused LLM decision — `ignore / create / reinforce / retract`,
plus status transitions, duplicate consolidation and topic assignment — in
`_extract_and_assimilate_memory()`.

Judging a conversation through a 2-turn keyhole has a well-identified failure
mode: **thread fragmentation**. A subject discussed across 15 turns is
extracted as several shard memories instead of one micro-story. The codebase
carries extensive machinery that exists *only* to patch this downstream:

- `batch_context_memories` — memories created earlier in the same batch are
  merged into every subsequent turn's context, explicitly to prevent
  within-batch duplicates.
- `_expand_with_temporal_siblings()` — because "fragments of one thread are
  typically created minutes apart (**per-turn extraction**)".
- `_expand_with_topic_siblings()` — because shard memories of a subject
  "live under one topic label and semantic search rarely surfaces all of
  them"; status lifecycle decisions need cluster-wide visibility.
- The template's `duplicates` list — post-hoc consolidation of memories that
  should never have been created separately.
- The "micro-story growth" rule — a thread memory is rewritten turn after
  turn, compressing older developments to make room for the newest one. An
  N-turn thread costs N LLM calls, N DB writes and N embedding recomputes
  for what is conceptually *one* memory.

None of this machinery is wrong; it is scar tissue around a root cause: the
extraction LLM never sees the conversation as a whole.

## 2. Proposal

Split consolidation into two phases with different points of view:

### Phase A — Holistic candidate extraction (no store access)

One LLM call over the **whole new-conversation batch** (or a session-sized
chunk of it, see §3). Purely extractive: no vector search, no retrieval, no
store interaction. Standing context comes from the synthesized user profile
summary, exactly as today.

Output: a **candidate list**, each entry carrying:

- `text` — the synthesized memory text (compact style, per the current
  writing-style rules; written once with the full thread in view).
- `topic_hint` — suggested topic label (candidates list still provided).
- `supporting_turn_refs` — turn/message timestamps the candidate derives
  from, so the framework can attribute source IDs mechanically in one write.
- `is_correction` flag — the conversation suggests something previously
  stored is factually wrong (user explicitly corrected it). Phase A cannot
  resolve this (no store access); it only flags it for Phase B.

Crucially, because the model sees the whole arc, intra-batch supersession is
resolved *at extraction time*: "subject opened in turn 3, closed in turn 15"
yields one candidate describing the closed outcome — it never materializes
as a memory + `past_memory_ids` transition. Intermediate states stop
existing at all.

Candidates are **staged durably** (small staging table, or metadata record)
before any timestamp advances, so a crash between phases neither loses
extraction work nor double-extracts.

### Phase B — Per-candidate consolidation (existing machinery, unchanged)

Each staged candidate goes through the current decision path
(`_extract_and_assimilate_memory`, adapted): semantic search against the
existing store, then `ignore / create / reinforce / retract` + validated
status transitions + topic snapping. The fail-closed
`_filter_transition_ids` validator, retraction's high bar, duplicate
handling and reserved-field contracts are untouched — Phase B is where all
store-safety logic lives, deliberately.

`batch_context_memories` is replaced by the remaining staged candidates
(so candidate-vs-candidate conflicts across Phase B orderings still resolve),
and the remaining machinery (temporal siblings, topic siblings, duplicates
lists) stays as-is for *cross-batch* consolidation — the historical store
still contains old shards, and Phase B must keep reconciling against them.

## 3. Context-window flexibility

The design is **holistic-first, chunked-fallback** — not chunked-by-default:

- Commercial frontier models are at 128K–1M+; local models are following.
  A typical conversation batch (even a heavy day) fits trivially in 128K,
  and the candidate list output is small.
- `extraction_context_turns` semantics retire; the config knob becomes
  `max_extraction_chars` (or tokens, via the LLM's own context-window
  report): if the batch fits, Phase A runs in ONE call. If it does not,
  chunk **by session/time-gap boundaries** — natural thread boundaries, so
  fragmentation at the seams is acceptable — and pass the accumulated
  candidate list (small) into the next chunk's prompt for cross-chunk dedup.
- No hard ceiling needs to be enforced for capable models; the fallback
  exists purely so a 4K local model is not handed an impossible prompt.

## 4. Input hygiene: prune non-memorable bulk from the extraction view

Raw data blobs and code blocks in the chat log carry near-zero lasting-user-
fact value while dominating the token budget. Phase A's input is a
**pruned conversation view**, mechanically derived:

- Fenced code blocks longer than a threshold are replaced by a compact
  placeholder (`[code block: ~40 lines, python]`) — the *fact that code was
  discussed and about what* is memorable; the code itself is not.
- Long pasted raw data (JSON dumps, logs, tables, file contents) likewise
  collapsed to a descriptor line.
- Thresholds configurable; pruning is presentation-only (the store and
  other consumers keep full content).

This lets even moderately-sized context windows run the holistic path far
more often, and focuses the extraction LLM on what actually carries
narrative.

## 5. Derived-content exclusion (verification results)

The concern that Deep Recall reports injected into chat history could be
re-assimilated was re-verified. **Confirmed safe today**: every offload
digest and skill-side analysis digest persists as a trail chunk carrying the
unified `_orakle_offload_digest_` marker
(`framework/orakle_middleware.py::_offload_trail_chunk` /
`_analysis_trail_chunk`), and `group_extraction_turns()` skips any turn
whose assistant message contains that marker
(`framework/green_memories.py::_ANALYSIS_TRAIL_MARKER`), counting them as
`skipped_digest_turns`. The self-referential-drift doctrine ("the digest is
derived from this very memory store") holds.

**One gap found while verifying**: turns whose assistant message carries the
`_orakle_agent_dossier_` marker (agent dossiers, also derived from the
memory store) are NOT skipped by `group_extraction_turns()` — only the
offload/analysis marker is checked. A dossier turn is therefore eligible
for re-assimilation today. This proposal includes extending the skip set
to all mechanical trail markers (dossier, and future ones) as an independent
hygiene fix that can land before the two-phase work.

**Status: landed** (separate commit) — `group_extraction_turns()` now checks
a structured skip set `_DERIVED_TRAIL_MARKERS` (offload digest + agent
dossier); future mechanical trail markers join by adding one entry.

## 6. What changes, concretely

| Component | Change |
|---|---|
| `process_new_messages_for_update()` | Loop restructured: prune view → Phase A per chunk → stage → Phase B per candidate. Timestamp advances only after a chunk's candidates are staged. |
| New Phase A template | `framework.green_memories.holistic_candidate_extraction` — extractive candidate list, salience bar, writing style, no store vocabulary (no IDs → nothing to fabricate). |
| Phase B template | Current `consolidated_memory_processing` reused with minor edits (receives one candidate instead of a raw snippet). |
| Staging | Small `candidate_staging` table keyed by batch; cleared on Phase B completion. |
| Config | `extraction_context_turns` → replaced by fit-based holistic/chunked logic (fallback read of the old key kept, per config-hygiene convention). |
| `group_extraction_turns()` | Skip set extended to `_orakle_agent_dossier_` (and structured for future markers). |
| Templates retired/simplified | The within-batch duplicate-prevention commentary in `consolidated_memory_processing` shrinks once candidates arrive pre-deduped; temporal/topic sibling expansion remains for cross-batch reconciliation. |

## 7. Risks and mitigations

1. **Over-extraction** (seen holistically, everything looks story-worthy) →
   explicit salience bar in the Phase A template; Phase B's `ignore` remains
   a second gate.
2. **Failure granularity inverts** (today a failed turn skips one turn; a
   failed Phase A call over a big chunk loses the chunk) → durable staging
   before timestamp advance; per-chunk retry; Phase B failures skip one
   candidate, not the batch.
3. **JSON list output fragility** (longer, more complex output than the
   current single-object decision) → strict schema in the template, per-item
   validation, mechanical rejection of malformed entries with logged counts.
4. **Source attribution regression** → candidates carry supporting turn refs;
   the framework merges source IDs mechanically, exactly as reinforcement
   does today.
5. **Cost regression for chatty batches is unlikely** — today every turn
   costs a full decision call *even for `ignore`*; two-phase costs one call
   per chunk + K consolidation calls, where K (real candidates) ≪ turn
   count. For single-turn batches the shape is near-identical.

## 8. Deliberately out of scope

- Changing retrieval, boosting, decay or the GREEN embedding network itself.
- Cross-session long-horizon synthesis (the profile summarizer's job).
- Any change to the anti-fabrication validator contracts — they transfer
  to Phase B as-is.
