# Proposal: Conversational plan builder (authoring Conductor plans from plain conversation)

**Status:** Draft — redesigned 2026-12-30. Supersedes the original
skillbuilder-mirrored pipeline design: the builder is NOT a generation
pipeline inside a skill; Bureau owns mechanical plan primitives, a thin
Orakle skill composes them, and drafting stays with the conversation model.
**Author:** Rubén Gómez
**Date:** 2026-12-29 (redesigned 2026-12-30)
**Related:** issue #12 (skillbuilder — the anti-pattern this design corrects
and the template for its retirement, §6); issue #18 (operation authorization
policy — the posture layer approvals migrate into);
`docs/architecture/bureau.md` (the runtime this authors for);
`docs/architecture/skill-standard.md` (the artifact doctrine this extends).
Companion direction, not drafted yet: **live MCP server integration** — the
framework already speaks MCP (`ainara/framework/mcp/`, `mcp_clients`
config); letting the user attach MCP servers live would grow the capability
menu this builder authors against. Together: authoring plans over an
arbitrary, extensible capability surface.

---

## 1. Motivation

Ainara can execute long, complex agentic routines (Conductor plans: DAGs of
agent and skill steps, potentially parallel, minutes to hours) — but authoring
one requires hand-writing plan YAML with knowledge of the plan schema, the
scratchpad binding syntax (`{{$...}}`, `$ref`), which capabilities exist and
what parameters they take, and the safety gates (`avoid_step_if`,
`avoid_if`, `variables`). That authoring cost is the reason most users will
never have a plan.

