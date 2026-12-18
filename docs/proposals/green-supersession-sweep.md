# Proposal: GREEN Memories — Supersession Sweep (strict past/wrong treatment)

**Status:** Draft — opened 2026-12-18 after live-store case studies; design
agreed in discussion, implementation not yet scheduled
**Related:** `docs/architecture/green-memories-consolidation.md` (canonical
two-phase pipeline design), `docs/proposals/green-memories-self-healing.md`
(queue/budget doctrine the sweep reuses),
`docs/proposals/recall-retrieval-lexical-gap.md` (complementary retrieval fix,
separately tracked), `ainara/framework/green_memories.py`

## 1. Motivation

GREEN's profile-building loop works: decay/reinforcement builds a good dynamic
user profile, which was the system's intended purpose. The weak link is the
**treatment of superseded facts**: the `past`/`wrong` machinery exists and the
Phase B LLM can enumerate `past_memory_ids`, but in practice stale state keeps
surfacing because supersession is *retrieval-bounded* and *enumeration is
voluntary*. Two live-store case studies (2026-12-18 inspection of
`~/.local/state/ainara/chat_memory.db`, 2,961 current memories) quantify this.

### Case study A: the age cluster

| id (short) | topic | status | relevance | last_updated | claim |
|---|---|---|---|---|---|
| `405cf6e4` | Age and Vision Health | **current** | 0.023 | 2025-11-11 | "is **47** years old **and** vision changes…" |
| `7e51da16` | Family and Sleep Management | current | — | 2026-10-10 | "**Rubén, 48**, … sleep apnea" |
| `561d7476` | Personal Details | current | 0.47 | 2026-10-15 | "born 6 Feb 1978 (**age 48**)… address, phone" |
| `843b9121` | Family | current | 2.199 | 2026-12-09 | "born 6 Feb 1978, is **48** years old, lives…" |

The 47-memory stayed `current` for 13 months. Note it is a **compound
memory**: the stale volatile fact (age) is welded to durable content (vision
health) — pure past-marking can never fix it, since the vision observation is
still true. The identity block (name, birthdate, age, address, phone) is
re-minted across four memories under four different topics. Incidentally the
duplication enlarges PII surface.

### Case study B: the token-migration decision cluster

The Solana→Arbitrum migration decision reversed twice (ticker: NXMK → HAZI →
BIZI → all discarded, $AINARA stays) and only fragments of each reversal were
recorded. At inspection time, **~14 `current` memories still asserted the dead
plan** (incl. the single highest-relevance memory in the cluster, `f39773fe`,
"migrating to Arbitrum and rebranding as NXMK", relevance 8.95) against **3
cancellation memories** (best: `134dbb6b`, relevance 3.69). Aggregate
relevance: stale plan ≈ 25 vs correction ≈ 5.5 — in any similarity-neutral
ranking the superseded world dominates ~4:1, which is exactly the observed
assistant behavior (repeatedly suggesting the cancelled migration).

### Retrieval replay (the decisive measurement)

