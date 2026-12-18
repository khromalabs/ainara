# Proposal: GREEN memory grounds & supersession sweep (topic → ground)

**Status:** Draft v3 — opened 2026-12-18 after live-store case studies;
redesigned the same day in discussion. v1 sketched a search-based Phase 1
(full-store anchor/similarity union per sweep event); v2 replaces it with
**memory grounds**: the existing topic layer, restored to its original
intent (a registry-backed common ground per memory) and promoted to the
completeness mechanism for supersession. The sweep traverses grounds; it
never searches. v3 (2026-12-19): registry starts derived (no new persistent
structures); grounds are WIDE inclusive concepts with a no-abstain minting
contract; width-vs-sweep-cost trade-off recorded. **IMPLEMENTED
2026-12-19/20** (wide-ground minting contract, grounds bootstrap, sweep
queue/traversal/judgment/application, seeding script): the durable design
has been folded into `docs/architecture/green-memories-consolidation.md`
(wide grounds + supersession sweep sections), which is now the canonical
reference. This proposal remains only for the unimplemented remainder:
the mechanical attribute ledger (§5 v1 special case) and running the
seeding pass on the live store.
Measurement note: when the sweep lands, its before/after effect should be
gated by the memory benchmark
(`docs/proposals/green-memory-benchmark.md`, `update` question type).

**Related:** `docs/architecture/green-memories-consolidation.md` (canonical
two-phase pipeline design; Phase A already receives `topic_hint` — the
registry-lookup contract below strengthens that existing input),
`docs/proposals/green-memories-self-healing.md` (queue/budget doctrine the
sweep reuses),
`docs/proposals/recall-retrieval-lexical-gap.md` (complementary retrieval
fix, separately tracked; its Stage-B machinery feeds the ground bootstrap,
see §6), `ainara/framework/green_memories.py`,
`scripts/evaluation/sweep_candidate_simulator.py` (evidence harness;
its golden classification holds personal data and lives in the private
`ainara-private-datasets` repo)

## 1. Motivation

