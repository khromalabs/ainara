# Orakle skills: doctrine & authoring contracts

Part I is the design principle behind what a skill *is* — and why
agentic processing does not belong inside one. Part II is the durable
authoring contract for skills that ship a UI surface. Both are
contract-level documentation: what the rule is, why it exists, and
where each responsibility lives. The normative skill-artifact standard
(file layout, naming, `run()` contract, reserved names) lives in
[skill-standard.md](skill-standard.md); routing mechanics live in
`orakle-routing.md`.

---

## Part I — Doctrine: deterministic pills for AI consumers

### The app heritage

Pre-AI software was built as small (or not so small) pills of logic
designed towards humans: interfaces, menus, documentation — everything
assumed a human parsing intent on the other side. Skills are the same
species of artifact, re-targeted on purpose: pills of logic whose
consumer is a model. The design effort does not disappear — it moves
from the human interface to the AI interface:

| Human-era program | AI-era skill |
|---|---|
| UI / menus / CLI flags | `Annotated[...]` parameter descriptions, `Literal` types |
| Docstrings for developers | Semantic docstring = the model's contract (`matcher_info`, wizard) |
| Return codes, prose output | Structured returns (`{"success", "result"/"error"}`) |
| Input validation | Mechanical validation, fail-closed |
| User manual | Capability digest / lean projections per consumer |

This is why skill conventions are what they are (see `AGENTS.md`,
"Skill conventions"): the annotations *are* the form fields, the
docstring *is* the manual, and the structured result *is* the response
surface. A skill designed "towards the AI" advertises mechanically
what it can do and mechanically guarantees what it returns.

### Determinism is the contract

A skill's `run()` is deterministic and mechanical: same inputs → same
execution path, no model calls inside the skill's control flow.

- **Facts are framework-computed.** The model words the truth; it
  never computes it. Counts, sizes, costs, dates reach the model as
  data in the result payload.
- **Auditability.** Every fact in a result is traceable to code — no
  prompt-mediated step to reconstruct.
- **Testability.** A skill is unit-testable as a plain function;
  an in-skill model loop is not.
- **Uniform trust.** Conversation model, Bureau agents, scheduled
  jobs and Nexus apps consume the same surface with the same
  guarantees; nothing depends on which model happens to be listening.

### No inner agentic processing

**The rule: if a capability needs a multi-turn LLM loop, the loop
belongs to the agent tier** (`framework/agent/core.py::Agent.run`,
orchestrated by Bureau). The skill stays the thin, mechanical routing
surface into it — trigger the routine, await the result, return it.

Inner agentic processing inside a skill violates the idea above and
has a demonstrated cost, not just a stylistic one:

- **Duplication**: the agent core (Think → Act → Observe, turn caps,
  forgery scrubbing, goal detection) gets re-implemented, worse, per
  skill — each with its own bespoke protocol, parser and repair
  machinery.
- **The failure class is protocol-shaped**: the Deep Recall engine's
  2026-11-30 production failure (0% success across a provider chain)
  traced entirely to its bespoke marker protocol — a grouped-citation
  parser rejected digests with 100% real citations, a missing
  `<final>` wrapper had no salvage, and shared nudge counters
  cascaded one mechanicality into total failure. The investigation
  itself was fine.
- **Guards belong in validators, not prompts.** The anti-fabrication
  guarantee survives any refactor as a mechanical check (digest
  citations ⊆ ids actually returned by skill results), which no model
  phrasing can defeat. Protocol obedience cannot make the same claim.

Encapsulated skills remain legitimate (one invocation → one unified
result surface, per `orakle-routing.md`) — but encapsulation means
*mechanical* internalization. The moment the internal steps need a
model in a loop, the capability has outgrown the skill tier.

### Known debt (recorded, not yet refactored)

The doctrine is settled; two core surfaces predate it and still carry
the pattern. They are recorded here so the debt is visible and so no
new work copies them — refactors land when scheduled, not urgently:

- **`memory/deep_recall.py`** — the skill itself is already a thin
  relay (forwards the query to PyBridge, returns the cited digest),
  but the loop it triggers lives in PyBridge's bespoke Deep Recall
  engine: a bounded LLM loop with its own marker protocol — the exact
  failure class of the 2026-11-30 case study above. Target shape
  (already stated in "The two-tier pattern"): the investigation moves
  to the Bureau agent tier — same GREEN tools + a budget + the shared
  agent loop + mechanical validation — and the bespoke engine retires.
- **`tools/skillbuilder.py`** — contributor-era meta-skill (gated
  `enabled_by_default = False`) that makes in-skill LLM calls
  (`create_llm_backend` + `achat` for stack research, implementation
  generation and description parsing) and carries contributor-era
  conventions slated for pruning: SKILL.md generation (retired for
  core skills, §3.3 of the standard) and self-contained agent
  functionality inside the skill. A skill generates artifacts; the
  model calls belong to the agent tier.