Phase B retrieval was replayed mechanically against the live Chroma
collection (3,301 docs) with the Dec-13 correction text as the candidate
query, top-60 window (Phase B's most generous setting):

- **12 of 14 stale plan memories were NOT in the top 60** — invisible to the
  Phase B LLM by construction. The 8.95-relevance mega-plan sat at rank 60/60.
- The *other cancellation statements* clustered at the top (ranks 1–8).

Lesson: **negation polarity scatters the supersession target set** —
"X is cancelled" is embedding-near other cancellation statements and
embedding-far from the plan assertions that need superseding. Marking
`past_memory_ids` cannot sweep memories the model never sees; no model
discipline fixes that.

### Compounding factor: relevance inversion

Superseded memories accumulate relevance while their claim is alive (every
planning conversation reinforces them); the correcting memory enters at
baseline. Truth is born weaker than what it corrects, and decay takes months
to reverse the ranking.

## 2. Doctrine anchors

- **Facts are framework-computed; the model words the truth.** Supersession
  *coverage* must be a mechanical guarantee, not model discipline.
- **Anti-fabrication pattern**: mechanical detection, model judgment on a
  fully visible set. Citations already obey a mechanical completeness
  contract (digest ⊆ returned ids); transitions have no symmetric contract —
  the sweep provides one.
- **Fail-forward, never block** (self-healing proposal): bounded queues,
  attempts caps, per-run budgets, `[GREEN]` log trail. The sweep reuses that
  machinery — no new process, no new scheduler.
- **Nothing is deleted**: `past` is reversible, `wrong` keeps text, rewrites
  are logged. A wrong sweep verdict is recoverable; a stale fact resurfacing
  for months is not.

## 3. Design

### Trigger: status transitions only

Sweep events are recorded when a consolidation decision *changes* stored
state: non-empty `past_memory_ids`, a `retract` action, or (v1 special case)
the mechanical attribute ledger detecting a value conflict (§4). Reinforces
and plain creates never trigger sweeps; transitions are rare, so the queue
stays small.

### Phase 1 — mechanical, exhaustive candidate generation

On a sweep event, the framework mechanically collects candidates over the
**whole store** (not top-N): embed the seed memory, extract its rare lexical
anchors (capitalized names, tickers, non-stopword terms), then union:

- full-store cosine similarity above a threshold (one vector compare against
  all stored embeddings — trivially cheap at this scale),
- literal anchor-term match,
- same-topic membership.

Ranked shortlist, capped (~25) by anchor-overlap; remainder stays queued.
**Nothing escapes consideration** — this is the guarantee top-N retrieval
could never give.

### Phase 2 — batched judgment over the visible shortlist

One batched LLM call per run, with the reversal reason in view, emitting one
of three verdicts per candidate:

- **supersede** — the candidate asserts the dead state as present-tense fact →
  transition to `past`.
- **rewrite** — the candidate is compound: durable content plus a dead claim →
  keep it, mechanically apply an LLM-proposed rewrite that sheds the dead
  clause ("is 47 years old and vision changes" → "experiencing initial vision
  changes…"). This is the compound-memory cure that pure past-marking can
  never deliver, and the reason "partially superseded" must exist as a
  verdict.
- **unaffected** — merely references the subject (Kleros-on-Arbitrum facts,
  bridge evaluations, USDC holdings after a migration cancellation) → leave
  untouched. **Over-supersession is the primary risk**: a naive
  "past-mark everything related" sweep destroys true facts; the three-verdict
  judgment is what prevents it.

### Phase 3 — mechanical application

Framework-owned writes only: status transitions, text rewrites, and the
**relevance-inheritance rule** — the correcting memory absorbs the
accumulated relevance of everything the sweep supersedes (bounded, e.g. capped
transfer), so truth never stays out-ranked by what it replaced. Every
sweep-attributed change is logged with the triggering seed id.

### Orchestration: rides the self-healing prefix, no new moving parts

Sweep events queue in the processing-health metadata ledger alongside
`pending_losses`: `{id, seed_id, reason, attempts, first_seen_at}`. The
scheduled consolidation run's `_heal_pending_losses` prefix processes them
under the bounds already agreed there — per-run budget (1–2 sweep events,
oldest first), attempts cap 2 with a `given_up` counter, fail-forward, then
the normal new-messages pipeline. Sweep-produced transitions are marked
sweep-attributed and **do not spawn new sweep events** (recursion guard —
prevents cancelled-plan cascades). Identical seeds deduplicate.

### Bootstrap: one-time heal of the existing store

An idempotent full-store pass (same pattern as the
`_consolidate_topic_vocabulary` migration — metadata flag) seeds sweep events
from the *existing* supersession memories (e.g. the three token-cluster
cancellations), letting the normal sweep queue clean the live clusters.

## 4. v1 mechanical special case: the attribute ledger

Age/birthdate is regex-trivial and demonstrates the mechanism end-to-end with
zero semantic risk: a closed-set extractor ("age NN", "NN years old", "born …
YYYY", "Name, NN", "tengo NN años") maintains `key → {value, memory_id, ts}`
in metadata. On a write with a differing value for a known key, the framework
records a sweep event seeded by the conflict; for the derived-value form
(age), the rewrite verdict mechanically replaces the derived value with the
stable anchor ("is 47" → "born February 1978"), leaving durable content
intact. Other volatile identity attributes (residence, employer, relationship
status) join the closed set later; anything not mechanically extractable waits
for the general sweep.

## 5. Product policy: sweeps never surface in conversation

Same doctrine as the self-healing proposal: sweep activity is a quiet,
developer/support-facing surface (`[GREEN]` logs, `get_processing_health()`
extension). The user-visible outcome of a healthy sweep is simply that the
assistant stops suggesting cancelled things. No chat message, no feedback
prompt; diagnostics-panel surfacing only, if ever.

## 6. Scope and non-goals

- **Complementary, separately tracked**: the hybrid literal OR-union retrieval
  route (`recall-retrieval-lexical-gap.md` §B) fixes per-turn injection
  ranking and improves Deep Recall; it does not provide a supersession
  completeness contract and is not a dependency of the sweep (the sweep's
  full-store scan makes it retrieval-independent by design). Implementing §B
  remains worthwhile for the injection layer.
- **Rolling registers** for agenda/snapshot-class memories ("Pending tasks:
  …" minted daily under event-topics like "Today's agenda") are a separate
  small fix: singleton register with stable id, mechanically overwritten.
  Mentioned here only as the third identified spread mechanism; not in scope.
- No cascade of judgment: the sweep judges only candidates of the seed's
  event; it never re-opens unrelated decisions.
- No deletion ever; no automatic un-marking either (reversal of an erroneous
  sweep verdict is manual, via existing memory-edit surfaces).

## 7. Success criteria

- Token cluster: after bootstrap sweep, zero `current` memories assert the
  Arbitrum migration or an alternative ticker; `134dbb6b` (the authoritative
  state) holds the cluster's top relevance. Verifiable by the SQL inspection
  used for the case studies.
- Age cluster: no `current` memory states a derived age; the anchor (born
  1978) appears once, canonical.
- Reversal behavior: a recorded decision reversal followed by conversation no
  longer surfaces the dead plan in per-turn injection within one scheduled
  run.
- Over-supersession guard: memories that merely reference the swept subject
  (Kleros-on-Arbitrum class) remain `current` after the sweep.

## 8. Later / out of scope

- Extending the attribute ledger beyond the closed identity set via LLM
  proposed keys.
- Mechanical decision-key registration at write time (canonical decision
  topics as ledger index) — the seeded sweep makes it optional; revisit if
  shortlists grow.
- Rolling registers (§6) as their own change.