GREEN's profile-building loop works: decay/reinforcement builds a good dynamic
user profile, which was the system's intended purpose. The weak link is the
**treatment of superseded facts**: the `past`/`wrong` machinery exists and the
Phase B LLM can enumerate `past_memory_ids`, but in practice stale state keeps
surfacing because supersession is *retrieval-bounded* and *enumeration is
voluntary*. The consequence: the assistant keeps bringing previously-corrected
events into conversation as pending/current — which defeats the memory system.
Two live-store case studies (2026-12-18 inspection of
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
re-minted across four memories **under four different topics** — the
fragmentation also enlarged PII surface and kept duplicates invisible to each
other.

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

### The third failure: ground fragmentation (the design's root cause)

The token cluster is spread across **~15 topics** ("Token Migration Strategy",
"Arbitrum token launch plan", "Domain Registration", "Token Naming",
"Hyperliquid listing postponement", "Projects", "Ainara Project Vision",
"$AINARA Token", "Kleros V2 Deployment", …). This is not a minting bug: each
memory truthfully describes *its own facet*, and topic is minted free-form
per memory from that memory's content. Per-memory facet labeling necessarily
fragments a story that spans months of conversations. The system never had
"the $AINARA token migration story" as an addressable object — so reversals
had nothing to propagate through. Topic was meant to be a **common ground**
for memories; the drift to per-memory facet labels is what broke
supersession's natural carrier.

### Compounding factor: relevance inversion

Superseded memories accumulate relevance while their claim is alive (every
planning conversation reinforces them); the correcting memory enters at
baseline. Truth is born weaker than what it corrects, and decay takes months
to reverse the ranking.

## 2. Doctrine anchors

- **Facts are framework-computed; the model words the truth.** Supersession
  *coverage* must be a mechanical guarantee, not model discipline.
- **One classification layer, not two.** Topic is restored to its original
  intent (common ground) rather than adding a parallel thread/link layer on
  top of it. Grounds are **wide, inclusive concepts, not facets**: the
  minting bias is assign-existing (widest plausible match) / propose-new
  only for a genuinely new important concept, phrased wide. There is no
  abstain: anything that survived the ignore gates is story-worthy and has
  a home — junk conversations never reach minting, so wide grounds carry no
  proliferation pressure, and `_snap_topic` keeps label identity converged
  mechanically. (2026-12-19 refinement: the earlier "no ground is legal"
  abstain option was dropped — standalone facts land in wide stable
  grounds, e.g. "User environment", which is what makes a ground an
  addressable unit for longitudinal analysis such as evaluating a
  relocation across the aspects it touches.)
- **Anti-fabrication pattern**: mechanical detection, model judgment on a
  fully visible set. Citations already obey a mechanical completeness
  contract (digest ⊆ returned ids); transitions have no symmetric contract —
  the sweep provides one.
- **Fail-forward, never block** (self-healing proposal): bounded queues,
  attempts caps, per-run budgets, `[GREEN]` log trail. The sweep reuses that
  machinery — no new process, no new scheduler.
- **Nothing is deleted**: `past` is reversible, `wrong` keeps text, re-labels
  and rewrites are logged. A wrong sweep verdict is recoverable; a stale fact
  resurfacing for months is not.

## 3. Part I — grounds (topic → ground)

### Registry

A mechanical registry of grounds replaces free-form topic minting:

- **The registry starts derived, not stored** (complexity discipline): the
  open grounds are simply the distinct topic set of `current` memories
  (`GROUP BY topic` — the same source `_consolidate_topic_vocabulary`
  reads), and `_snap_topic` remains the framework owner of label identity
  (near-duplicate proposals snap onto the canonical string). No new
  persistent structures, no schema change. An explicit registry list
  (`{ground_id, label, created_ts, status}` under one metadata key) is
  deferred until ground *retirement* (labels no longer assignable at mint
  time but still valid for traversal) proves necessary — retirement only
  becomes interesting once grounds churn, a good problem to have.
- The `topic` column stays (schema stability); its contract changes from
  "free-form facet label" to "wide ground label". Concept surfaces
  (docs, UI, diagnostics) use the new name; the column name is history.

### Minting contract (write time)

Phase A/B minting (which already receives `topic_hint` — the existing topic
vocabulary — as input) is strengthened into a wide-ground lookup contract:

- The minting prompt receives the open grounds (the converged wide
  vocabulary, top-matched to the conversation view — bounded by rank, a
  real but bounded constraint) and assigns the new memory ONE ground:
  an existing wide ground (widest plausible match) or — only for a
  genuinely new important concept — a new one, phrased wide enough that
  related future facts land under it too. **No abstain**: a minted memory
  always has a ground.
- Assignment rides the existing extraction/assimilation LLM passes — **no new
  classifier call**. This is bounded, registered judgment, the same kind of
  judgment topic minting already is — the difference is the closed
  vocabulary.
- Ground assignment reads the CONVERSATION (the chunk view), not the
  memory text alone: a memory minted *during* the migration story gets
  tagged with the story's ground even when its text names none of the
  story's entities (the hazi/bizi domain-memory case that neither search
  nor a text-derived map could reach). **The conversation is the richest
  connectivity source, and only write-time assignment reads it.**
- Note on the session-topic seam: consolidation currently runs at startup
  over recorded turns, where the chunk view IS the conversation context —
  no live session-topic feed is wired. A live feed from chat_manager's
  session-topic detection becomes relevant only if consolidation gains a
  mid-session trigger; deliberately not built now.

### Retrieval side: unchanged machinery, better targets

- Session-topic detection in chat_manager stays exactly as is (free-form,
  ephemeral, cannot-abstain — correct for retrieval). Its boost now matches
  ground labels: coarser grounds boost whole neighborhoods instead of
  3-memory facet clusters.