### The generalization: trigger, never replicate

The loop rule is a special case of the broader one. Skills — and the
engines behind them — are TRIGGERS of framework functionality, not
re-implementations of it. Before any skill (or its backing engine)
grows machinery that looks like an agent loop, a router, a memory
system, a scheduler or a consent mechanism, the question is: does the
framework already own this concern? If yes, the skill calls the
framework service and returns its receipt. Duplicated machinery
degrades on every axis the doctrine lists (duplication, protocol
failure class, guard placement) and forks the user-facing behavior
that framework components are supposed to guarantee uniformly.

### The two-tier pattern

The same mechanical instruments serve both tiers; routing decides
which a request deserves (capability-first, agent-last):

```
"what did we say Friday 10–11?"      → conversation model →
  mechanical skill call → one synthesis

"investigate everything about X in
 September, verify the claims"       → compound capability card →
  Bureau routine (agent + same instruments + budget) → digest →
  mechanical validator → one synthesis
```

Deep Recall after the refactor is the reference shape: *the same
tools + a budget + an agent loop + mechanical validation*. Direct
lookups need no grounding validation (the model quotes
framework-computed skill output and authors no citation set); the
validator exists where a model authors claims.

---

## Part II — UI surfaces: view vs panel (`ui_mode`)

Durable contract extracted from the (deleted) `nexus-panel-mode.md`
proposal after its implementation (issues #29/#30). This part states
what IS; `docs/guidelines/ui-philosophy.md` states what SHOULD FEEL.

### The decision every UI skill must make

A skill that ships a web component owns a surface, and the surface is
exactly one of two things:

- **`view`** — a reproducible artifact of a past invocation (the candles
  chart model). Appending a new instance per invocation is a *feature*:
  scroll back and the artifact is there, re-hydrated from the persisted
  snapshot.
- **`panel`** — a singleton, living surface that outlives invocations
  (a control panel). Re-invocation *updates it in place*; a stale
  historical snapshot that can still act is a *bug*.

The declaration is mandatory-in-spirit (undeclared defaults to `view`
for backward compatibility) and **binary — no mixed mode**. Two behaviors
means two components; a surface that is both immutable artifact and
living state is the incoherence that produced the original
repetition/stale-replay bugs. Almost every observed pain point was a
panel riding the view delivery channel.

### Mode contract

| Dimension | `view` | `panel` |
|---|---|---|
| Re-invocation | New instance (keyed by instance key) | Update-in-place + refocus, always |
| History block | Rehydrate the snapshot (reproduction is a feature) | History holds a reference, not the payload |
| Payload in context | Acceptable (small, bounded) | Must not ride the context window (`data_ref`/digest) |
| Replay safety | Harmless — pure render | Component tolerates replayed data idempotently; framework stops replaying live payloads |
| Close semantics | Per instance (✕, eviction) | Framework lifecycle verb; skill-initiated close is natural |
| Renderer | Appended/stacked instances | Singleton keyed by identity, brought to front |

### Identity: `panel_id`

The unified identity is the **component path** ChatManager already
builds (`/nexus/{vendor}/{bundle}/{component}/index.html` for Nexus
apps, `/user_skills/components/{component}/index.html` for user
skills). It is computed **backend-side, once**, and shipped in the
`renderNexus` payload — the frontend never re-derives identity by
path-splitting; vendor/bundle stays a routing concern, not an identity
one.

- `panel` → `panel_id = component_path` (singleton).
- `view` → `panel_id = component_path + "#" + instance_key`, where the
  instance key is the skill-declared `instance_key` field in the
  structured result (e.g. `"BTC-USD/1D"`), falling back to the raw
  query string.

### Skill-author obligations (reserved fields)

- **Declaration**: the `ui_mode` class attribute (`"view"` | `"panel"`)
  on the skill; validated at discovery by
  `capabilities.base.resolve_ui_mode` — unknown values drop the UI
  association and record a load error (fail-closed, never coerced).
- **Instance key (view)**: the reserved `instance_key` result field
  controls when a re-invocation updates an existing panel instead of
  appending a new one.
- **Skill-initiated close (panel)**: the reserved `close_panel: true`
  result field. The middleware extracts it from the data (it never
  reaches the component or the history payload) and ChatManager turns
  it into the `closeNexus` stream verb.

`instance_key` and `close_panel` are reserved field names: never use
them for skill-specific data (see AGENTS.md skill conventions).

- **view** components are stateless: render is a pure function of the
  received payload; instances are disposable.
- **panel** components are stateful and singleton: re-invocation
  mutates them (payload arrives via `postMessage` update, not reload);
  they must tolerate replayed/stale data idempotently; skill-initiated
  close goes through the framework verb, not ad-hoc renderer messages.

### Implementation map

- `ainara/framework/capabilities/base.py` — `UI_MODES`,
  `resolve_ui_mode` (discovery-time validation).
- `ainara/framework/chat_manager.py` — `nexus_skill_result` handling:
  `panel_id` computation, open-or-update keyed by `panel_id`,
  `closeNexus` verb.
- `ainara/framework/orakle_middleware.py` — extraction of reserved
  fields from skill results.
- `polaris` renderer — `renderNexus` open-or-update, CSS stacking for
  view instances, close channel.

### Related

- Design intent: [ui-philosophy.md](../guidelines/ui-philosophy.md)
- Windowing/ownership model:
  [polaris-windowing-model.md](polaris-windowing-model.md)
- Context/delivery channel (payload ceilings, `data_ref`): the
  orakle-context-attachments design, §6.8
- GitHub issues: #29 (surface-mode declaration), #30 (panel identity
  and close verb)

