# Orakle routing reference

Technical reference for Orakle's request routing: how a user turn
becomes either one skill execution or one agentic process. Contract-level
documentation: what the rules are, where they live, and the invariants
that must hold. The skill-artifact contract itself (naming, `run()`,
structured returns) is [skill-standard.md](skill-standard.md); the
doctrine behind it is [orakle-skills.md](orakle-skills.md).

## The invariant

> **Every turn produces exactly one synthesis.** Multiple ORAKLE
> commands per turn remain forbidden. A skill may absorb a compound
> request only via internal steps returning one unified result;
> otherwise the agentic process synthesizes.

This replaces an earlier behavior that allowed several `<orakle>`
commands per turn. It failed structurally: each skill result was
interpreted immediately and independently, with prior *turns* as context
but not its *siblings'* results — multi-part answers were interpreted
split, not as a whole. The agentic loop restored coherence by
construction: one context, one final report. Encapsulated multi-step
skills give complex requests thorough treatment without threatening the
invariant: the iteration is internalized, the middleware sees ONE
result, interpretation happens once, whole.

## Tier taxonomy

The routing-relevant axis is **who sequences**, not step count:

| | System skill (encapsulated) | Agentic process (Bureau) |
|---|---|---|
| Sequencing | inside the skill's own contract | an LLM planner, between capabilities |
| Routing sees | one invocation → one result surface | N intents → progress surface → report |
| Scope | one capability, however internally complex | cross-capability coordination |
| Latency | in-process, sub-second → seconds | seconds → minutes |
| Result | one unified result | one report |
| Examples | "split this window", Deep Recall investigation | "research X, compare with our history, send report" |

The tier predates Deep Recall: "inner skills" (system skills) were
originally built for voice UI commands and went dormant in the OpenAPI
refactor (commit `fdc293c8`). They were later retired entirely (Deep
Recall was their last inhabitant and moved to a PyBridge REST surface
consumed by a regular Orakle core skill — see "Skill/REST split"
below): skills live only in Orakle, and PyBridge exposes backend
framework functionality as REST. The latency row survives as the
voice-first argument made structural: a fully voice-driven Polaris
requires imperative UI commands to route to skill execution, never to
an agent spawn.

### Tier contract (encapsulated skills)