- The mechanical entity-anchor machinery (`lexical_boost` term extraction,
  prefix-tolerant, rarity-aware — validated: "HAZIenda" does not match
  "HAZI" at token level) remains as a **backstop signal** for cross-ground
  strays, and as the bootstrap's clustering input (§5).

## 4. Part II — supersession sweep

### Trigger: status transitions only

Sweep events are recorded when a consolidation decision *changes* stored
state: non-empty `past_memory_ids`, a `retract` action, or (v1 special case)
the mechanical attribute ledger detecting a value conflict (§5). Reinforces
and plain creates never trigger sweeps; transitions are rare, so the queue
stays small.

### Phase 1 — mechanical, exhaustive candidate generation **by traversal**

On a sweep event, the framework mechanically collects candidates:

- **All current memories sharing the seed's ground** — complete by
  construction within the ground. No thresholds, no rankings, no per-event
  search cost. This is the guarantee v1's search-based sketch was trying to
  approximate.
- **Width is the safe direction on this axis**: wide grounds enlarge the
  candidate set (more `unaffected` verdicts for judgment to filter), which
  costs only time-to-clean (F5: the cap is a per-run bound, remainder stays
  queued). A too-narrow ground risks *missing* stale assertions minted
  under an adjacent label — a correctness failure. The session-topic boost
  weakens on wide grounds (one wide label boosts a large neighborhood);
  acceptable, because boost is additive ranking, not filtering — the
  entity-anchor machinery remains the precision signal.
- **Entity-anchor backstop**: memories outside the ground sharing the seed's
  rare entity anchors (mechanical, `lexical_boost` machinery). Catches
  cross-ground strays and pre-bootstrap mis-assignments; parameters
  (rarity cap 0.05, **min_anchors 2**) fixed at live-store validation
  time (2026-12-19): at min_anchors 1 the token-seed backstop pulled in
  477 cross-ground candidates (broad crypto vocabulary); at 2 it is 74
  and still reaches the story-ground members ('Token Migration Strategy').
  Per-event relevance inheritance is capped across runs, not per run.

Ranked shortlist capped per run; remainder stays queued (see §6, findings F5).

### Phase 2 — batched judgment over the visible shortlist

One batched LLM call per run, with the reversal reason in view, emitting one
of three verdicts per candidate:

- **supersede** — the candidate asserts the dead state as present-tense fact →
  transition to `past`.
- **rewrite** — the candidate is compound: durable content plus a dead claim →
  keep it, mechanically apply an LLM-proposed rewrite that sheds the dead
  clause ("is 47 years old and vision changes" → "experiencing initial vision
  changes…"). The compound-memory cure that pure past-marking can never
  deliver.
- **unaffected** — merely references the subject (Kleros-on-Arbitrum facts,
  bridge evaluations, USDC holdings after a migration cancellation) → leave
  untouched. **Over-supersession is the primary risk**: a naive
  "past-mark everything related" sweep destroys true facts; the three-verdict
  judgment is what prevents it. (The ground traversal deliberately includes
  these — filtering happens by judgment, not by retrieval.)

### Phase 3 — mechanical application

Framework-owned writes only, through the framework sync path (never raw
SQLite — see finding F6): status transitions, text rewrites, and the
**relevance-inheritance rule** — the correcting memory absorbs the
accumulated relevance of everything the sweep supersedes (bounded, capped
transfer), so truth never stays out-ranked by what it replaced. Every
sweep-attributed change is logged with the triggering seed id.

### Orchestration: bounded queue drained by the consolidation run's prefix

Sweep events queue under their own metadata key (`green_sweep.events`):
`{id, seed_id, reason, attempts, first_seen_at, processed_candidate_ids}`.
The scheduled consolidation run's prefix (`_process_sweep_events`, before
the new-messages pipeline, running even when there are no new messages)
drains them: per-run budget (2 events, oldest first), attempts cap 2 with
a `given_up` counter, fail-forward, then the normal pipeline. (The
self-healing proposal is still design-only, so the sweep owns this small
processor for now; when `_heal_pending_losses` lands, both queues fold
into one prefix.) Sweep-produced changes cannot spawn new events
structurally: the recorder's only call sites live in the Phase B
assimilation flow. Identical seeds deduplicate. `processed_candidate_ids`
makes the cap honest across runs: judged candidates are never re-judged,
the remainder stays queued, and the event drains when the traversal
yields nothing new. Diagnostics via `get_processing_health()`
(`sweep_queued`, `sweep_given_up`).

