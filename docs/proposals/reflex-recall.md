# Reflex Recall — ambient topic-profile layer

**Status:** Phase 1 implemented on `dev012` (2026-12): engine, gates,
single-flight, history-artifact injection, provider sanitization, config
schema, offline component tests (`scripts/test_topic_profile.py`).
Remaining: `citation_topic_boost` (phase 2), Polaris card surface
(phase 3), the evaluation plan below (the feature ships `enabled: false`
until benchmarked). Agreed deviations from the draft are recorded in the
"Deviations" section at the bottom.
**Related:** `docs/architecture/green-memories-consolidation.md`,
`docs/proposals/green-context-clusters.md`,
`docs/proposals/recall-retrieval-lexical-gap.md` (its golden-set harness
is the natural rig for this proposal's evaluation),
`docs/proposals/green-memory-benchmark.md`,
`ainara/framework/chat_manager.py` (trigger site + concurrency pattern),
`ainara/framework/deep_recall.py` (the pull sibling), 
`ainara/framework/green_memories.py` (the corpus this layer profiles).

## Motivation

The memory system currently has two retrieval layers at opposite ends of
the cost/depth spectrum:

1. **Per-turn embedding injection** (GREEN): cheap, automatic, pointwise
   — surfaces memories that *look like* the current turn. High
   precision, low breadth.
2. **Deep Recall** (`memory_deep_recall`): deliberative multi-turn
   investigation over GREEN memories **and raw chat logs**. Exhaustive,
   slow, and — critically — **user-visible latency**: it runs when the
   assistant decides context is insufficient, and the user waits for it.

There is no middle ground: nothing proactively gives the conversation a
*broad picture* of what the memory system holds about the subject under
discussion. The gap-filling instinct this creates (trigger the pull
skill, make the user wait) is exactly the cost Reflex Recall removes.

The trigger already exists and is already paid for: ChatManager
computes a session topic every turn in the background (per-turn
classifier + fused assistant-evaluated topic from the summary pass),
precisely to boost retrieval quality. The reactive label is a ready
query for the PROFILE itself — but not the right TRIGGER: it re-words
itself on every exchange, so triggering on it profiled the same
subject once per wording (2026-12-20 live session: ~91% of turns
triggered, 74% injected, ~8 profiles of one session theme under
different labels). The trigger signal is instead a deliberately slow
**big-picture topic** track — the stable subject the session revolves
about — and profiles fire only on its transitions.
This proposal spends all of it on a third layer: a **topic profile** —
a cited, synthesis-generated report of what the memory corpus holds
about the current subject, produced in the background and injected
into the conversation as a separate context section.

### The three-layer stack (the frame this proposal fixes)

| Layer | Horizon | Breadth | Latency |
|---|---|---|---|
| Context window (summary + recent turns) | right now | whatever is present | zero |
| **Reflex Recall** (this proposal) | the subject's **consolidated** history | broad | one composing window |
| Deep Recall (pull) | **everything**, incl. raw chat logs | exhaustive, deliberate | user-visible |

No layer needs to be exhaustive because the stack is. Gaps in one layer
are exactly what the next covers: very recent things are in context;
old-but-unconsolidated things are the pull skill's job. This is why the
Reflex engine may stay memories-only without weakening the whole.

**Name.** "Reflex Recall" is the working name for the layer (ambient,
subconscious, no user wait). It contrasts with the deliberate, conscious
Deep Recall pull.

## Design

### Engine: not a Deep Recall mode — a separate, lighter engine

Chat-log searching is where Deep Recall's expensive machinery earns its
keep: the multi-turn investigation loop, timeframe resolution, surrender
guards, second opinions, the lexical-gap full-store scans. None of it is
needed against GREEN memories — already-consolidated, semantically
indexed, topic-snapped artifacts. Over them a profile is:

> **one or two semantic retrievals (topic label, probe-expanded) → one
> synthesis pass.**

No investigation loop. Implementation: a new `TopicProfileEngine`
(alongside `DeepRecallEngine` in `framework/`), sharing only the
*contracts*, not the machinery:

- the memory-tier provider chain (GREEN's `_run_with_memory_llm`
  policy);
- the citation format (`[kind:id @ ts]`) and the mechanical
  anti-fabrication validator (synthesis citations ⊆ retrieved ids) —
  mandatory here too, because the citation-derived topic pinning below
  depends on citations existing;
- fail-to-silence on any failure (no report is better than a wrong
  one; the mechanical surfaces carry the turn regardless).

Deliberately **not** shared: surrender guards, second opinions,
timeframe goal lines — all pull-specific. A `profile=True` flag forked
through `DeepRecallEngine.run()` would drag all of that along.

### Sources: memories-only, hard for v1

The Reflex engine reads **GREEN memories only**. There is no `sources`
config option: implementing a chat-log source would mean importing
Deep Recall's expensive machinery (lexical-gap scans, multi-turn
search over raw logs) — exactly what this layer exists to avoid. Start
with the simpler approach; extend only if evidence demands it.