- **Encapsulation, not a separate tier**: an encapsulated skill is a
  regular Orakle skill whose contract internalizes its steps — in
  effect at the skill level, not a middleware-level paradigm. One
  unified result surface; no own confirmation UX (framework policy —
  issue #18).
- **Encapsulation is mechanical internalization, not agentic**: the
  internalized steps are deterministic code, never a model loop. An
  LLM investigation loop is agent-tier machinery — the skill becomes
  a thin mechanical trigger into Bureau instead (see
  `orakle-skills.md` for the principle; the Deep Recall migration is
  recorded there as known debt, pending).

### Skill/REST split (system-skills retirement)

With Bureau in the picture, the in-process system-skill tier became a
duplicate skill surface: two paradigms, duplicated delivery code, and
capabilities invisible to the agent universe. The resolution:

- **Skills live only in Orakle.** Every routing candidate — including
  what used to be a system skill — is an Orakle skill reached through
  the ordinary selection flow; Bureau agents see it in the capability
  digest like any other skill.
- **PyBridge exposes framework functionality as REST.** When a skill
  needs a framework component that lives in PyBridge (e.g. the
  DeepRecallEngine and its corpora), PyBridge owns a REST endpoint for
  it and the Orakle skill consumes that endpoint. The engine-side
  contract is the skill-side transport; blocking calls are fine
  (bounded work, local service).
- **Infrastructure endpoints are framework facts**: no config key, no
  model-fillable parameter — a hardcoded local default plus an env
  override (`AINARA_PYBRIDGE_URL`) that the spawner may export if
  ports ever become dynamic.
- **Delivery generalizes instead of special-casing**: a skill-side
  `analysis` digest persists as a mechanical trail record (one unified
  marker, `_orakle_offload_digest_`) and an opt-in
  `interpretation_template` capability attribute lets a skill declare
  a domain-specific interpretation contract. No
  `if skill_id == ...` branches.

### Tier audiences (payload visibility)

Skills declare which LLM consumers may see and call them; the payload
each tier fetches is filtered mechanically, so a skill absent from a
tier's payload is simply uncallable there. Principle and declaration:
`orakle-skills.md` Part III. Mechanics:

- **Serving**: `/capabilities` carries an audience axis alongside the
  existing `view` parameter; the filter applies at the same predicate
  that applies `hidden`/`disabled` (`CapabilitiesManager
  .get_capabilities`). Bureau fetches the **agent** view for
  `global_capabilities`; PyBridge fetches the conversation view.
  Everything downstream self-corrects with zero changes: matcher
  candidates, capability digest, authoring roster — each consumes its
  tier's payload, so a hidden-from-agents skill never appears as
  plan-step vocabulary (and must not: plan steps execute in agent
  middleware, such a call would fail at runtime).
- **The scheduler stays unfiltered**: its job discovery and direct
  `run()` invocations go through the capabilities manager, not an
  LLM-facing view. Audience filtering lives in the serving layer for
  LLM-mediated consumers only.
- **Enforcement — the advertised menu is the callable menu**: the
  middleware rejects calls to capability ids outside its tier's
  payload (mechanical, one place — vocabulary is permission at tier
  level, the mirror of `allowed_skills` at the per-agent level).
  Direct `/run/{id}` REST calls remain a manual power-user surface
  (curl-level trust, unchanged).
- **`allowed_skills` cannot escalate across the tier boundary.**
  Blueprints narrow within a tier; they never widen across it —
  otherwise any blueprint would bypass the guard. Audience is
  authoritative; `allowed_skills` selects a subset of what the tier
  already grants.
- **Deliberately rejected: action-level audience filtering inside one
  skill.** It muddies pill-per-consumer (a skill serves one tier),
  requires annotation-convention surgery and per-audience description
  composition. Revisit only if a genuine single-skill multi-tier need
  appears.
- **Not issue #18**: this is tier *visibility*, not user-level
  authorization of dangerous operations. #18 is postponed
  indefinitely; the enablement flag is the consent fence. The static
  model is three layers: enablement (consent, wizard), audience
  (tier), `allowed_skills` (per-agent narrowing). If #18 ever
  revives, it composes on top — the audience guard already gives it a
  mechanical boundary to hook into.

## Routing rule: capability-first, agent-last

> If a single capability's documented contract covers the whole
> request — however many internal steps that takes — select it
> directly. The agentic process is for requests spanning multiple
> capabilities or requiring sequenced external actions.

A skill may absorb a compound request only if BOTH hold:

1. **Declared compound scope** — the card mechanically declares it (see
   `compound_scope` below). The claim must be explicit; inferred scope
   is what caused the silent-drop failures the old ALWAYS-agent rule
   guarded against.
2. **Unified output contract** — the skill's result synthesizes the
   parts into one structured result, not a bag of independent ones.
   This is the discriminator: "recall X and Y" → `deep_recall`
   qualifies (one digest by construction); "search the web for X and
   also Y" → `search_web` does not (per-query raw results; absorbing
   compound would resurrect split interpretation) → agent.

### Where the rules live (mechanical channels only)