### Product policy: sweeps never surface in conversation

Same doctrine as the self-healing proposal: sweep activity is a quiet,
developer/support-facing surface (`[GREEN]` logs, `get_processing_health()`
extension). The user-visible outcome of a healthy sweep is simply that the
assistant stops suggesting cancelled things. No chat message, no feedback
prompt; diagnostics-panel surfacing only, if ever.

## 5. Bootstrap: one-time heal of the existing store

An idempotent full-store pass (metadata-flag guarded, same pattern as
`_consolidate_topic_vocabulary`), implemented 2026-12-19 as a
**label-space** heal — the fragmentation lives in the vocabulary, and
labels can be fixed wholesale without re-classifying memory texts:

1. **Mechanical wide-snap**: embed the distinct topic labels once;
   labels backed by ≥ `established_min_count` memories (default 5) are
   ESTABLISHED wide grounds; every other label snaps onto its nearest
   established ground at or above `snap_min_similarity` (default 0.6).
   The snap direction always points at an established label, so the
   procedure is proliferation-proof by construction. Pure planning core:
   `framework/grounds_bootstrap.py`; live-store validation:
   `scripts/evaluation/grounds_bootstrap_simulator.py` (dry run on the
   real store: 423 snaps, 623 memories re-labeled, one-off labels
   1,103 → 786).
2. **LLM naming of the residue**: unsnapped labels cluster among
   themselves (`residue_cluster_min_similarity`, default 0.7); each
   cluster of ≥ 2 labels is named by the memory LLM in batched calls —
   reuse an established ground, propose a new WIDE one, or reject
   (fail-forward per batch; a batch whose output fails the mechanical
   form guard contributes nothing). Dry run: 84 clusters — Housing,
   Health, Legal, Sleep, the $AINARA token cluster, …
3. **Re-label** through the framework write path (SQLite + vector
   mirror, `_apply_topic_relabel`), logged, reversible — nothing
   deleted. Labels matching nothing keep their label (the residual
   one-off tail ages out via relevance decay, same rationale as the
   vocabulary-snap migration).
4. **Seed sweep events** from the *existing* supersession memories
   (e.g. the token-cluster cancellations), letting the normal sweep queue
   clean the live clusters. Implemented as
   `scripts/evaluation/seed_sweep_events.py` (copy-first by default;
   `--live` writes deliberately).

