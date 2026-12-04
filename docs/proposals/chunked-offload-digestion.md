# Chunked offload digestion (map-reduce over the paging ladder)

**Status**: draft
**Created**: 2026-12-04
**Related**: `docs/architecture/orakle-routing.md` (paging contract &
strategy ladder), issue #26 (size-ceiling router / offload digestion),
issue #37 (window-derived triggers, C2 feasibility)

## Motivation

The routing ladder implemented in `_maybe_assemble_paged_result` has
three honest at-once strategies: inline (interpretation budget), whole-
payload offload digest (digestion input capacity), and — for payloads
beyond both — **no assembly**, with the conversation paging manually
via the trace facts. That last rung is the gap: a 2MB contract is
perfectly analyzable, but no single model call can read it at once
under the C2 bound, so the framework currently answers with the
oversized-result guidance event and the user pages by hand.

Chunked digestion closes the rung: the same skill-less comprehension
agent that digests one payload can digest a sequence of slices, with a
combine pass over the per-slice digests. Every individual model call
stays within the C2 bound; arbitrarily large paged payloads become
processable; cost stays mechanical and estimable.

## Design sketch

### Slicing

The assembled payload (or the first slice's paging contract, when the
payload was never assembled because it exceeds every cap) is split
into chunks of `_digestion_capacity_bytes()` minus a goal/prompt
overhead reserve. Slicing is mechanical: chunk boundaries snap to the
payload's own line boundaries where available (paged payloads carry
`content` lines), so no line is ever split mid-way.

### Per-chunk digestion

Each chunk runs through the existing `_spawn_offload_digest` machinery
unchanged: same blueprint (skill-less, injection-safe), same output
bound (C4), same concurrency-1 lock, same kill-on-complete envelope.
One change: the digest CACHE (issue #26 P1.5) keys per chunk instead
of per whole payload, so re-analyses of the same file reuse the paid-
for slice digests.

### Combine pass

The per-chunk digests are concatenated and run through the generic
interpretation pass (they are DATA, exactly like a single digest or a
skill result — never spoken as-is). The combine input is bounded by
construction: N chunks × C4 output bound; if that exceeds the
interpretation budget, the N-1…N oldest/most-overlapping chunk digests
are themselves summarized in one extra agent pass first (bounded
recursion, depth 1 — deeper is a smell, not a strategy).

### Consent & spend

The consent card is issued ONCE for the whole plan, before the first
chunk: the mechanical estimate line becomes
`About {t} tokens to read · up to {c} model calls` with c = chunk
count + optional combine pass. Metered providers follow the existing
`orakle.offload.spend_policy` (ask | allow | deny); a deny or cancel
after K completed chunks keeps the K digests cached — a later approval
resumes at chunk K+1 instead of re-paying.

### Failure semantics

A failed chunk aborts the run honestly: the payload is NOT partially
presented as analyzed. Completed chunk digests stay cached; guidance
carries the mechanical fact ("analysis stopped at chunk K of N;
retrying resumes from there").

### Where it plugs in

- The ladder in `_maybe_assemble_paged_result` gains a fourth target:
  `est_full > digestion_cap` and `enable_agent_spawn` → mark the
  result for chunked digestion instead of returning the single slice.
- The size-ceiling router dispatches marked results to a
  `_spawn_chunked_digest` wrapper around `_spawn_offload_digest`.
- No skill changes, no new config keys in v1 (chunk size derives from
  C2; policy from the existing spend keys).

## Non-goals

- Agent-tier investigation (Deep Recall style) remains the separate,
  interactive route for "investigate" queries; chunked digestion is
  for "analyze this whole thing" payloads.
- Parallel chunk digestion: v1 is sequential (concurrency-1 lock is
  load-bearing for spend bounding).