The first instinct — mirror `tools/skillbuilder` (a generation pipeline
inside a skill's `run()`) — is rejected up front: skillbuilder is a live
doctrine violation (an LLM loop inside a skill), and the experience using it
shows the deeper problem: it assumes authoring is a **one-shot transaction**,
when it is actually a **process** (conversation, modification, analysis,
tests) — and it blocks the conversation for the whole generation. The correct
pattern is the one `system_conductor` already established: the owning service
exposes mechanical primitives over REST; a thin deterministic skill composes
them for the conversation; the model contributes only the part that needs
intelligence — the drafting.

## 2. Doctrinal placement (read this before implementing)

The conductor-jobs proposal carried a non-goal: *"No DAG composition from
conversation — plans stay deterministic artifacts."* That non-goal is about
**runtime** composition: no reordering, skipping or synthesizing steps per
turn while a plan executes. It is NOT violated by this proposal, because
**generation-time authoring is not runtime composition**:

- The conversation authors the pill; it never executes freeform. What lands
  on disk is a complete, inspectable, deterministic plan YAML — reviewed as a
  whole before it can ever run, and thereafter executed exactly as written.
- Every turn still produces exactly one synthesis; the builder's mechanical
  results (validation errors, file paths, capability checks) are data the
  model words, never pre-recorded speech.
- The artifact doctrine (`docs/architecture/skill-standard.md`) is preserved:
  a plan is a pill of logic whose consumer is the Conductor; the builder is
  just a better pill press.

Two additional doctrinal constraints, learned from skillbuilder:

- **No generation loop inside a skill.** The skill's `run()` is
  deterministic and mechanical. Drafting is the conversation model's job;
  sequencing validation/persistence is the skill's job; owning the artifact
  format is Bureau's job. If an implementation ever puts an LLM call inside
  `run()`, it is re-creating skillbuilder, not implementing this proposal.
- **Enforcement is code-resident, not prompt-resident.** Multi-step
  discipline (validate before write, reload after write) must live in the
  skill's `run()`, never as rules the model is asked to remember across
  turns. A protocol the model must follow is a bespoke protocol — the exact
  failure class the doctrine kills.
- **The selection layer's competence ends at routing.** It maps intent +
  data onto one capability call — nothing more (2026-12-30, after seeing a
  410-line production plan: Ataria's `sentinel_trading_template.yaml`). It
  never composes or relays plan YAML; selection runs at low effort/low
  temperature precisely because it is an adapter, and a long structured
  artifact through it is lossy. Drafting is agent-tier work (§3.6).

## 3. Design

### 3.1 The three-way split

| Actor | Contributes | Nature |
|---|---|---|
| **Bureau** | Plan primitives: `validate`, `reload-plans`, `schema` (the format authority) | Owns the artifact format and the runtime that loads it |
| **`system_plans` skill (Orakle)** | Thin deterministic relay: `schema`, `save`, `check`, `list`, `read` | Mechanical sequencing; conversation-facing card |
| **Authoring routine (agent tier, Bureau)** | The drafting: composes plan YAML against the schema, iterates check → fix → save | The only step that needs intelligence; detached, non-blocking |

This mirrors `system_conductor` exactly: skills are thin relays over the
owning service's API; no Bureau internals are imported outside Bureau.

### 3.2 Bureau primitives

- **`POST /v1/conductor/plans/validate`** — the two-layer draft gate
  (landed 2026-12-30):

  *Layer 1, source `contract`* — structural checks DERIVED from the plan
  format contract via `plan_schema.validate_structure()`: unknown keys,
  field types, required fields, key-set membership per step type
  (extending the contract extends the checks — the validator cannot drift
  from what the contract teaches). Strict and fail-closed for authored
  drafts; the file load path stays permissive, so legacy plans keep
  loading (e.g. the sentinel template's misplaced `scratchpad_max_chars`
  and dead `output:` keys still load — but a draft repeating them is
  rejected with a pointed message).

  *Layer 2, source `plan`* — the real semantic battery via
  `Plan.from_yaml_text()` (landed: in-memory validation through the exact
  load pipeline, with duplicate-key rejection via a shared custom loader —
  parse_plan_source() — so file loads and drafts share one parser;
  `base_dir` anchors relative `!include` resolution to the future save
  target, and without it relative includes are rejected). Validate **where
  you load**: the endpoint runs in Bureau's process, with Bureau's config
  (`AINARA_CONFIG`, `nexus.path` for include resolution) — the only
  validation that cannot lie about what `Conductor._load_plans()` will
  accept.

  *Layer 3, source `roster`* — every skill step's capability id checked
  against the same `global_capabilities` payload the agent workers receive;
  unknown ids return the closest known matches. Skipped (with
  `roster_checked: false`) when the roster is not loaded.

  All layers report into one `errors` list — a drafting agent gets the full
  correction surface per roundtrip. A completed validation is HTTP 200 even
  when invalid; `valid` carries the verdict.
- **`POST /v1/conductor/reload-plans`** — re-run `_load_plans()`
  (idempotent for unchanged files; in-flight runs keep their already-resolved
  `Plan` objects; reload never cancels executions). This is the
  **authoritative gate**: Bureau already validates at load — the reload
  result is the second, independent check behind the skill's pre-write
  validate call. If it fails after a successful write, the receipt says so
  mechanically (file on disk, not yet loaded) rather than claiming success.
  Verified 2026-12-30: `_validate()` already catches every dangling
  reference a rename can leave behind — stale `depends_on` entries, stale
  `avoid_step_if` paths, and stale dynamic `{{old_name...}}` refs in goals,
  blueprint system messages and nested skill params (`rename_def_only`,
  `stale_ref_in_goal`, `stale_ref_in_params` probes all rejected with clear
  messages). No diff-based patch guard is needed; the validate loop
  suffices. One genuine gap found: **duplicate YAML mapping keys merge
  silently** (PyYAML last-wins), so a rename-to-existing-name swallows a
  step without any error. `from_yaml_text()` must reject duplicate keys —
  a custom SafeLoader override, checked before `safe_load` — as a Phase 1
  requirement.
- **`GET /v1/conductor/plans/schema`** — the FORMAT AUTHORITY (reinstated
  2026-12-30, now that drafting is agent-tier): one copy of the format
  knowledge, served mechanically by Bureau, backed by
  `ainara/bureau/plan_schema.py`. Curated contract (the parser is
  imperative code; derivation would mean a second validator), kept honest
  by `scripts/test_plan_schema.py`: the contract's example plan round-trips
  through the real `Plan` parser, the manual is verified as a projection of
  the contract, and curated truth-spot-checks guard parser realities
  (e.g. `scratchpad_max_chars` is top-level only — a real discrepancy found
  in the shipped sentinel template while writing the contract). Serves both
  the structured contract and the LLM-facing manual projection.
  Implementation landed 2026-12-30 together with the `system_plans`
  `schema` action.

### 3.3 The composing skill (`system_plans`)

Shaped like `system_conductor`: single `run()` dispatching on `action`.
There is **no `draft` action** — drafting is agent-tier work (§3.6), never
this skill's, never the selection layer's.

- **`schema`** (landed 2026-12-30): fetches the authoritative format
  contract from Bureau and returns it verbatim. The skill itself carries NO
  format knowledge — its docstring points here; this is the single-copy
  authority with the test-verified example.

- **`save`**: draft text in → `validate` (Bureau) → refuse if invalid with
  structured errors (fail-closed: nothing reaches disk) → write the file →
  `reload` (Bureau) → receipt: plan name, allowlist status (`not yet
  allowlisted` + how it gets allowlisted — Bureau's reload/list responses
  carry `bureau.plan_runner.allowed_plans` membership), reload outcome.
  Refuse-if-exists-unless-`overwrite: true` (same semantics `filewrite`
  establishes); `overwrite` may only be set after the model states it.
  Composers fetch `schema` first — the manual does not live in prompts or
  annotations.
- **`check`**: validate only (draft refinement loop without persisting).
- **`list`**: existing plans + allowlist status.
- **`read`**: one plan's parsed + raw YAML for the design session.
- **`patch`**: read → model-rewritten draft → same save path (validate →
  write with overwrite-consent → reload). The validator catches dangling
  scratchpad refs after step renames; if `_validate()` proves not to catch
  them, patch must diff the before/after ref-graph and reject orphans —
  decided at implementation time (§7).

The skill is still a deterministic pill: `save` is a pill with three
mechanical steps instead of one. Sequencing mechanical calls is code, not an
LLM loop.

### 3.4 Write target and the write→reload window

Plans are a user-owned surface: `<config directory>/bureau/*.yaml` (derived
from the loaded config, so `AINARA_CONFIG` redirects consistently). The
builder writes there and nowhere else — never into packaged resources, never
into Nexus payloads. The directory is the user's config surface, not
Bureau-internal state: an Orakle-side write is the same act as a hand-edit,
and Bureau's reload makes the running Conductor pick it up.

Because the skill composes two REST calls, write→reload is not atomic: if
reload fails after a successful write, the file exists but the running
Conductor has not loaded it. Recoverable (retry reload; next start loads it);
the receipt reports this state mechanically. Nexus `@include` composition
stays available to hand-authored plans; whether the builder may emit
`@include` lines is an open question (§7).

### 3.5 Launch is NOT a builder action

Triggering stays `system_conductor` `action='run'`, governed by
`bureau.plan_runner.allowed_plans`. A freshly written plan is not
allowlisted; the save receipt carries that mechanically. The user
consciously enabling a routine they just designed is a feature, not
friction; one-shot launch approvals are #18 posture territory.

### 3.6 Authoring routine (agent tier) — the only drafting path

The conversation never drafts: the user describes the routine they want,
the main model triggers a detached authoring routine (Bureau agent
blueprint, spawnable via the existing `POST /v1/agents` path — or later a
Conductor plan), and the completion report arrives through the
notification pipeline. The conversation stays free; the report carries
draft path, validation status and what needs review. The routine's
Think→Act→Observe loop owns the authoring *process* — fetch `schema`,
compose, `check`, fix, `save` — each step a mechanical skill call; the
iteration lives in the agent loop where it doctrinally belongs.
Refinement after delivery: the user comments, a follow-up routine run
works on the same plan file. The file is the shared state.

Two mechanisms this needs:

- **The ID-full roster projection.** Every existing consumer gets the
  ID-free digest — but the authoring agent must write real capability IDs
  into the draft. The ID-free rule guards conversational surfaces; the
  authoring agent is an artifact author, so it gets the artifact
  vocabulary: a mechanical, payload-derived ID-full roster projection
  (id + description + required params), selected by a blueprint flag
  (e.g. `capability_view: authoring`) at spawn in `run_agent_in_process`.
  Same payload data as the digest, different projection, zero drift.
- **The lossless channel (plan shape).** If the routine is shaped as a
  Conductor plan — agent step composes the draft (result → scratchpad),
  then a `system_plans:save` skill step with
  `yaml_text: "{{$compose.result...}}"` — the binding resolves
  mechanically at spawn, never through the selection LLM. A free-agent
  shape would need a verbatim param passthrough in the middleware; the
  plan shape gets it from existing scratchpad machinery.

## 4. The skillbuilder correction (same architecture, one tier over)

This design is the template for retiring skillbuilder (issue #12): the
owning service (Orakle, which owns user-skills discovery) exposes an
artifact surface — validate (import-check against the user-skills
environment), `list`, `read`, `save` (+ reload trigger); the conversation
model drafts skill code; the heavy from-scratch authoring work (stack
research, iteration) moves to an agent routine that calls the same
primitives; skillbuilder shrinks to a thin wrapper until it can be deleted.
The general shape: **owning service exposes the artifact API; skills are
thin relays; heavy generation is agent-tier and background; enforcement is
code-resident.**

## 5. Phasing

1. **Phase 1 — the authority and the loop:** landed 2026-12-30: schema
   contract + endpoint, `system_plans` `schema` action, `Plan.from_yaml_text()`
   with duplicate-key rejection, the two-layer validate endpoint
   (`contract` + `plan` + `roster`), and the `system_plans` `check` action.
   Also landed: `POST /v1/conductor/reload-plans` (surgical reload — locks
   and status preserved, broken files keep the previous version in service,
   deleted plans removed only when idle; the one mid-run
   `self.plans[plan_name]` re-read was eliminated so executor snapshots are
   consistent) and the `system_plans` `save` (validate → refuse-if-exists →
   atomic write → reload → receipt with allowlist status), `list` and
   `read` actions. **Phase 1 is complete.**
2. **Phase 2 — the authoring routine:** the seed authoring routine (agent
   tier, §3.6) + the ID-full roster projection flag; trigger → detached
   execution → completion notification. This is where full plans get
   authored; the conversation never blocks.
3. **Phase 3 — ergonomics:** diff-style patch receipts (what changed, step
   names before/after), annotation grounding polish in validate responses,
   test-run iteration, letting generated plans declare `variables` for
   re-runnable routines (conductor's `variables` override already supports
   this end-to-end).

## 6. Non-goals

- No runtime composition (§2). The builder authors artifacts; the Conductor
  executes artifacts.
- No generation loop inside a skill (§2) — no `draft` action, no LLM in
  `run()`.
- No launch/approval UX inside the builder — allowlist governance and #18
  posture own that.
- No scheduling authoring in the first phases (plans are trigger/cron-run
  artifacts; scheduler wiring for generated plans can follow).
- No Nexus app plans (plans stay local, user-owned config files).

## 7. Open questions

1. **`@include` exposure:** let the builder reference Nexus app plans, or
   keep generated plans self-contained first? (Note: generated plans may
   still reference Nexus *capabilities* as step skills — that is roster
   membership, not plan inclusion.)
2. ~~Patch ref-graph guard~~ **Resolved 2026-12-30:** `_validate()`
   catches dangling refs after renames (dynamic-ref scan + `depends_on` /
   `avoid_step_if` existence checks; verified with rename probes, §3.2).
   The validate loop suffices; no diff-based guard. Duplicate-key rejection
   in `from_yaml_text()` also landed 2026-12-30 (shared `_UniqueKeyLoader`,
   `parse_plan_source()`).
3. **Agent-step quality (Phase 3 routine):** for `type: agent` steps, reuse
   the ability-digest machinery to scope each step's `allowed_skills` to
   exactly what that step needs — leaning yes; the machinery already
   compiles per-skill menus and feeds the anti-fabrication contract for
   free.
4. **Draft size limits:** a step-count cap in `validate` (mechanical, not
   prompt-level) to keep validation loops bounded and the artifact
   reviewable as a whole. Value TBD from usage.
5. ~~Schema materialization~~ **Resolved 2026-12-30 (final):** the schema
   IS an endpoint — Bureau's format authority (`plan_schema.py`, served at
   `/v1/conductor/plans/schema`, surfaced by the `system_plans` `schema`
   action). Single copy of format knowledge, curated contract, test-verified
   example; composers fetch it, nothing else carries it. (An earlier
   resolution — docstring-as-manual for selection-layer drafting — was
   superseded when drafting moved to agent-tier, §3.6.)
