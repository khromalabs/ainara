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

**Surface reorganization LANDED 2027-01-01**
(tier audiences, `docs/architecture/orakle-skills.md` Part IV): the
plan verbs now live per
consumer tier — `assistant_plan_builder` (conversation:
build/edit/status/cancel), `agent_plans` (agents:
schema/check/save/list/read; today this §3.3 describes under its
pre-migration name `system_plans`), `assistant_plan_conductor`
(conversation: run/list/status/cancel/read). The narrative below keeps
the pre-migration names as the historical design record.

### 3.2 Bureau primitives

- **`POST /v1/conductor/plans/validate`** — the two-layer draft gate
  (landed 2026-12-30):

  *Layer 1, source `contract`* — structural checks DERIVED from the plan
  format contract via `plan_schema.validate_structure()`: unknown keys,
  field types, required fields, key-set membership per step type
  (extending the contract extends the checks — the validator cannot drift
  from what the contract teaches). The contract data lives in
  `resources/contracts/bureau.plan.yml` (see `docs/architecture/contracts.md`).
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
  knowledge, served mechanically by Bureau, backed by the contract data
  file `resources/contracts/bureau.plan.yml` and its owning loader
  `ainara/bureau/plan_schema.py` (see `docs/architecture/contracts.md`).
  Curated contract (the parser is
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
  `reload` (Bureau) → receipt: plan name, reload outcome. [historical
  note, 2027-01-01: the allowlist membership this receipt used to carry
  was retired with the allowlist itself — see §3.5.]
  Refuse-if-exists-unless-`overwrite: true` (same semantics `filewrite`
  establishes); `overwrite` may only be set after the model states it.
  Composers fetch `schema` first — the manual does not live in prompts or
  annotations.
- **`check`**: validate only (draft refinement loop without persisting).
- **`list`**: existing plans.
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

[LANDED 2027-01-01 — superseded: the allowlist was retired. A
conversation-triggered run consents by the request itself (skillbuilder
doctrine — the reactive system's user petition is the authorization), and
standing, unattended autonomy is enrolled per plan in `scheduler.yaml`'s
`plans:` section (cron + enabled), which never consulted the allowlist.
The gate was therefore ceremony in its only jurisdiction and absent from
the real unattended surface; worse, live testing showed the assistant
self-authorizing through `system_properties` (failed only by an accident
of catalog scoping) and pivoting to filesystem exploration. Removing the
allowlist removed the thing to self-authorize. `bureau.plan_runner.allowed_plans`
is gone from the config contract; §6.2d's receipt notes updated.]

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

**Landed 2027-01-01 — `assistant_plan_builder` skill**
(landed as `system_plan_builder`, renamed/moved under the audience
migration the same day; `orakle/skills/assistant/plan_builder.py`): the free-agent shape, with
both mechanisms already in place — `capability_roster.py` (the ID-full
projection, digest-style cards, blueprint flag
`capability_view: 'authoring'`) and the middleware verbatim-param
passthrough (`save`'s `yaml_text` declares it; the agent emits the
draft in a ` ```yaml_text ` fenced block, byte-exact, never through a
selection LLM). Decisions as built: skill-shaped spawn (`build`
composes `GET /schema` + `POST /v1/agents` mechanically — the
selection layer's decision to invoke the capability IS the decision to
author); background by design with the completion watch mirroring
system_conductor (state file + one-minute poll → notification
pipeline, `bureau.plan_builder.notify: always|failure|never`);
budgets `bureau.plan_builder.max_turns: 12` /
`agent_timeout: 900`; ships disabled by default (meta-skill doctrine).
No separate `validate` action: the agent validates through
`system_plans:check` via its `allowed_skills`. Transport-vs-task
discrimination note for pollers: agent task dicts carry their own
`error` field (e.g. `UserAbort`) — a transport failure is an error
body WITHOUT a `status` key. Id and placement finalized by the
audience migration (§3.3 pointer above): the skill is
`assistant_plan_builder`, conversation-only, with an `edit` action
(grounding follow-up authoring in the current plan file, overwrite
consented by the user's explicit change request); the design
decisions here stand.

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

## 5. Production findings and open problems (2026-12-30 live session)

The first end-to-end production attempt ("create a morning-briefing
routine") surfaced three failure classes. §5.1 is fixed and landed;
§5.2 and §5.3 are OPEN design problems needing decision before further
phases.

### 5.1 Routing collision with skillbuilder (fixed)

The request routed to the skillbuilder antipattern instead of
`system_routines`. Two compounding causes: the disabled-state
`matcher_info` rewrite dropped every authoring claim (the selection
layer had no authoring intent to match — it could only fall back to the
lexically closer "create a skill" card), and skillbuilder was
explicitly enabled in the operator config. Fixes landed: the trigger
policy moved to per-routine registry metadata (see the Phase 2 phasing
note above), and the card claims authoring unconditionally — there is
no disabled state left to mute it. After the fix the routing worked
(log evidence: `system_routines run(plan_authoring, ...)` fired with a
complete goal). skillbuilder retirement itself remains §4's project.

### 5.2 OPEN — the assistant's role boundary

Once the routine spawned correctly, the assistant (conversation tier)
did not stand down: it probed `messaging_inbox` to "help gather data"
(17:57:41), and later in the session hand-composed and saved a test
plan with guessed capability ids (18:03:29). Two invisible boundaries
produced this:

- **Skill results are interpreted surfaces.** What reaches the
  conversation is synthesized/interpreted (and via Nexus components,
  rendered), never raw data — so probing skills to "gather data for the
  plan" is structurally useless. Nothing tells the model that.
- **The ability menu is ID-free by design** (§3.6's own rule). The
  conversation literally cannot know real capability ids, so any YAML it
  writes is broken by construction. Conversation-tier composition is not
  a behavior to discourage — it is IMPOSSIBLE, and the assistant-facing
  surfaces should state it as a fact of construction, not a rule to
  obey. This is the paradigm's own logic turned explicit: Orakle strips
  ids/schemas from the assistant on purpose; authoring requires them;
  therefore authoring is agent-tier by construction.

The observable shape of the failure is also notable: the assistant's
"First, I check the plans format contract to generate the routine
correctly" was RATIONAL given its knowledge — its card said the schema
is "required grounding before composing". The cards invited the exact
behavior they should forbid.

Proposed fix channels — each reaches the assistant VERBATIM by design;
awaiting decision before implementation:

1. **`ORAKLE POLICY` item in `templates/framework.chat_manager.system_prompt.mu`:**
   when the user wants a NEW automation, never compose plan YAML — your
   capability view has no ids or calling schemas by design, so anything
   you write is broken by construction. Trigger the `plan_authoring`
   routine via one `system_routines` command: intent in the query
   attribute, the complete goal (purpose, steps, constraints, trigger
   phrase) as content. Don't call other skills to "help" while it runs —
   it reads real data at run time. This extends policy rule 4's own
   principle (compound creation = one command routed to an autonomous
   process).
2. **Hard prohibition in the `system_plans` semantic contract (class
   docstring).** `build_capability_digest` preserves hard limits and
   prohibitions from the contract VERBATIM into the summarized card
   (capability_digest.py: "Preserve any hard limit, cap, prohibition or
   fails-closed rule ... VERBATIM"). This is the sanctioned verbatim
   channel into the card. CAUTION recorded the hard way: `matcher_info`
   is the WRONG slot — it feeds candidate matching and never reaches the
   assistant verbatim (an edit there was reverted on 2026-12-30 for
   exactly this reason).
3. **Spawn-receipt contract.** Receipts reach the assistant unprocessed.
   The trigger receipt should carry the stand-down contract as mechanical
   fields: composition is entirely the routine's job; no probing skills
   (conversation-visible results are interpreted surfaces, not raw data);
   no composing/saving YAML; the completion report will arrive.

Deliberately DEFERRED: mechanically blocking conversation-tier
`system_plans save` (caller-tier detection needs execution-context
propagation) — belongs with issue #18's authorization design, not a
local hack. The roster check already rejects guessed ids at save time;
the observed hand-save was caught by it.

Related gap observed the same session: **a detached agent killed by a
service restart dies in silence.** The completion pipeline reports
success but never failure; the operator restart that killed the
authoring agent mid-run produced no report at all. Failure reporting
for dead agents (shutdown hooks or persisted agent state) is an open
item on the notification-pipeline path.

### 5.3 OPEN — the authoring agent's capability knowledge

The question that exposed the hole: how WOULD the authoring agent learn
what capabilities exist and how to call them? Answer today: the ID-full
roster (§3.6) is injected at spawn — exact ids, description gloss,
required/optional param NAMES, complete closed enumerations. That is
name-level knowledge, not contract-level. Missing: param types,
defaults, descriptions, per-action semantics; and there is no on-demand
detail surface the agent could query mid-composition (it only speaks
orakle intents).

Why the gap matters more than composition errors: the Conductor
executes skill steps MECHANICALLY (`call_skill(skill_id, params)` — no
selection layer, no correction; correct for a deterministic pill), and
`check`'s roster layer validates IDS ONLY. So a step with a wrong param
name passes every gate we built, ships to runtime, and the skill
silently ignores it or errors — "valid" by every mechanical check yet
wrong in fact. The anti-fabrication contract has a param-shaped gap.

Proposed fix shape (defense in depth, not implemented):

- **A. Deepen the authoring roster projection** to full param depth
  (types, defaults, descriptions, complete enums). Zero new data
  sources — the payload already carries all of it (it is exactly what
  `format_skill_block` shows selection LLMs); pure projection change.
  Cost: a larger one-shot system message, trivial for an agent context.
- **B. Param-layer validation in `check`/`save`** (Bureau-side,
  code-resident — the stronger half): for each skill step, validate
  declared params against the real payload — unknown names rejected
  with closest-match hints (the roster layer's own precedent for ids),
  required params present, enum values legal. Template expressions
  (`{{ ... }}`) are skipped — they resolve at runtime. With B, a wrong
  param can never reach a saved plan; the agent's check-loop converges
  with hints exactly as it does for invented ids, and A degrades
  gracefully to an error-RATE reducer rather than a correctness
  dependency — the model words the draft, the validator owns the truth.

Side benefit: B retroactively protects production plans — the first
re-check would surface silent param drift in existing Sentinel plans.

### 5.4 Process note: routine-trigger tests must be hermetic

A test invoking `system_routines run` against the live Bureau SPAWNED a
real detached agent (twice, 2026-12-30 18:14). Any test that can reach
a live routine/plan trigger must pin an unreachable base URL — now
done in scripts/test_plan_authoring.py. Useful accident: the spawn log
confirmed the agent's middleware registered ONLY `system_plans`, so
`allowed_skills` execution restriction is mechanically enforced, not
prompt-level.

## 6. Phasing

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
2. **Phase 2 — the authoring routine:** landed 2026-12-30: the four
   mechanisms §3.6 commits to. (a) The ID-full capability roster
   (`framework/capability_roster.py`): a pure mechanical projection of
   the capability payload — id + gloss + required params + closed
   enumerations, hidden params excluded; no LLM pass, no cache, no drift.
   (b) The blueprint flag: `capability_view: authoring` in
   `run_agent_in_process` (extracted as `build_agent_menu`) swaps the
   ID-free digest for the ID-full roster over the FULL payload —
   vocabulary ≠ permission: executable skills stay restricted to
   `allowed_skills`. (c) The verbatim parameter pipeline: a payload-level
   `Annotated` flag (`"verbatim"`, e.g. `system_plans`' `yaml_text`)
   [historical note, 2027-01-01: this §6.2d routine+trigger path is
   superseded — `assistant_plan_builder` composes the blueprint at
   spawn time with live manual grounding, a completion watch and
   conversational status/cancel; `system_routines` was parked with a
   debt note (`parked_skills/README.md`) so the conversation has one
   authoring surface. The Bureau registry and its REST endpoints stay
   for a future second routine.]
   advertised mechanically by `format_skill_block` and enforced by
   `OrakleMiddleware._apply_verbatim_params` — the value is extracted
   byte-exact from a fenced block in the tag content (tagged block >
   single block > last block), never re-typed by the selection LLM
   (chat AND agent paths; fail-open to the selection copy, which the
   artifact gates catch downstream). (d) The seed routine + trigger:
   `bureau/routines.py` holds the code-owned `plan_authoring` blueprint
   (fetch schema → list/read existing → compose from the roster → check
   until valid → save → mechanical receipt report), spawned detached via
   `POST /v1/routines/<name>/run` (`GET /v1/routines` lists them;
   `/v1/agents` now shares the same spawn helper); the conversation
   triggers it through the thin `system_routines` skill. Trigger policy
   is per-routine registry metadata, decided in the session's first
   production drill (§5.1): `triggerable_by_default` in
   `bureau/routines.py` — `plan_authoring` is OPEN by default (authoring
   must work dynamically from the conversation; a config gate on it was
   reverted as incoherent: the direct `system_plans` path the
   conversation already has is ungated). `bureau.routines.allowed_routines`
   only ungates routines that declared themselves gated; missing flag =
   gated, so a future routine's openness is a code-review decision, not a
   runtime config edit. Verification: scripts/test_plan_authoring.py
   (22 tests over the real production code paths).
3. **Phase 3 — ergonomics:** diff-style patch receipts (what changed, step
   names before/after), annotation grounding polish in validate responses,
   test-run iteration, letting generated plans declare `variables` for
   re-runnable routines (conductor's `variables` override already supports
   this end-to-end).

   **Candidates (first-sketch ideas, 2027-01-01 live-test follow-up):**

   - **Run-result surfacing.** The completion watch already reports
     terminal plan states through the notification pipeline; today the
     user learns "it finished" but not HOW it went. Extend the receipt
     with a mechanical run digest computed by the framework from
     Bureau's run record: all-steps-ok, per-step ok/failed counts, and
     the failing step's name + reason when one failed. Facts stay
     mechanical (framework-computed, injected into the generation
     prompt as data — never stated or computed by the model); the
     assistant's sentence about the outcome is generated in context as
     always. The full forensic report stays out of the conversation
     stream — it can be arbitrarily large. First step: a digest-first
     notification plus a way to open the full report inside Polaris
     (a conductor `report` action mechanically extracting a run's
     report, rendered by the plan's UI surface) — the size problem is
     avoided by digest-first, full-report-on-demand.
     [2027-01-01, minimum version LANDED: the watch event now carries
     the framework-computed digest (steps_ok/steps_total/
     duration_seconds, failing step via `failure`) and the scheduler
     push no longer double-wraps the skill envelope, so the event `id`
     reaches the notification dedup and the summarizer sees clean
     events. Motivation: a live test showed the completion notification
     never generated — the bare `state: idle / result: success` record
     was judged IRRELEVANT by the summarize step, and the wrapper noise
     gave it nothing to work with. Still open: the Polaris
     full-report-on-demand surface.]
   - **Ambient UI feedback for background work.** Polaris already shows
     a UI hint when a skill executes in the conversation; the same
     parity is missing for background work: an agent run or a plan run
     executing in Bureau is invisible until its completion notification
     arrives. Sketch: a subtle running indicator (same surface family
     as the skill-execution hint) while any background mission is
     active, driven by Bureau's existing state — `/v1/conductor/status`
     already publishes per-plan state and `running_steps`, and Bureau
     owns the agent registry; what is missing is the lightweight push
     (or fast-poll) path from Bureau → PyBridge → Polaris and the
     ambient indicator itself. This is the ambient form of the Polaris
     jobs panel listed as a known gap in `docs/architecture/bureau.md`
     — same data, different surface: an indicator while running, a
     panel for history/detail.

## 7. Non-goals

- No runtime composition (§2). The builder authors artifacts; the Conductor
  executes artifacts.
- No generation loop inside a skill (§2) — no `draft` action, no LLM in
  `run()`.
- No launch/approval UX inside the builder — launch is conductor
  `run` (consent-by-request); standing autonomy is scheduler enrollment.
  [historical note, 2027-01-01: replaced the retired allowlist governance
  framing.]
- No scheduling authoring in the first phases (plans are trigger/cron-run
  artifacts; scheduler wiring for generated plans can follow).
- No Nexus app plans (plans stay local, user-owned config files).

## 8. Open questions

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
   IS an endpoint — Bureau's format authority (`bureau.plan.yml` +
   `plan_schema.py`, served at
   `/v1/conductor/plans/schema`, surfaced by the `system_plans` `schema`
   action). Single copy of format knowledge, curated contract, test-verified
   example; composers fetch it, nothing else carries it. (An earlier
   resolution — docstring-as-manual for selection-layer drafting — was
   superseded when drafting moved to agent-tier, §3.6.)
6. **Assistant role-boundary channels (§5.2):** which of the three
   verbatim channels to implement (policy item, docstring prohibition via
   digest verbatim preservation, spawn-receipt contract), wording, and
   whether the "interpreted surfaces" fact belongs in the prompt for all
   skill use or only plan authoring. Decision gates Phase 3.
7. **Param validation layer (§5.3):** implement A (deep roster) / B
   (param-layer check+save validation) before relying on the authoring
   routine for production plans — leaning yes on B especially; it closes
   the silent-wrong-param class mechanically and protects existing plans
   on first re-check.

## 9. Pending (2027-01-01 session close — resume list)

Recorded when the session paused so the thread can resume cleanly.

1. **Stale-skill guard vs scheduled jobs.** Framework robustness bug
   found during the completion-notification forensics: after any skill
   file changes on disk, every scheduled execution of that skill dies
   with `RuntimeError: Skill 'X' was modified after the last capability
   load. Reload capabilities to use it.` — repeatedly, silently, until
   an UNRELATED capability reload happens (observed live: ~19:46→22:02,
   every minute, both plan skills). Any run finishing inside such a
   window is unwatched forever. Design decision pending (leaning
   discussed, not settled): auto-reload capabilities when a scheduled
   execution hits the stale guard, or mtime-based reload in the
   scheduler. The guard itself is right for conversation-facing
   execution; the question is whether scheduled, framework-facing
   surfaces should self-heal instead of refusing forever.
2. **Polaris full-report-on-demand** — the open half of the run-result
   surfacing candidate (§6.3): a conductor `report` action mechanically
   extracting a run's forensic report for rendering inside Polaris;
   digest-first is landed (§6.3 landed note), the report surface is
   not.
3. **Ambient background-work indicator** — sketched in §6.3; needs the
   lightweight Bureau → PyBridge → Polaris state path and the indicator
   surface (ambient form of the jobs panel known gap in
   `docs/architecture/bureau.md`).
