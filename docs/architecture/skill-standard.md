# The Project Ainara skill standard (v1)

This document is the **normative contract** for the skill tier: what a
skill artifact IS, what every skill author (human, contributor, or
LLM authoring into `user_skills.directory`) MUST produce for the
framework to accept it, and what the framework guarantees in return.
It states what MUST be true; `orakle-skills.md` states WHY (the
doctrine behind the rules); `orakle-routing.md` states how selected
skills are routed and synthesized. Where those pages and this one
overlap, this page is the contract of record for the skill artifact
itself.

**Nexus Apps are a superset of this standard**: every rule below
applies to skills inside a Nexus bundle, plus bundle-level contracts
(manifests, identity, namespaces, licensing) documented in
`docs/` (see "Related"). This page covers only the skill tier.

---

## 1. Compatibility policy

The standard is versioned. The version number appears in the title
and governs every skill shipped against it.

- **Additive changes extend `v1.x`** and never invalidate existing
  skills: a new optional field, a new SHOULD, a new reserved name
  (from the moment of reservation), or a new permitted shape. Old
  skills remain conformant; consumers MUST tolerate artifacts written
  against any earlier `v1.x`.
- **Breaking changes require `v2`**: anything that would make an
  already-conformant skill non-conformant (renaming or repurposing a
  required field, tightening a MUST, removing a permitted shape). A
  version bump MUST state a migration path for existing skills.
- Skills are valid unless superseded: conformance is judged against
  the standard version the artifact was written for, not retroactively
  against later versions.

---

## 2. Normative language

The key words MUST, MUST NOT, SHOULD, SHOULD NOT, and MAY are to be
interpreted as in RFC 2119.

---

## 3. Artifact layout

A skill is **one `.py` file** (MUST) — self-contained, carrying its card,
description and behavioral rules in the module itself — plus, optionally,
one UI component directory.

### 3.1 Locations

| Tier | Location |
|---|---|
| Core skills | `ainara/orakle/skills/<category>/<name>.py` |
| User skills | `<user_skills.directory>/<category>/<name>.py` (the namespace path is the category subdirectory) |
| Nexus apps | inside the bundle payload, under the app's namespace (superset — see Nexus docs) |

### 3.2 Naming (MUST)

- **Category (namespace)**: one lowercase word, `[a-z][a-z0-9]*` —
  letters and digits only, no underscores or hyphens. This is what
  makes the capability id split back unambiguously.
- **Skill name**: `[a-z][a-z0-9_]*`.
- **Class name**: derived from the namespace path —
  `shopping/supermarket.py` → class `ShoppingSupermarket`; the
  capability id is derived from the class name (`user_shopping_supermarket`
  for that user skill; core skills get no prefix, Nexus apps get their
  app namespace). The class name MUST therefore match the path.
- A new skill's namespace MUST NOT shadow an existing module
  (`namespace_conflict` check at scaffolding time).

### 3.3 SKILL.md (retired for core skills)

Skills are SELF-CONTAINED: one Python module carrying everything — card,
description, behavioral rules — self-documenting by construction. The
`.SKILL.md` sibling document was an inherited contributor-era convention,
not a framework design decision, and was removed from the core skills
(2027-01-02): nothing in the runtime ever read it (not discovery, not the
capabilities manager, not selection), and its content duplicated what
already lives in the module — the docstring is the semantic contract,
`matcher_info` is the routing card, the annotations are the parameter menu.
Duplicated text is the drift class §4.2 warns about, and every contract
change had to be made twice.

Core skills MUST NOT ship a `.SKILL.md`. User-space tooling (the skill
scaffolder) may still generate one as a convenience artifact for user
skills — harmless precisely because nothing in the framework reads it —
but it is not part of the artifact contract and the annotations always
win when they disagree.

---

## 4. The class contract

Every skill MUST subclass `ainara.framework.skill.Skill` and MUST call
`super().__init__()` in its own `__init__` (discovery warns when it is
skipped; `_PROPERTIES` validation runs there and raises
`SkillConfigurationError` on invalid configuration).

### 4.1 Required members (MUST)