Deliberately deferred: text-anchor-connectivity clustering of memory
*texts* (the v2 sketch's clustering input). The sweep's entity-anchor
backstop (§4 Phase 1) guarantees cross-ground strays stay reachable at
sweep time, so correctness does not depend on the bootstrap re-homing
them — and anchor connectivity over texts risks mega-components
(e.g. every Ainara mention links) that would need judgment machinery to
untangle. Revisit only if sweep-time evidence shows label-space +
backstop insufficient.

### v1 mechanical special case: the attribute ledger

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

## 6. Evidence base: increment-1 simulator findings (2026-12-18)

Validated read-only against the real store (3,301 memories; seeds = the two
known cancellation memories; golden classification 16 stale / 10 unaffected
controls). Harness: `scripts/evaluation/sweep_candidate_simulator.py`;
reports under `notes/`.

- **F1 — the dense route alone reproduces the case study**: cluster recall
  via pure similarity ranking 25% @25; threshold 0.55 catches ~6 docs.
  Phase B's blindness is structural, confirming the replay measurement.
- **F2 — mechanical anchor-union mostly delivers the completeness
  guarantee**: 14/16 golden-stale memories present in the uncapped
  anchor-union; best ranking is anchor-overlap count (44% @25, 56% @50).
- **F3 — the periphery is unreachable from text alone**: the hazi/bizi
  domain memories share zero anchors with any supersession memory (the
  cancellation texts never name those tickers) — and no seed-driven search
  or text-derived map can connect them. Only write-time ground assignment
  from conversation context closes this gap — the reason Part I exists.
- **F4 — one strict second hop reaches the periphery**: adopting candidates'
  own rare terms at df ≤ 0.3% reaches 16/16 (with some noise anchors —
  harmless under judgment). v2 keeps this as the *bootstrap* clustering
  trick, not as runtime machinery; the backstop (§4 Phase 1) uses it.
- **F5 — the cap is a per-run bound, not a completeness bound**: the
  proposal's "remainder stays queued" semantics hold; shortlist ranking
  affects time-to-clean, union coverage affects correctness.
- **F6 — the Chroma relevance mirror is stale** (10.74 vs SQLite's 8.95 for
  `f39773fe`): SQLite is the source of truth; all sweep writes must go
  through the framework sync path.

## 7. Scope and non-goals

- **Consumer audit (explicit work item)**: every `topic` consumer must be
  verified under coarser, registry-backed grounds — `get_key_memories`
  (reflex tier), `get_relevant_topics_for_context` / `get_topics_similar_to_label`
  (session-topic boost), `count_memories_in_window`, profile summary
  organization, `get_all_topics` / UI surfaces. Mechanical, but it is the
  real work of the change; injection boost quality is harness-gated before
  the migration is called done.
- **Complementary, separately tracked**: the lexical-gap work
  (`recall-retrieval-lexical-gap.md`) is independent — its Stage-B
  full-store-scan machinery feeds the bootstrap clustering (§5) but the
  sweep itself is retrieval-independent by design (traversal, not search).
  Implementing its Stage B remains worthwhile for the injection layer.
- **Rolling registers** for agenda/snapshot-class memories ("Pending tasks:
  …" minted daily) remain a separate small fix; not in scope.
- No cascade of judgment: the sweep judges only candidates of the seed's
  ground/backstop set; it never re-opens unrelated decisions.
- No deletion ever; no automatic un-marking (reversal of an erroneous sweep
  verdict is manual, via existing memory-edit surfaces).
- No second classification layer: no link tables, no entity graph, no
  thread-vs-topic duality. One ground field, one registry, one consolidation
  machinery. (Multi-ground membership via a link table is the upgrade path
  if single membership proves insufficient — deliberately deferred.)

## 8. Success criteria

- Token cluster: after bootstrap, all cluster memories share ONE ground;
  after the seeded sweep, zero `current` memories assert the Arbitrum
  migration or an alternative ticker; `134dbb6b` (the authoritative state)
  holds the cluster's top relevance. Verifiable by the SQL inspection used
  for the case studies.
- Age cluster: no `current` memory states a derived age; the anchor (born
  1978) appears once, canonical.
- Reversal behavior: a recorded decision reversal followed by conversation
  no longer surfaces the dead plan in per-turn injection within one
  scheduled run.
- Over-supersession guard: memories that merely reference the swept subject
  (Kleros-on-Arbitrum class) remain `current` after the sweep.
- Ground integrity: no regression in session-topic boost quality
  (harness-gated); ground registry stable (no proliferation after N
  consolidation runs).
- New-memory assignment: memories minted during an ongoing story inherit its
  ground even when their text names none of the story's entities (the
  hazi/bizi class).

## 9. Later / out of scope

- Multi-ground membership (link table) if single membership proves
  insufficient in practice.
- Extending the attribute ledger beyond the closed identity set via LLM
  proposed keys.
- Mechanical decision-key registration at write time — largely absorbed:
  the ground IS the decision key; the entity-anchor backstop covers strays.
- Rolling registers (§7) as their own change.