---

## Part III — Enablement: one mechanism, defaults as framework concept

There is exactly ONE enable/disable mechanism for skills, owned by the
capabilities manager (`framework/capabilities/enablement.py`); per-skill
config flags are retired (the retired `skills.builder.enabled` interim gate
is migrated away on startup). Effective state is computed on **every
discovery pass** — never seeded once — from two user lists and the per-class
factory default:

```
disabled = (id in skills.disabled)
           or (not skill.enabled_by_default and id not in skills.enabled)
```

- `skills.disabled` — the user's explicit off; wins over everything.
- `skills.enabled` — the user's explicit on; rescues a default-off skill.
- `Skill.enabled_by_default` (class attribute, base default `True`) — the
  FACTORY default, never runtime state. A skill ships default-off when its
  `run()` can cause effects not every user expects on first run (arbitrary
  codegen, file writes, command execution). Current default-off core skill:
  `tools_skillbuilder`.

Computing dynamically means a newly default-off skill in an update lands off
for existing installs too, while both lists keep respecting every past user
choice. Both lists are wizard-managed (finish step) and schema-backed
(`resources/contracts/framework.config.yml`).

Behavioral contract of a disabled capability:

- **Invisible, not refused.** It leaves the `llm` view — routing, the
  semantic-matcher candidate pool and the scheduler — so the assistant never
  sees or selects it. No crafted refusal copy exists anywhere; direct
  execution fails closed with the generic framework error. This costs zero
  routing bloat, which is also why "not really core" skills can stay in the
  core distribution as default-off instead of being demoted to Nexus apps.
- **Cheap re-enable.** Disabled capabilities remain loaded; toggling needs
  no restart.
- **Wizard disclosure.** Default-off skills render in the wizard's
  "off until you enable them" group with the author-written `advice` field
  (concrete, mechanical facts — "generates Python code and writes it into
  your skills directory", never "may be dangerous"). `advice` is guidance
  for the enabling decision, not a danger classification; per-operation
  authorization policy was deliberately NOT built (enablement is standing
  consent; the user's utterance is per-operation consent — see
  `docs/proposals/skills-enablement-unification.md` for the decision record
  and the #18 rescope).

Migration rule (config hygiene): when a per-skill flag is retired, a one-time
startup migration maps its true state into `skills.enabled` and REMOVES the
legacy key from the user's config (persisted write-back, idempotent — no
dead keys left behind).

---

## Part IV — Tier audiences

### The principle

**If a skill's outcome is more autonomous work, it belongs to the
assistant tier by default.** Spawning agents, plan executions or
authoring routines is a user-proxy act: one explicit, user-conscious
trigger at the top. Ordinary tools that run short-lived subprocesses
(command runner, file ops) are unaffected — the criterion is
autonomous work, not "spawns any process".

Exceptions (an agent legitimately spawning work) are made
*mechanically*: as deliberate changes to the skill's audience
declaration in code — visible in the tree, reviewable in a diff —
never as per-blueprint config.

### Declaration

- `Skill.audiences` class attribute; default
  `("conversation", "agent")` (both tiers).
- Reserved category directories make the common case self-evident,
  mirroring the `user_` namespacing (derivation, not parallel truth —
  no drift between name and visibility):
  - `skills/agent/` → id prefix `agent_` → **agents only**
  - `skills/assistant/` → id prefix `assistant_` → **conversation
    only**
- `hiddenCapability` keeps its absolute role (hidden from every tier;
  container skills).
- Enforcement is mechanical: the audience axis filters each tier's
  capability payload, and an id absent from a tier's payload is
  simply uncallable there (serving and guard mechanics:
  `orakle-routing.md`, "Tier audiences"). Patching cards ("avoid this
  if you are an agent") is the rejected alternative: prompt-resident
  discipline, drift-prone, leaked by every consumer that doesn't read
  it. Suppression is a **payload fact**, mechanically composed per
  consumer — never prompt language.

First migration and the case that produced the principle: the plans
verb map (`assistant_plan_builder` / `assistant_plan_conductor` /
`agent_plans`), recorded in `docs/proposals/plan-builder.md`.