TODO(implementation): leave a code comment at the retrieval site noting
that chat-log sourcing was deliberately excluded from v1 and is
reconsidered only if the benchmark below shows the memories-only
profile is insufficient in practice.

Known consequence, accepted: GREEN memories are consolidation products
and *lag* the raw conversation. A brand-new topic's profile may be thin
at first and enrich as consolidation catches up. Not a bug — the stack
covers it (context window carries the recents) — but the evaluation
below must weight *established-subject* recall accordingly.

### Trigger: the big-picture track, fire on transition, gate at application

Two topic tracks with opposite freshness requirements, one per
consumer (revised after the 2026-12-20 live session — see Deviations
#10):

| Track | Cadence | Semantics | Consumer |
|---|---|---|---|
| Reactive session topic (existing) | per turn | "what is being discussed RIGHT NOW" | GREEN `topic_boost` |
| Big-picture topic (new) | turn-count gated (first compute + heartbeat) | "the stable subject this session is about" | Reflex trigger + staleness gate |

The reactive label keeps feeding GREEN untouched: its reactivity is
exactly right for retrieval boosting and exactly wrong for triggering
profiles. The big-picture tracker (ChatManager) computes a stable
subject label from the summary + recent window; the engine's
`trigger_on_transition` fires only when the new label is dissimilar
(embedding similarity below `transition.min_similarity`) from the
current big-picture topic — one profile per subject by construction,
with the artifact dedupe demoted to a backstop. Timing follows the
computation-time argument: the label is computed during the user's
composing window and applied at the start of the next turn, so the
report is typically ready within a turn or two of the transition. The
apply-time check is not the trigger — it is only the staleness gate
for reports that land late.

Gating chain, cheapest checks first:

1. Label is a real topic (not `none` — the big-picture tracker
   abstains on small talk / no stable subject, same as the reactive
   classifier).
2. **Transition gate**: embedding similarity of the new label against
   the current big-picture topic. Similar = same subject still live →
   no trigger. First computation is always a transition.
3. **Similarity dedupe (backstop)**: LLM labels drift in wording.
   Test "is this subject already profiled this session?" with
   embedding similarity against the set of already-investigated
   subjects (reuse the `get_topics_similar_to_label` machinery) —
   never string equality.
4. **Embedding probe**: one semantic retrieval probe against GREEN with
   the topic label. Top-k similarity below threshold → no history to
   profile → skip. Nearly free.
5. Submit to a dedicated single-flight executor.

The heartbeat recompute (every `heartbeat_turns`) means a mid-session
pivot is detected within at most one heartbeat window — acceptable
latency for an ambient layer whose subject is, by definition, already
live for several turns.

### Concurrency contract

The same shape as the summary/topic background tasks, with one
addition:

- **Single-flight per subject**: one in-flight profile at a time (a
  dedicated executor, mirroring `summary_executor`/`topic_executor`).
  A new trigger while one runs coalesces into a pending slot (picked up
  when the current run finishes) or is dropped — never queued.
- **Pending slot + atomic apply at turn start**: reuse the
  `new_session_topic` pattern (`session_topic_lock`, applied at the
  start of the next turn alongside the summary).
- **Stale-on-arrival, decided at apply time**: when the report lands,
  a *mechanical* check (embedding similarity, no extra LLM) between the
  report's subject and the *current big-picture topic*. Above
  threshold → inject at next turn start, stamped with its topic.
  Below → drop silently. No big-picture topic counts as stale.
- **No cancellation** of in-flight runs — LiteLLM calls are not cheaply
  cancellable, users circle back, and the apply-time gate already
  decides. Let it land; the gate decides.
- **Fail to silence**: a dropped or failed profile never surfaces as
  speech; the injection layer is mechanical context, so silence is the
  natural failure mode.

### Persistence: in-context artifact, never a corpus entry (revised)

The profile is injected as a **`reflex_profile` artifact entry in
`chat_history`** (own role + `[Reflex profile: <subject>]` header).
This replaced the draft's "session-scoped cache + rebuilt injection
section" design: the history entry *is* the session state, and it is
better on every axis the draft cared about —

- **Visibility**: the entry is part of the conversation, so a UI surface
  (NDJSON `reflex_profile` event + Polaris card) attaches naturally
  instead of needing a separate shadow-copy mechanism.
- **Summary folding**: the artifact flows through the ordinary trimming
  buffer, so manual `/compact` folds it into the summary pass
  automatically — no summarizer change needed (the draft's "one
  mechanical input note").
- **Never persisted**: `chat_memory.add_entry()` is called explicitly
  per user/assistant record, so the artifact is structurally absent
  from every corpus. "In context, absent from corpora" holds by
  construction, and the echo-chamber back door stays shut.

The LLM backends sanitize the role at call time (`reflex_profile` →
`user`, content wrapped in `<system_hint>` tags — the mechanical-context
markup the system prompt already teaches — following the
`strip_command_trace_records` precedent). The `user` mapping is
provider-broad: strict local chat templates can reject a
mid-conversation `system` message, while user-role context injections
are the established channel (function results, Anthropic tool results).

The draft's **report-text cache is dropped entirely**: when trimming
removes the artifact, the background is genuinely missing from context
and the corpus may have consolidated since — re-profiling from scratch
is the correct (and accepted) response, so there is nothing to cache.
The draft's future "cached profile + reference" idea for auto-shrink
remains a note for that design, not a mechanism here.

### Retrieval integration: query-side only, never corpus-side

The report should *influence* retrieval through mechanical,
already-paid-for signals:

**(a) Citation-derived topic pinning — mandatory.** The digest's
citations name exactly which stored entries the investigation decided
matter. Extract their topic labels and pin them into the
`session_topic_hits` boost set for the lifetime of the report's
relevance. Stronger than today's `topic_boost` (which guesses by
mapping the session-topic label to stored labels via similarity), and
free — the citations are already there. Toggle:
`memory.injection.topic_profile.citation_topic_boost`.

**(b) Pseudo-relevance feedback on the query side — optional.** Classic
IR technique (RM3-shaped): while the staleness gate says the topic is
live, the next turns' contextual retrieval blends the topic label with
a vector of the report. Query-side amplification is safe; corpus-side
is contamination. Weighted blend, never replacement — the report
represents the topic's *past*, so per-turn embedding retrieval keeps
running independently regardless.

**(c) Consolidation feeding — out of scope.** Tempting (the report is a
beautiful episode summary), but it is LLM-authored rather than
extraction-authored, and it would change what later investigations
find. GREEN consolidation (Phase A) owns episode formation. If ever
pursued: separate, separately-benchmarked decision.

### Lifecycle across compaction (v1: out of scope)

Compaction is manual today, so the user knowingly shrinks the context
window into a summary — and with the history-artifact placement below,
the profile folds into that summary automatically through the ordinary
trimming buffer. No special machinery ships in v1.

What remains true and worth keeping for the future auto-shrink design:
profiles are **regenerable derived data** — messages, once compacted,
are irrecoverable without a pull; a profile can be re-derived from GREEN
at any time for the cost of one trigger. Compaction at a topic change
destroys session detail for the outgoing subject; the Reflex layer
restores consolidated background for the incoming one, making
 topic-change compaction *safer* with this layer than without it.
(Converse, speculative: if the embedding probe finds no memory history
for a subject, compaction of its exchanges is less safe to automate —
little could be re-derived later without a pull.)

Forward note for auto-shrink (not this proposal's scope): instead of
dropping compacted profiles outright, a later iteration could cache them
and leave a reference, turning subject re-entry into instant
re-injection instead of a mid-flight re-profile or pull. The mechanism
belongs to the auto-shrink design when it matures; Reflex Recall's own
contracts (staleness gate, regenerability) are the substrate it would
build on.

### Relationship with Deep Recall: conditional, not suppressive

An earlier draft of this design had an absolute rule — "no pull when a
reflex report covers the subject". Wrong, for the same reason the
existing pull contract is right: Deep Recall's matcher and semantic
contract already say *"recall proactively when the per-turn contextual
memories are insufficient"*. That is already a conditional rule. A
reflex report in context is new information the assistant weighs when
evaluating "insufficient" — nothing more, nothing less.

So: **no hard suppression rule, in the matcher or in the engine.** The
pull remains fully warranted when the report is thin, when raw
chat-log detail or timeframe resolution is needed, or when the user
explicitly asks. The semantic contract may at most gain an honest line
of the "what is deliberately NOT guaranteed" kind: a reflex profile may
already be present as background context and is not a substitute for
deliberate recall. The expected effect is economic, not contractual:
the assistant has less *reason* to pull (the full-picture card
satisfies the gap-filling instinct), so pull frequency should drop —
observed, not enforced. Pull-frequency reduction is an evaluation
metric, not a design mechanism.

### The advisory-context contract

Deep Recall's strict interpretation contract (never invent past events,
gaps stay gaps, citations never spoken) exists because its output may
be *spoken as an answer* to an explicit user request. Reflex Recall's
output is **advisory context, never speech** — the main model weighs it
against everything else in the window. A hedged line ("the record is
unclear whether…") costs nothing as context and would be unacceptable
as an answer. The looser standard is legitimate precisely because the
consumer differs — the profile gets its own synthesis template, not
`framework.deep_recall.interpretation`.

The widening also runs the opposite direction from Deep Recall's
filtering: the profile **admits more candidates** into synthesis (lower
similarity threshold than per-turn injection uses) because it
synthesizes an arc, not picks facts. Loose here, strict there — the
standards are complementary: per-turn injection remains the
precision-critical layer, which is what makes the second stage below
possible.

### Report shape and budget

- Cap: `memory.injection.topic_profile.report_max_chars` (digests can
  be long; condense on the memory-tier LLM if over budget — the
  `[kind:id @ ts]` citations survive any condensing; they are the
  mechanical anti-fabrication trail and cost few tokens).
- Surface: separate injection section with its own header (different
  provenance, different trust from per-turn memories), stamped with the
  subject.

## Configuration

Under `memory.injection.topic_profile.*`, following the
`session_topic` precedent:

- `enabled` (default flipped to `true` after live-session validation
  on 2026-12-20 — see Deviations #8; threshold tuning stays
  benchmark-gated)
- `transition.min_similarity` — the transition gate vs. the current
  big-picture topic
- `big_picture.first_compute_turns` / `big_picture.heartbeat_turns` —
  big-picture track cadence
- `probe.min_similarity` — the embedding-probe gate
- `dedupe.min_similarity` — subject dedupe vs. already-profiled set
- `report_max_chars`
- `citation_topic_boost` (default `true`)
- optional `query_expansion` (mechanism (b), default `false`)

## Evaluation

Before enabling in default config; using the recall golden-set harness
(`docs/proposals/recall-retrieval-lexical-gap.md`) and the
green-memory-benchmark rig:

1. Profile quality on **established subjects** (weighting consolidated
   history, not just-recalled exchanges — the context window owns
   those).
2. Pull-frequency delta: does the reflex layer *reduce* `memory_deep_recall`
   selections in replayed sessions? (Economic goal, observed.)
3. Latency: profile turnaround fits inside the composing window
   (soft deadline; a late report degrades gracefully through the
   pending-slot pattern to the *following* turn).
4. `citation_topic_boost` measured in isolation via its toggle.

**Second stage, only after (1)–(4):** with a profile present, the
per-turn injection threshold can tighten (the profile covers the arc;
per-turn memories need only carry what the report does not). Measured
against the benchmark, never tuned by feel.

## Non-goals

- No persisting of profiles into any corpus (permanent).
- No chat-log sourcing in v1 (see Sources; benchmark-gated extension).
- No suppression rule against the Deep Recall skill (conditional
  relationship, contract unchanged).
- No consolidation consumption of profiles (explicitly out of scope).
- No user-facing CLI; configuration surfaces through the wizard per
  Polaris conventions when the feature leaves draft status.

## Deviations agreed in the implementation discussion (2026-12)

1. **Artifact placement** (revised Persistence section above): history
   entry instead of a rebuilt injection section; the report-text cache
   and the "cache survives compaction" clause are dropped.
2. **Dedupe is derivable, not stored**: gate 2 scans the conversation
   history for reflex artifacts and similarity-tests their subjects —
   zero registry state in the engine. A subject becomes **re-eligible
   for profiling once its report has been trimmed out of context**
   (background genuinely missing; corpus may have consolidated since).
   This relaxes the draft's strict "never twice per session" rule.
3. **Explicit `staleness.min_similarity` config key** — the draft listed
   probe and dedupe thresholds but left the apply-time gate's threshold
   unspecified; "still the same subject" is not the same question as
   "worth profiling", so it gets its own key.
4. **Probe implemented as topic-vocabulary similarity**
   (`get_topics_similar_to_label` with `probe.min_similarity`) plus the
   content retrieval that synthesis needs anyway — memories are
   topic-snapped, so a label that maps to no stored topic means no
   consolidated history. No separate probe call exists.
5. **Citation contract extracted** to `framework/citations.py` (syntax,
   handle iteration, registry/validator); Deep Recall delegates to it.
   The Reflex validator is *stricter* than the draft implied: a report
   citing nothing fails the contract (topic pinning depends on
   citations existing).
6. **Compaction lifecycle out of scope for v1** (revised section above);
   the manual-`/compact` pass does not itself trigger profiling — it
   feeds the reactive session topic only. The big-picture heartbeat
   covers compaction-caused background gaps.
7. **Wire format**: the artifact sanitizes to a `user`-role message
   wrapped in `<system_hint>` tags (not `system`), for blanket
   compatibility with strict local chat templates; the wrapper is
   applied at prompt-build time only (stored text stays clean), and the
   chat-memory guarantee is structural — no `chat_memory.add_entry`
   call site can ever receive the artifact (asserted by
   `scripts/test_topic_profile.py`).
8. **Default enabled before the formal benchmark** (owner decision after
   the 2026-12-20 live session): the safety case rests on the design's
   fail-to-silence structure, not on benchmark numbers — no user-visible
   latency (1.6–2.1s turnaround observed), the anti-fabrication gate
   rejected a fabricated report in production and the provider chain
   recovered, dedupe skipped the repeat trigger, zero Deep Recall pulls
   in-session. The formal benchmark still gates the threshold tuning
   (dedupe 0.75 / probe 0.3 / staleness 0.5) and the second stage
   (tightened per-turn injection).
9. **Budget measured post-expansion**: `report_max_chars` bounds the
   INJECTED text — handle→real-id citation expansion inflates the draft
   (observed live: 4521 chars injected against a 4000 budget), so the
   condense pass targets the measured inflation ratio and a validated
   report is never dropped for residual overshoot (advisory context is
   not a wrong claim).
10. **Big-picture trigger track** (2026-12-20, after a full day of
    live use): triggering on the reactive session-topic label fired on
    ~91% of turns and injected on ~74% — the same session theme got
    profiled ~8 times under different label wordings, because LLM
    label drift sits well below the 0.75 dedupe threshold. The label
    the reactive classifier produces is, by its own template,
    "RIGHT NOW"-semantics — the correct signal for GREEN's topic
    boost, the wrong one for a per-subject profile layer. The trigger
    now runs on a dedicated slow **big-picture topic** track (stable
    subject, turn-count gated: first compute after
    `big_picture.first_compute_turns`, recompute every
    `big_picture.heartbeat_turns`), and the engine fires only on
    transitions (`transition.min_similarity` vs. the current
    big-picture topic). Same-theme re-wordings no longer reach the
    gates; the artifact dedupe is a backstop, not the primary gate.
    The staleness gate compares against the big-picture topic too
    (the reactive comparison made it vacuous: 0 stale drops in a full
    day). GREEN's ranking is untouched. Expected effect: injection
    rate from ~74% of turns to single digits — measured in the next
    live session before any threshold tuning.
11. **Context hygiene: relevance floor (gate 3c) + adaptive artifact cap**
    (2026-12-21, after live-session analysis of 2026-12-21 13:23–15:29):
    two gaps surfaced. (a) A subject the corpus cannot cover
    (`Suspensión de cuenta de GitHub`) passed the vocabulary probe on a
    weak topical neighbor (`Git Centralization View`), and retrieval —
    whose similarity is relative, so it almost never returns zero hits —
    handed 20 tangential memories to synthesis, which compiled a hollow
    "we know nothing about this" report into the context window. Gate 3c
    (`content_relevance.min_similarity` 0.35 / `min_hits` 3) now drops
    candidates whose consolidated topic embeds below the floor against
    the subject label and skips the run below `min_hits` — the corpus
    cannot cover the subject, so there is nothing to report (fail to
    silence). Fails open without an embedding model. (b) In-history
    artifacts had no cap: every new subject appended a 2–4 KB report and
    only history trimming bounded them. An adaptive artifact cap
    (`artifacts.max`, 0 = adaptive) mirrors GREEN's context-window
    tiers — 1 for ≤8k windows, 2 for ≤32k, 3 above; at cap the least
    relevant in-history artifact (subject drift vs the current
    big-picture topic, `plan_artifact_evictions`) is evicted to make
    room, and its subject becomes re-profileable by the derived-dedupe
    design. Decision is engine-side and pure; ChatManager applies the
    history removal. Offline tests in `scripts/test_topic_profile.py`.
