# Proposal: GREEN Memories — Processing-Loss Self-Healing (deferred consolidation)

**Status:** Draft — design agreed 2026-12, implementation deferred until the
timestamp-first pipeline has been observed in daily use
**Related:** `docs/architecture/green-memories-consolidation.md` (canonical
design of the implemented two-phase pipeline),
`docs/proposals/green-supersession-sweep.md` (reuses this proposal's queue,
budget and fail-forward doctrine for past/wrong supersession sweeps)

> **Recall note:** the original proposal
> `green-memories-two-phase-consolidation.md` was folded into
> `docs/architecture/green-memories-consolidation.md` and deleted per
> proposal hygiene when the two-phase pipeline landed (commits `e90ae514`,
> `7d4b3c48`, `681fc1b4`, `d1fb9b05` — git history remembers the full text).
> This proposal builds on that implemented state: the processing-health
> ledger, the timestamp-first durability doctrine and the observability
> logging added for the observation period.

## 1. Motivation

The pipeline's durability doctrine is *skip forward, never block*: any
processing failure (provider outage, malformed output, crash) consumes the
affected chunk/candidate and records a loss event in the processing-health
ledger. Committed memories are never corrupted, the pipeline never stalls —
but the skipped consolidation work is currently gone for good.

A loss, however, is **not damaged data**: the conversation turns still exist
intact in the chat history — only the *processing* was skipped. Healing
therefore does not restore data; it re-runs the same mechanical pipeline
over a recorded gap. The user-visible outcome of a healed loss is simply
that the memory shows up slightly later. Nothing else changes.

## 2. Loss taxonomy and healing safety

| Loss event | Recorded payload | Healing operation | Duplicate risk |
|---|---|---|---|
| Phase A chunk failure (all providers) | turn range `[from_ts, to_ts]` | re-run Phase A + Phase B over the range | **None by construction** — nothing was ever written from those turns |
| Phase B candidate failure (all providers) | the candidate payload (text, refs, is_correction, topic_hint) | re-run Phase B on that candidate only | **None by construction** — the candidate never landed |
| Interrupted run (crash/kill) | unknown state of the interrupted chunk | — | **Overlap with pre-crash work** — Phase A may have half-succeeded; only the dedup layer would absorb it |

The first two types are precisely recordable and provably duplicate-free to
heal. The third is the only one without a clean guarantee.

## 3. Design

### Healing rides the normal run — no new background process

The existing scheduled consolidation run gets a small **prefix**:
`_heal_pending_losses(bounded)` → then the normal new-messages pipeline.
No dedicated thread, service or scheduler: a separate process would add
exactly the kind of moving part this pipeline was just simplified to
remove. Healing failure carries the identical fail-forward semantics — the
event stays pending (attempts incremented), the run moves on to new
messages, nothing blocks.

### Structured pending-loss events

The ledger grows from aggregate keys to:

- `pending_losses` — JSON list (metadata key, **capped ~20**; overflow =
  forced give-up of the oldest) of
  `{id, type: "phase_a_range"|"phase_b_candidate", payload, attempts, first_seen_at, last_error_at}`.
- Existing aggregates (`loss_events`, `last_loss_at`, `last_loss_reason`)
  stay as-is for simple surfacing via `get_processing_health()`.
- `given_up_losses` counter.

Both failure sites record precisely: the Phase A failure path writes the
turn range (it knows the pre-advance timestamp and the chunk end); the
Phase B failure path writes the candidate payload.

### Bounds (decided)

- **Attempts cap: 2 per event.** A deterministically-failing event (poison
  content) gives up after the second attempt, is counted in
  `given_up_losses`, logged with the `[GREEN]` tag, and stops consuming
  healing budget — poison-pill protection, same doctrine as the main
  pipeline.
- **Per-run healing budget: 1–2 events, oldest first.** Healing never
  dominates a run; fresh-message processing always happens.

### Duplicate-free scope (v1)

v1 heals types 1 and 2 only. Interrupted-run (crash) gaps stay **log-only**:
they are the rarest, and healing them would rely on dedup absorption of
unknown pre-crash state — uncomfortably close to the worst-case fear
(duplicated processed memories) that drove the pipeline's current shape.
If observation shows crash gaps matter, upgrading them later is a small,
isolated step (record the interrupted chunk's range at timestamp-advance
time; heal only when the consumed-timestamp check proves the gap was fully
consumed).

### Ordering note

Healing runs BEFORE the new-messages pipeline and before the profile
summary is generated for the main pass, so healed memories join the store
first; the standing-context caveat (profile synthesized once per run) is
unchanged — standing context, not a feedback loop.

## 4. Product policy: losses never surface in conversation

This application is a natural conversational experience; technical issues
are solved by the system or quietly logged — **never surfaced to demand
technical feedback from users**. The ledger is therefore a quiet,
developer/support-facing observability surface:

- `[GREEN]` log trail (grep-able) — already in place.
- `get_processing_health()` — host/support diagnostics tier, same class as
  the log tag; no chat message, no notification, no feedback prompt.
- With self-healing in place, most losses become invisible-by-outcome.

If something ever needs to be visible at all, the only doctrine-compatible
place is a passive mechanical indicator in a diagnostics panel
(settings/wizard tier) — never the conversation.

## 5. Later / out of scope

- Manual recovery commands (e.g. "re-consolidate range X–Y" by rewinding
  the timestamp) — the ledger keys are the foundation.
- PyBridge endpoint + Polaris diagnostics panel for
  `get_processing_health()`.
- Crash-gap healing (see §3, duplicate-free scope).