- **Card payload, not template prose**: the skill's own card carries
  the routing rule (e.g. Deep Recall: "handles compound recall
  requests covering multiple topics or periods in a single
  investigation"). Versioned with the skill, present only when it is a
  candidate, cannot drift from hand-written text.
- **`compound_scope` class attribute** on `Skill` (default `False`,
  `ainara/framework/skill.py`), passed through the capabilities payload
  (opt-in; absent by default) and rendered by `format_skill_block`
  (`ainara/framework/orakle_middleware.py`) as a mechanical card line
  at full depth — the selection layer, which is the component deciding
  direct execution vs agent delegation. Every future voice-UI skill
  inherits correct routing by inheriting the attribute.
- **Generic template clarification** (`framework.chat_manager.
  orakle_select_and_params.mu`): `requires_agent` means *multi-
  capability coordination*, with the explicit exception that a skill
  whose card declares compound scope takes the whole request directly.
  Skill-agnostic; names no specific skill. This is load-bearing:
  `requires_agent=true` short-circuits skill execution
  (`orakle_middleware.py`), so a card rule alone can never win against
  a compound-ALWAYS instruction.
- **Matcher**: the skill's `matcher_info` must rank it into top_k
  (default 12) for its request shapes, including compound phrasings.
  Verified by evals; if dilution is observed, the lever is better
  `matcher_info` text — the surface that actually gets embedded — never
  a per-skill priority attribute. `embeddings_boost_factor` was removed:
  the intent-first tag contract (short, self-contained `query`
  attributes) is what keeps retrieval honest, and live-roster
  measurement showed the factor's "always candidate + sort first" tier
  degraded ordering (it forced `search_web` to rank 1 for every query,
  recall@1 2/14 → 12/14 without it). Routing priority is a framework
  concern, never a skill attribute.

No capability-specific code in the middleware. The middleware stays:
single skill execution, or delegate to agent.

## The main-model ability menu (capability digest)

The main conversation model sees capability IDs for nothing: its
`<orakle>` queries are pure natural language, and routing is ID-native
in Orakle (matcher + selection LLM). Feeding it an ID list was inert
inventory — and contradicted the stealth rule ("do not use terms like
tools, APIs, or skills"). Instead, the system prompt carries an ID-free
ability menu compiled from the capability payload by
`ainara/framework/capability_digest.py`:

- **Hash-gated generation.** The payload (ids, descriptions, parameter
  declarations incl. required/default) is hashed; on match the cached
  digest is reused, so the LLM compilation pass runs only when skills
  change. Cache: `<data dir>/capability_digest.json`, a MULTI-ENTRY map
  (payload hash → digest) shared by PyBridge (chat) and Bureau: the chat
  full payload and every blueprint's `allowed_skills` subset each get
  their own entry (same subset = same hash = cache hit), with
  read-merge-write so concurrent process startups cannot drop each
  other's entries and an oldest-first eviction cap. Versioned: bumping
  CACHE_VERSION is the protocol for compiler-rule changes.
- **LLM-compiled, mechanically validated.** The compiler receives lean
  cards (id, semantic description, fixed options) and must return JSON
  entries each declaring the capability IDs it covers. Validation
  gates (enforced mechanically, retried once, then fallback): full ID
  coverage, each ID covered once, no ID token in the rendered text, no
  mechanism talk (skill/tool/API), no ellipsis or "etc.".
- **Fixed-list rule.** Where a parameter declares a closed set
  (`Literal` → `one of: ...` in the payload), the digest lists EVERY
  value with `|` separators — closed by construction, so the model
  cannot infer unlisted options. Open-ended parameters get at most two
  examples phrased as "such as". Rationale: the model must mention
  these knobs inside the free-text query for the selection layer to
  map them (e.g. `search_type`, `recency`), but it must never guess
  option names.
- **Mechanical fallback.** Without the LLM (placeholder provider,
  failure, repeated validation breach) the menu degrades to a
  deterministic projection: first docstring sentence + required
  parameter names + complete fixed options. Degraded, never broken;
  never raises.
- **One menu for every consumer (2026-12-05).** Bureau agent system
  prompts render the same digest, compiled from the blueprint's
  `allowed_skills` subset — the assistant and the agents do identical
  Orakle work (state intents, carry the data the intent acts on), so
  one affordance menu serves both. The former lean, ID-native agent
  menu (`format_capabilities_menu`) is retired; ids remain
  selection-layer vocabulary everywhere. Parameter filling is the
  selection layer's job in both surfaces: the agent states intents in
  natural language and must decide WHAT a capability is for and WHEN to
  use it, not simulate parameter filling. Keep the annotations complete
  anyway: the selection LLM depends on them.

Design driver (Nov 2026): with the bare-ID hint, glm-5.3-flashx twice
announced a deep-recall intention and ended the turn without emitting
the `<orakle>` tag — the recall never dispatched. The digest gives the
main model a first-person affordance to map recall requests onto; the
systematic guard for the announced-but-not-dispatched failure mode
remains an open follow-up.

## Execution: command trace facts & budget-aware paging

Two framework-side mechanisms govern what a skill execution leaves
behind in the conversation (both in `orakle_middleware.py`; no skill
code, no new config keys):

### Command trace with mechanical result facts

Every regular-skill execution persists ONE trace line after execution
completes:

```
_orakle_command_trace_|system_fileread|read file content slice from specific offset|success=true|total_lines=949|next_offset=240|truncated=true
```

skill id + intent query + the result's mechanical scalar facts
(`_command_trace_chunk` / `_trace_result_facts`). Facts are shaped
mechanically: booleans, numbers and short strings only; bulk payloads
(dicts/lists, long strings, reserved bulk keys) never ride the trace.
Non-JSON results degrade to the intent-only line. The line is
history-bound: later turns read the facts and can fill follow-up
parameters from DATA — e.g. "continue reading" resolves to a concrete
`offset=next_offset` instead of re-reading from the start. It is never
spoken (silence beats a recording) and the forbidden-signals guardrail
kills model-authored imitations of the marker.

### The paging contract & the strategy ladder

A skill result may declare the PAGING CONTRACT — the mechanical fields
`offset`, `next_offset`, `total_lines`, `lines_returned`,
`truncated=true` and the bulk `content` (`system_fileread` is the
reference implementation) — declaring the slice is one page of a
larger payload and that re-invoking with `offset=next_offset` is
deterministic and side-effect-free. Note the wire shape: the `/run`
endpoint wraps every capability return as `{"result": <return>}`
(`capabilities/manager.py`); the middleware unwraps the envelope for
contract inspection and fact extraction and re-wraps on reassembly so
downstream keeps the shape it has always received. Contract presence
is the opt-in:
results without the exact field set are never re-invoked.

On seeing the contract, the middleware runs the strategy ladder
(`_maybe_assemble_paged_result`), decided on a mechanical full-payload
estimate derived from the first slice:

1. fits the interpretation budget → assemble completely (loop
   `next_offset` through the public contract — no bypass parameter,
   no skill knowledge of budgets), inline into one synthesis;
2. else fits the digestion model's input capacity (C2 bound) →
   assemble completely; the size-ceiling router offloads digestion of
   the WHOLE payload — never a silent partial;
3. fits neither, or `orakle.enable_agent_spawn` is off → no assembly:
   the single slice flows as before and the trace's `next_offset` fact
   lets the conversation page deliberately.

Assembly is all-or-nothing: a failed page, a shape deviation or a
budget overrun mid-loop aborts back to the single slice rather than
amputating silently. Agentic-mode consumers always keep the raw single
slice — the bounded observation IS the right unit for an agent loop.

Design drivers (Dec 2026, APPEN MSA session): the skill's 16KB slice
cap hid the true payload size from the router (a 63KB file could never
trip any ceiling), and `next_offset` died at the turn boundary — so
"continue reading from last offset" re-read from line 1. The skill
stays a deterministic pill serving bounded slices; every budget
decision lives framework-side where the windows and ledgers actually
are.

## Offload sizing & configuration

The offload path (strategy ladder step 2) routes payloads too big to
read inline to a bounded analysis agent instead. Advanced users can
override when it engages via `ainara.yaml` keys. All keys below are
schema-declared in `resources/contracts/framework.config.yml` and are deliberately
**not exposed in the setup wizard** — they are expert knobs; edit the
config file directly.

Background and design history: GitHub issues #26 (offload path) and #37
(sizing escalator, ratio-based trigger).

### The mental model

Three independent concerns, each with its own variable:

| Concern | Variable | Mechanism |
|---|---|---|
| Feasibility | payload vs usable window (mechanical) | C2 pre-card check, C5 budget guard |
| Quality boundary (inline vs digest) | payload-to-window **ratio** | C1 size trigger (derived) |
| Spend consent | provider metering | `spend_policy` consent card (metered providers only; local models never see a card) |

Every derived value starts from the same base:

```
usable_tokens = min(resolved_window, effective_window_cap) × (1 − reserve_pct/100)
```

The derivation reads the live backend, so it is per-model by construction —
switching to a model with a different window re-sizes everything without
touching config.

### The keys

#### `orakle.offload.trigger_share` (default `0.5`)

One share of the usable window bounds **all three** derived checks — the C1
size trigger (payload above this share of the usable window goes to
analysis), C2 digestion input feasibility, and the C4 bound on the returned
digest. Deliberately one key: the checks form one escalator, and independent
shares would re-create the independent-magic-numbers problem.

Raising it (e.g. `0.75`) makes the system tolerate proportionally bigger
payloads inline; lowering it makes analysis engage earlier.

#### `orakle.offload.raw_max_bytes` (default `0`)

**Optional lowering override** on the derived trigger, in bytes. The trigger
derives from the live window and this key only ever *lowers* it — a
"never route anything bigger than this to analysis" ceiling, not a per-model
setting. It cannot raise the trigger; `0` (default) disables it.

When no context window can be resolved at all, a built-in static fallback
(24 000 bytes) keeps the protective trigger alive; this key lowers that
fallback too.

#### `orakle.context.effective_window_cap` (default `128000`)

Effective-context ceiling in tokens. Long-context accuracy degrades well
before the advertised window (lost-in-the-middle; degradation even with
perfect retrieval; multi-hop reasoning suffers most), with advertised vs
effective context diverging beyond 128K–256K tokens. Every window-derived
budget assumes at most this many tokens regardless of the resolved window —
so on a 1M-token model, budgets (including the offload trigger) are computed
as if the window were 128K.

`0` disables the cap: expert override to push the limits and accept the
degradation.

#### Supporting keys

- `orakle.context.reserve_pct` (default `25`) — percentage of the window
  kept free (answer + follow-up headroom) in every derived budget.
- `orakle.context.chars_per_token` (default `3`) — conservative conversion
  used where token counts become bytes. CJK-heavy content is estimated with
  a denser, codepoint-sniffed rate at runtime; this key stays the Latin
  baseline.
- `orakle.offload.spend_policy` (`ask` / `allow` / `deny`, default `ask`) —
  consent posture for digestion runs on **metered** providers only. Local
  digestion runs under every policy with no card.

### Worked examples

**Local system, big-window model — "never bother me":**
nothing to do. Local models never see the consent card, and the derived
trigger (e.g. ~48K tokens on a 128K-effective window) already inlines
everything that comfortably fits.

**Be more conservative on a metered provider:**

```yaml
orakle:
  offload:
    raw_max_bytes: 24000   # never analyze anything bigger than this
```

**Trust a long-window model up to its degradation zone:**

```yaml
orakle:
  context:
    effective_window_cap: 200000   # accept degradation beyond 128K
  offload:
    trigger_share: 0.75
```

**Small-window model (8K):** defaults already protect you — the derivation
shrinks the trigger automatically (~3K tokens); no override needed.

### What the overrides do *not* change

- The C2 pre-card rejection (a payload the digestion model cannot possibly
  read is rejected with guidance — no card, no spend) and the C5 budget
  guard are mechanical and remain in force.
- The consent card stays mechanical (framework-computed facts, one-shot
  token); overrides change *when* it appears, never *how*.

## Regression tests

`scripts/evaluation/tests/agentic_routing.py` holds the adversarial
pairs (run through the evaluation harness, `scripts/evaluation/`):

- recall-only compound ("remember what we said about X last week and Y
  in March") → `skill_id=deep_recall`, `requires_agent=false`
- recall + action ("check what we agreed with Pablo, then email it") →
  `requires_agent=true`
- two web questions in one turn ("search X, and also Y") → agent
  (preserves the retired-behavior fix; `search_web` has no compound
  scope)
- single recall → direct skill; matcher top_k survival for compound
  recall phrasings

Candidate blocks are rendered via `format_skill_block` from the real
capability payload, so the eval cannot drift from what the production
selection prompt shows.

## Open follow-ups

Deliberately parked (no immediate need; each needs its own design
pass):

- **Delegation pre-recall reflex (A′)**: when a goal is delegated to
  Bureau, mechanically run the Deep Recall engine on the goal text and
  attach the digest to blueprint context as data (cheap vector
  pre-check gates the investigation; a "no relevant recorded history"
  line prevents the agent from hunting logs). Prompt stays untouched —
  framework reflex, not model judgment.
- **Bureau recall access (B2)**: expose a recall endpoint on PyBridge
  so Bureau agents can dig recorded history mid-task while PyBridge
  stays single corpus owner. Requires zero prompt changes (capability
  card does the teaching).
- **UI-command skill surface**: what a window-command system skill's
  `run()` needs beyond today's signature (window-manager channel,
  latency budgets) — Polaris-side design pass when the first voice-UI
  system skill lands.
