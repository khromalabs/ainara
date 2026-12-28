# Proposal: Conversational plan builder (authoring Conductor plans from plain conversation)

**Status:** Draft
**Author:** Rubén Gómez
**Date:** 2026-12-29
**Related:** `tools/skillbuilder` (the direct template: generation pipeline,
`dry_run`, disabled-by-default enablement, reload signal); issue #12 (skill
builder — the sibling gated meta-capability); issue #18 (operation
authorization policy — the posture layer approval will migrate into);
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

The precedent exists one tier down: `tools/skillbuilder` turns a plain
conversational description into a working user skill (parse → stack research
→ implementation → validated write → hot reload). The same pattern applied one
tier up — a **plan builder** — lets the user sit next to Ainara and
interactively design, generate, refine and launch multi-step agentic routines
live. The full runtime loop the authored plan flows into already exists:
trigger (allowlist-gated) → detached execution → observe (`status` /
`running_steps`) → cancel → completion delivery (watch → notification).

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

If an implementation ever blurs this — e.g. injecting ad-hoc steps at trigger
time — it is violating the non-goal, not implementing this proposal.

## 3. Design sketch

### 3.1 The builder skill

A new meta-skill (`tools/planbuilder.py`), shaped exactly like skillbuilder:

- `enabled_by_default = False` — enablement is framework-level (the
  `skills.enabled` / `skills.disabled` lists, wizard-managed). No bespoke
  gate in the skill itself. Generating executable orchestration (plans that
  spawn agents with real side effects) is at least as sensitive as
  skillbuilder's arbitrary Python.
- Actions (single `run()` dispatching on `action`, conductor-style):
  - **`draft`** (default): description → validated plan YAML returned, but
    not written (`dry_run` semantics are the default posture; a `write`
    step is what persists). The generation loop: draft → validate → on
    `PlanValidationError`, feed the precise error back and retry (bounded).
  - **`write`**: persists a validated draft to the plans directory and
    triggers Bureau's plans reload (§3.3). Never silently overwrites an
    existing plan: overwrite requires the user to say so in the same turn
    and is surfaced as an explicit `overwrite: true` the model may only set
    after stating it.
  - **`read`**: returns one existing plan's YAML (parsed + raw) for the
    design session.
  - **`list`**: existing plans (via Bureau status) + which are allowlisted.
  - **`patch`**: targeted modification of an existing plan (add/remove/
    rewire steps, change variables/gates) — same validate loop, same write
    semantics as `write`.
- Launch is NOT a builder action. Triggering stays `system_conductor`
  `action='run'`, governed by `bureau.plan_runner.allowed_plans`. A freshly
  written plan is not allowlisted, so the builder's write receipt carries a
  mechanical note (plan name, that it is not yet allowlisted, how it gets
  allowlisted). The user consciously enabling a routine they just designed
  is a feature, not friction; one-shot launch approvals are #18 posture
  territory and stay out of this skill.

### 3.2 Mechanical grounding of steps (the core problem)

The generation LLM must write steps whose skill references and parameters
match reality. Hallucinated capability names or parameter shapes fail at run
time (or worse, silently bind nothing). Grounding is mechanical, never from
model memory:

- **Two-phase generation.** Phase 1: the model proposes the plan's step
  *skeleton* from a compact capability menu (names + one-line descriptions —
  the same ID-free ability menu the capability digest compiles). Phase 2: the
  builder mechanically fetches the FULL annotations (`Annotated` descriptions,
  `Literal` enums, required/optional) for exactly the skills referenced by
  the skeleton and injects them into the generation prompt. The model words
  the steps against the real parameter contract, not a recollection.
- **Existence check at generation time.** Every `type: skill` step's
  `skill:` reference is checked against the live capability roster before the
  draft is returned; unknown references fail the draft with the roster's
  closest matches. (Run-time `_preflight_static_refs` only catches binding
  failures; this catches nonexistent capabilities at authoring time.)
- **Validation without touching disk.** `Plan.__init__` takes a filepath;
  extend it with a `from_yaml_text()` classmethod so the builder validates
  drafts in memory (DAG checks, step types, variable declarations — the whole
  `PlanValidationError` battery) through the same code path run-time loading
  uses. One validator, zero drift.
- **Binding syntax as injected rules.** The scratchpad template rules
  (static `{{$...}}` refs vs dynamic `$ref`, `output:` naming, dotted paths)
  are injected into the generation prompt as mechanical rules, and the
  validator re-checks them — the model drafts against syntax it was given,
  and anything that slips is caught by `from_yaml_text()`.

### 3.3 Bureau: plans reload endpoint

Bureau loads plans once (`Conductor.start()` → `_load_plans()`). Add
`POST /v1/conductor/reload-plans`: re-run `_load_plans()` (idempotent for
unchanged files; plans being executed keep running — `_execute_plan` holds
its already-resolved `Plan` object). Mirrors skillbuilder's post-write reload
trigger, Bureau-side. Small, no new transport.

### 3.4 Write target

Plans are already a user-owned surface: `<config directory>/bureau/*.yaml`
(derived from the loaded config, so `AINARA_CONFIG` redirects consistently).
The builder writes there and nowhere else — never into packaged resources,
never into Nexus payloads. Nexus `@include` composition stays available to
hand-authored plans; whether the builder may emit `@include` lines is an open
question (§6).

## 4. Phasing

1. **Phase 1 — grounding + draft:** capability-menu injection, two-phase
   generation, `Plan.from_yaml_text()`, `draft` action (dry-run only),
   generation-time existence check. Already valuable: validated plan YAML
   the user can review.
2. **Phase 2 — persistence:** `write`/`patch` with overwrite semantics,
   Bureau reload endpoint, allowlist note in receipts. At this point the
   full conversational loop works: describe → draft → refine → save →
   allowlist → run → watch-delivered outcome.
3. **Phase 3 — design session ergonomics:** `read`/`list`, diff-style patch
   receipts (what changed, step names before/after), and — the natural
   companion — allowing generated plans to declare `variables` so a saved
   routine is re-runnable with different inputs (conductor's
   `variables` override already supports this end-to-end).

## 5. Non-goals

- No runtime composition (§2). The builder authors artifacts; the Conductor
  executes artifacts.
- No launch/approval UX inside the builder — allowlist governance and #18
  posture own that.
- No scheduling authoring in the first phases (plans are trigger/cron-run
  artifacts; scheduler wiring for generated plans can follow).
- No Nexus app plans (plans stay local, user-owned config files).

## 6. Open questions

1. **Design-session state:** pure file round-trips (draft returned each turn,
   user context carries the refinement) vs. a persisted draft buffer in the
   builder's data dir. Leaning: file round-trips + conversation context;
   a buffer is only worth it if multi-turn refinement proves lossy.
2. **`@include` exposure:** let the builder reference Nexus app plans, or
   keep generated plans self-contained first?
3. **Agent-step quality:** for `type: agent` steps, system messages and
   goals are freeform; do we reuse the Bureau agent blueprint prompt
   conventions (allowed_skills scoping per step) mechanically, or leave them
   to the model? Leaning: the ability-digest machinery already compiles
   per-skill menus — reuse it to scope each agent step's `allowed_skills`
   to exactly what that step needs.
4. **Draft size limits:** a cap on steps/plan length in `draft` to keep
   validation loops bounded and the artifact reviewable.