| Member | Contract |
|---|---|
| `run()` | The execution entry point. See §5. |
| `matcher_info` | The routing text used by Orakle's semantic matcher. Its FIRST paragraph is what candidate matching sees — lead with what the skill does, not with internals. A trailing `Keywords:` line SHOULD list trigger vocabulary. |
| Class docstring | The SEMANTIC contract: what the skill is for, behavioral rules the LLM must respect, parameter semantics the model cannot guess, hard limits, and what is deliberately NOT implemented. Surfaced as `Description:` in selection prompts and to users in the wizard — keep it honest and compact. |

### 4.2 Parameter facts are mechanical (MUST NOT hand-enumerate)

`run()` parameter names, types, allowed values and defaults MUST be
declared via `Annotated[...]` descriptions and `Literal` types on the
`run()` signature. They are advertised mechanically from the
capability payload. The docstring MUST NOT duplicate parameter
enumerations — duplicated text drifts, and a stale name
teaches the LLM to call the skill wrong.

- Dynamic value sets (e.g. an engine pool) MUST be exposed as a
  `Literal` or an annotation description rebuilt at `__init__` time.
- For multi-action skills (one `run()` dispatching on an `action`
  parameter), the ACTION parameter's annotation is the action
  contract: enumerate every action there with its requirements
  (reference implementation: Ataria's `crypto/tradingaccount.py`).

### 4.3 Class attributes (declared opt-in)

| Attribute | Default | Meaning |
|---|---|---|
| `ui_mode` | `"view"` | Surface mode for skills shipping a component: `"view"` (reproducible artifact) or `"panel"` (singleton living surface). Binary; unknown values fail closed at discovery. Contract: `orakle-skills.md` Part II. |
| `audiences` | `("conversation", "agent")` | Tier visibility (doctrine: `orakle-skills.md` Part IV; mechanics: `orakle-routing.md`, "Tier audiences"). The reserved `agent/` / `assistant/` category directories DERIVE it — explicit declaration only matters on neutral ground. |
| `compound_scope` | `False` | Declared (never inferred) claim that the skill's documented contract covers multi-part requests. |
| `interpretation_template` | `None` | Template replacing the generic command-interpretation one when the result is worded into speech. |
| `enabled_by_default` | `True` | FACTORY default only, never runtime state. Set `False` when `run()` can cause effects not every user expects on first run (codegen, file writes, command execution). |
| `advice` | `None` | Author-written guidance for the enabling decision: concrete mechanical facts ("generates Python code and writes it into your skills directory"), never generic danger language. |
| `hiddenCapability` | `False` | Excluded from LLM-visible surfaces, can be set at runtime. |
| `default_schedule` | `None` | Scheduler entry. |
| `required_data` | `{}` | Declared external dependencies. |
| `_PROPERTIES` | `{}` | Wizard/assistant-exposed configuration (`ConfigurablePropertiesMixin`), validated eagerly at `__init__`. |

---

## 5. The `run()` contract

### 5.1 Determinism (MUST)

`run()` is deterministic and mechanical: same inputs → same execution
path. It MUST NOT embed an LLM loop; a capability needing multi-turn
model reasoning belongs to the agent tier, with the skill as a thin
mechanical trigger (doctrine: `orakle-skills.md` Part I). Facts the
model must state (counts, sizes, costs, dates) MUST be
framework-computed and shipped in the result payload — never computed
or stated by the model.

**Trigger, never replicate.** The loop rule generalizes: a skill —
and the engine behind it — MUST trigger existing framework services
(Bureau agent tier, chat_manager, memories, scheduler, notification
pipeline) rather than re-implement their concerns. Machinery that
duplicates a framework responsibility (agent loops, routing, memory,
scheduling, consent) is a violation even when it lives outside
`run()` — e.g. in a backing engine the skill relays to. Before growing
such machinery, the question is whether the framework already owns
the concern; if yes, call it and return its receipt
(`orakle-skills.md` Part I, "The generalization").

### 5.2 Structured returns (MUST)

- Success: `{"success": True, "result": <payload>}`.
- Failure: `{"success": False, "error": <message>}` — return it, do
  not raise, so the agent can explain the failure to the user.
- The payload carries all facts the response needs, including the UI
  view payload for component-backed skills.
- Errors SHOULD be actionable prose describing what to change, not
  tracebacks.

### 5.3 Async and blocking I/O (MUST)

- `run()` MAY be `async def` or plain `def`; the framework accepts
  both.
- Blocking network or disk I/O inside an `async run()` MUST be wrapped
  in `asyncio.to_thread` (or an async client) so the server loop never
  stalls.

### 5.4 Persistence (MUST)

All persistent data MUST live under the tier's data directory:

- Core skills: `get_data_dir()/` (e.g. `get_data_dir()/trading_lab/`).
- Nexus app skills: `get_nexus_app_data_dir()` — resolves
  `<data>/nexus/.data/<vendor>.<bundle>/`. `get_data_dir()` is
  FORBIDDEN inside Nexus app modules.
- User skills: under the user-skills data area via `get_data_dir()`.
- Nothing is persisted outside these directories.

### 5.5 Authorization (MUST NOT)

Skills MUST NOT implement their own confirmation UX, gating or
sandboxing. Authorization for sensitive operations is a framework-level
policy (issue #18); until that system exists, power-skills just ship
disabled by default (`enabled_by_default = False` + `advice`), never
self-gated.

---

## 6. UI components (Nexus Skills)

A skill MAY ship a web component: `_components/<ClassName>/` at the
user-skills root (or the app's component layout for Nexus), containing
`index.html` (required), and more files like `script.js`, `style.css`.
Components are matched to the skill by class name and MUST be strictly
presentational:

- They receive the skill's structured result via
  `postMessage` → `render(data)` — nothing else.
- They MUST NOT perform their own API access. All state changes flow
  through the skill, so auth/budget/guard logic stays in one
  auditable place.
- Surface-mode obligations (`ui_mode`, `instance_key`, `close_panel`,
  replay tolerance) are contracted in `orakle-skills.md` Part II.

---

## 7. Reserved result-field names (MUST NOT repurpose)

The following field names in the structured result are reserved by the
framework and MUST NOT be used for skill-specific data:

| Field | Meaning |
|---|---|
| `instance_key` | (view-mode UI) controls when a re-invocation updates an existing panel instead of appending a new one. |
| `close_panel` | (panel-mode UI) `true` asks the framework to close the skill's panel; extracted before delivery. |
| `analysis` | Skill-side digest payload; travels only on the model channel, stripped from render/history. |
| `artifacts` | Mechanical artifacts (file paths, URLs) the interaction *produced* — the framework renders them as a clickable section in chat history; extracted before delivery — never model-worded, never spoken. Entries are strings or `{"url"|"path": ..., "label": ...}` objects (skill labels render verbatim; the framework owns the fallback rendering). |
| `sources` | Candidate reference URLs (search results, documentation) the answer *draws on* — model-curated: candidates are injected into the interpretation prompt as mechanical data, the model returns a terminal `[[sources: N]]` selection line (stripped from the stream by the framework), validated ⊆ candidates (anti-fabrication, fail to silence) before the record is written. |
| `_surface` | Internal routing field (e.g. `file_listing`); never skill data. |

---

## 8. Conformance checklist

A quick mechanical audit — every line is a rule from §3–§7:

- [ ] One `.py` in a valid category subdir; names match §3.2 patterns; class name matches the path.
- [ ] Subclasses `Skill`; `super().__init__()` called.
- [ ] `run()` + `matcher_info` + semantic class docstring present.
- [ ] All parameters declared with `Annotated[...]`; closed value sets in `Literal`; no parameter enumeration in the docstring.
- [ ] Deterministic `run()`: no LLM loop inside; facts framework-computed.
- [ ] Structured returns; failures returned as `{"success": False, "error": ...}`, never raised.
- [ ] Blocking I/O wrapped in `asyncio.to_thread` inside `async run()`.
- [ ] No embedded LLM/agent loop; framework machinery is triggered, not re-implemented (§5.1).
- [ ] Persistence only under the tier's data directory.
- [ ] No self-implemented confirmation/gating UX.
- [ ] Component (if any): presentational only, matched by class name, `ui_mode` declared, reserved fields untouched.

---

## Related

- Doctrine (why): [orakle-skills.md](orakle-skills.md)
- Routing mechanics: [orakle-routing.md](orakle-routing.md)
- Meta-search engine pool (an example of the standard applied to
  pluggable sub-artifacts): [meta-search.md](meta-search.md)
- Nexus superset (bundle-level contracts): Nexus sections of
  `AGENTS.md` and `docs/` (manifest identity, install protocol,
  pack pipeline).
- Skill scaffolding implementation: `ainara/framework/skill_scaffolder.py`
