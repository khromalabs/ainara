# AGENTS.md

This file provides guidance to AI coding agents when working with code in this repository. It follows the [agents.md](https://agents.md) convention; `CLAUDE.md` is a symlink to this file for tools that only look for that name.

## Project Overview

**Ainara** is a modular, local-first AI companion framework. It follows a client-server architecture with four main components:

### UPDATED:
- **Polaris** – Electron desktop frontend (system tray app, rich chat UI)
- **Orakle** – Flask REST API backend that hosts the skills/tools system and manages LLM routing
- **PyBridge** – Flask REST API backend that exposes the Python backend functionality (Chat Manager, GREEN Memories=long term dynamic context memory system, meaning: Generatively Reinforced Evolving Embeddings Network, Faster Whisper STT and Kokoro TTS interfaces, Orakle Middleware for client side execution of skills, etc)
- **Bureau** – Agents and Agents orchestration plan server.

Plus **Nexus Apps**: third-party bundleable skill/UI applications (see the "Nexus Apps & Subscriptions" section below). Polaris ships as a single fully open-source edition; there is no edition/wallet gate — licensing exists only per-Nexus-bundle.

## Design Philosophy & Goals

These principles are the reasoning behind past decisions; keep them in mind
before proposing changes that cut against them.

### Polaris is end-user first
- Polaris is a final-user-oriented desktop application. The setup **wizard is
  the canonical configuration surface** — new user-facing capabilities (e.g.
  installing curated skills) belong there, not in a terminal. A user-facing CLI
  is deliberately out of scope; any developer tooling should be built on top of
  the underlying service APIs (Orakle/PyBridge), never as a second primary
  interface.

### Local-first, user-authoritative
- Everything runs locally; the user is the authority on their own machine.
  Do not add sandboxing or gate features behind accounts.
- **Authorization for sensitive operations is a framework responsibility, not
  a per-skill one.** Whether a potentially insecure operation (e.g. generating
  and writing code) prompts per operation, is allowed by default, or is
  entirely restricted is a user-level policy — being designed in Github issue #18
  (core authorization/policy system), not logic embedded in individual skills
  (skills must not implement their own confirmation UX: it would be both
  inconsistent across skills and unskippable for users who opt out).
- Until that policy system exists, powerful meta-skills ship **disabled by
  default** behind a config flag (e.g. `skills.builder.enabled: false`) so
  they can land and be reviewed without being exposed ungated.

### Nothing the assistant says is pre-recorded
- Ainara is a purely conversational system, felt as a live interaction.
  Any sentence that reaches the user as assistant speech must be generated
  in context (query, conversation history window, session language, tone).
  The canonical pattern is the selection-time `skill_intention` sentence:
  the same mechanical event becomes natural conversation because it is
  composed with the conversation in context. A fixed/localized string in
  the conversation stream is a pre-recording — unacceptable, including as
  a fallback; when generation fails, **fail to silence** and let the
  mechanical surface carry the information. Silence beats a recording.
- Mechanical composition is reserved for UI *surfaces* (card titles,
  button labels, estimate lines, receipt pills), never speech. Even inside
  generated speech, **facts stay mechanical**: sizes, costs and counts are
  framework-computed and injected into the generation prompt as data —
  the model words the truth, it never computes or states numbers itself.

### Tiered skills model (decided in Github issue #17 — resolved via the
Nexus market model; the separate curated-skills repo was discarded)
- **Core skills** (`ainara/orakle/skills/`) must be universally useful: *would
  virtually every user expect it to just work on first run?* If not, it
  belongs outside core — as a Nexus App or in the user's own directory.
- **Core bloat directly degrades routing**: every discovered skill is a
  semantic-matcher candidate for every query. Keep core small.
- **Audience principle** (tier visibility doctrine,
  `docs/architecture/orakle-skills.md` Part IV): if a skill's outcome
  is more autonomous work (spawning agents, plan executions, authoring
  routines), it belongs to the assistant tier by default — a
  user-proxy act, one explicit user-conscious trigger. Exceptions are
  code-declaration changes (the `audiences` attribute), never
  per-blueprint config.
- **User skills** live in `user_skills.directory` (LLM-generated skills also go
  there — never into core). Capability-id prefixes (`user_`, Nexus apps use
  their own namespace) guarantee no collision with core ids by construction.
- **Nexus Apps** are for complex bundles (UI components, licensing,
  multi-capability apps). One skill file → skill tier; more than
  that → Nexus.
- **Encapsulated skills** are a contract, not a separate tier: a regular
  Orakle skill whose documented contract internalizes its steps and
  returns ONE unified result surface. Routing is capability-first,
  agent-last: a skill whose card declares `compound_scope` absorbs
  multi-part requests directly; the agentic process handles only
  multi-capability coordination. Every turn produces exactly one
  synthesis — see `docs/architecture/orakle-routing.md`. When a skill
  needs a framework component owned by PyBridge (e.g. the Deep Recall
  engine), PyBridge exposes a REST endpoint for it and the Orakle core
  skill consumes it — skills live only in Orakle; the former in-process
  "system skills" tier was retired.

### Skills are deterministic pills (the app heritage)
- Pre-AI programs were designed towards humans; skills are the same
  species of artifact designed towards AI on purpose — pills of logic
  whose consumer is a model (annotations are the form fields, the
  semantic docstring is the manual, structured returns are the
  response surface). Full statement: `docs/architecture/orakle-skills.md`.
- The structural consequence: a skill's `run()` is deterministic and
  mechanical — same inputs, same execution, facts framework-computed —
  and NEVER embeds an LLM loop. Agentic sequencing is agent-tier
  machinery (`framework/agent`, Bureau); a capability that needs
  investigation becomes a thin mechanical skill that triggers an
  agent routine, and a mechanical validator owns the anti-fabrication
  contract (digest citations ⊆ ids actually returned by skill
  results).
- This is not a style rule: duplicating the agent core per skill
  re-creates the parser/protocol failure class with every bespoke
  protocol (Deep Recall 2026-11-30 case study and pending refactor in
  the doctrine page's known-debt register, `orakle-skills.md`).

### Skill conventions

The normative skill-artifact standard (layout, naming, `run()` contract,
reserved names, conformance checklist) is
`docs/architecture/skill-standard.md` (v1) — the rules below summarize
it; the standard is the contract of record.

- One skill = one self-contained `.py` module — card, description and
  behavioral rules live in the code (docstring = semantic contract,
  annotations = parameter menu); core skills carry no `SKILL.md`
  (user-space scaffolding may still generate one, harmless — nothing in
  the framework reads it). Structured returns (`{"success": bool, "result"|"error"}`),
  quality `matcher_info` (it drives routing), and all persistent data under
  `get_data_dir()` (core skills) or `get_nexus_app_data_dir()` (Nexus apps —
  resolves `<data>/nexus/.data/<vendor>.<bundle>/`, mirrors the `.apps` code
  layout, and is safe to call from inside app modules, unlike `get_data_dir()`
  which is forbidden there) — never outside it.

### Where skill information reaches which LLM
- Parameter facts (names, types, allowed values, defaults, per-action
  semantics) live in the `run()` annotations — `Annotated[...]`
  descriptions and `Literal` types — and are advertised MECHANICALLY
  from the capability payload. Never hand-enumerate parameters in the
  docstring: duplicated text drifts (a stale name teaches the LLM to
  call the skill wrong), and matching names come from the annotations.
  Dynamic value sets (e.g. an engine pool) belong in a `Literal` or
  annotation description rebuilt at `__init__` time.
- The Orakle selection LLM (per invocation) sees a block derived via
  `format_skill_block()`: semantic docstring as `Description:`, first
  `matcher_info` paragraph, and the parameters from the annotations
  (full depth).
- The main conversation model (Polaris chat) AND Bureau agents see the
  SAME ID-free ABILITY MENU compiled from the capability payload by
  `framework/capability_digest.py`. It is the single menu for every
  consumer: agents get a digest compiled from their blueprint's
  `allowed_skills` subset (the cache is a map keyed by payload hash, one
  entry per distinct skill combination; the full-set digest is just the
  "*" case). Entries name required parameters ("requires: x, y") and
  preserve hard limits/prohibitions from the semantic contract
  verbatim; agents still only state intents in natural language — the
  selection layer fills parameters. Fixed enumerations (`Literal`) are
  listed COMPLETELY and closed (no "…"/"etc."); open parameters get at
  most two "such as" examples. See `docs/architecture/orakle-routing.md`.
- The class docstring is the SEMANTIC contract: what the skill is for,
  plus behavioral rules the LLM must respect — not just in code:
  parameter semantics the LLM can't guess (e.g. "quantity 0 removes"),
  hard limits (e.g. "every write enforces a spending cap, fails
  closed"), and what is deliberately NOT implemented (e.g. "checkout
  stays manual") so the agent frames expectations correctly. It is
  embedded for semantic routing (`matcher_info` drives candidate
  matching), shown as the `Description:` line in selection prompts, and
  surfaced to users in the wizard — keep it honest and compact. For
  multi-action skills (one `run()` dispatching on an `action`
  parameter), the ACTION PARAMETER's annotation is the action contract:
  enumerate every action there (`'buy': ... requires ...`, ...),
  following the reference implementation: Ataria's
  `crypto/tradingaccount.py`.
- Declare `run()` parameters with `Annotated[...]` descriptions — that is
  how the LLM learns to fill arguments. Return structured errors
  (`{"success": False, "result": msg}`) instead of raising so the agent can
  explain the failure to the user; wrap blocking network I/O in
  `asyncio.to_thread` inside `async run()`.
- Skills with a UI component declare their surface mode with the
  `ui_mode` class attribute (`"view"` default, or `"panel"` for a
  singleton living surface — see `docs/architecture/orakle-skills.md`).
  View-mode skills may set the reserved `instance_key` field in their
  result to control when a re-invocation updates an existing panel;
  panel-mode skills may set `close_panel: true` to ask the framework to
  close their panel. These field names are reserved: never use them for
  skill-specific data.

### User skills & skill UI components
- User skills live under `user_skills.directory` in category subdirs
  (`shopping/supermarket.py`); the class name is derived from the namespace
  path (`shopping/supermarket.py` → class `ShoppingSupermarket`) and the
  capability gets the `user_` prefix at discovery.
- A skill can ship a web component: `_components/<ClassName>/` at the
  user-skills root (`index.html`, `script.js`, `style.css`), matched to the
  skill by class name. Components are strictly presentational — they
  receive the skill's structured result via postMessage → `render(data)`
  and must never do their own API access; all state changes flow through
  the skill so auth/budget/guard logic stays in one auditable place.
- Shared Python dependencies go in `requirements.txt` at the user-skills
  root; the provider installs them at startup (prefer the framework venv
  itself — a separate per-skills interpreter is usually redundant).

### Config hygiene
- Key names must mean what they say (`logging.rotation.max_size_mb` is real
  megabytes — issue #14 is the cautionary tale). Prefer correctly-named
  canonical keys; when renaming, keep a fallback to legacy keys.

### Polaris frontend (renderer) gotchas
- All component UI lives in a shadow root: a `document`-level listener sees
  events retargeted to the custom element host, never to inner elements.
  Guards that match on `e.target` must attach to `this.shadowRoot` or use
  `e.composedPath()[0]`.
- `set-state-before-await`: async event handlers that flip UI state (e.g.
  `isRecording` on PTT keydown) must set the state synchronously before any
  `await`, or a fast complementary event (keyup) lands in the gap and is
  dropped.
- Mouse capture on the transparent windows is gated by
  `setIgnoreMouseEvents` (ChatDisplay captures only in typing mode); CSS
  `pointer-events` alone does not make an Electron window click-through.
- Debugging workflow: run with `AINARA_LOG_ELECTRON=1` — renderer
  `console.log` lines are captured (with `file:line`) into
  `/tmp/electron.log`; instrument state transitions with a `[Tag]` prefix,
  reproduce, read the trace. Details:
  `docs/architecture/polaris-windowing-model.md`.

### Repo conventions
- `docs/` holds tracked, shareable documentation and proposals; `notes/` is
  the gitignored home for local working notes.
- Proposals are for LONG-TERM work only: an idea earns a `docs/proposals/*.md`
  draft (status header, motivation, design sketch) only when it spans multiple
  sessions or needs coordinated steps. Everyday fixes, small refactors and
  single-session changes NEVER get a proposal — just do them (a commit message
  or code comment is enough of a record). A GitHub issue is opened only when a
  proposal moves toward implementation and becomes the canonical
  discussion/decision record from then on; the proposal is updated to mirror
  the agreed decisions back.
- Proposal hygiene: `docs/proposals/` holds only ACTIVE designs, never
  history. When a proposal materializes in an implementation, either (a) its
  durable content — decisions, contracts, architecture — is folded into the
  appropriate `docs/` pages (e.g. `docs/architecture/`) with cross-references
  updated, and the proposal file is deleted, or (b) if nothing durable remains,
  it is simply deleted. An implemented proposal left in place is a corpse;
  prune it in the same change that implements it. Abandoned proposals that
  will not be pursued are deleted too (git history remembers them).

## Branching, PRs & Releases

- Development happens on per-minor-version dev branches named
  `dev<major><minor>` (e.g. `dev012` hosts all 0.12.x work — 0.12.0,
  0.12.1, ...); `master` holds the last published state.
- Contributions go through GitHub pull requests against the current dev
  branch.
- Version metadata is only bumped at public release time, so it can lag
  behind the active dev branch (e.g. the code may still read 0.11 while
  work happens on `dev012`). Do not "fix" version mismatches across inner
  references unless explicitly asked.

### Commit messages

Follow the Linux-kernel convention, not conventional commits: no
`feat(...)`/`fix(...)`/`chore(...)` type prefixes, no parenthesized
scopes. Start the subject with the name of the touched subsystem or
component, followed by a lowercase, imperative summary of the change:

```
polaris: deterministic ChatDisplay/ComRing z-order in document view
orakle: vertical search types are engine-exclusive
```

- Pick the subsystem from the top-level area of the change (`polaris`,
  `orakle`, `pybridge`, `bureau`, `nexus`, `docs`, `scripts`, ...). For
  narrowly-scoped changes a finer path-like prefix is fine
  (`orakle/skills/search: ...`).
- Subject: ~50 chars when reasonable, no trailing period, imperative
  mood ("fix", not "fixed"/"fixes").
- Reference GitHub issues in the subject when applicable (`(... #22)`)
  or in the body (`Closes #22`).
- If the body explains *why* rather than *what*, it earns its place;
  otherwise the subject alone is fine.
- Do not rewrite or rebase existing commits to this format — it applies
  to new commits only.

## Installing Python+Node Dependencies

One-shot, idempotent bootstrap (creates `.venv`, installs Python + Node deps, downloads the Kokoro TTS model files into `resources/tts/models/` (~354 MB; see `scripts/fetch_models.py`) and the Playwright Chromium browser (~170 MB, the webpage skill's default rendering path), installs `ainara` in editable mode; safe to re-run):

```bash
npm run setup                 # cross-platform (Linux/macOS/Windows)
# or directly: bash scripts/bootstrap.sh / scripts\bootstrap.cmd
```

Manual equivalent, if needed:

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install -e .   # Install ainara package in editable mode
npm ci
```

Venv location: `.venv` by default; override with `--venv-dir` / `AINARA_VENV_DIR`. A legacy `venv/` directory is still detected by Polaris and `scripts/services.py`.

### Dependency guard (source checkouts)

After `git pull`, new entries in `requirements.txt` are installed
automatically on the next service start: the requirements guard
(`ainara/framework/requirements_guard.py`, invoked from
`ainara/framework/__init__.py`) compares a digest of
`requirements.txt` against one recorded in the venv and runs
`pip install -r requirements.txt` once on mismatch, followed by a
Playwright Chromium browser download (the browser binaries are a
separate artifact pip does not manage), serialized by a
venv-level lock file (Polaris spawns orakle/pybridge/bureau in
parallel). Bootstrap records the digest at install time. Escape
hatch: `AINARA_SKIP_REQUIREMENTS_GUARD=1`. Fail-open: if pip fails,
startup continues and the real ImportError names the missing
package; the next start retries. If the browser download fails the
digest is not recorded either, so it retries on the next start and
the webpage skill surfaces an actionable error meanwhile.

## Running the Frontend (Polaris)

```bash
npm start             # source mode (AINARA_USE_SOURCE=1); default for development
npm run start:bundle  # boot against the packaged PyInstaller executables

# Build for current platform
npm run build

# Platform-specific builds
npm run build:linux
npm run build:win
npm run build:mac
```

Both start scripts spawn the Electron binary DIRECTLY (no npm wrapper layer),
which keeps signal delivery (Ctrl+C) reliable and avoids orphaned backend
services from wrapper-layer teardown races. First boot launches the graphical
setup Wizard, which handles the remaining configuration.

Ideally the services are managed straight from the Electron frontend, which integrates better mechanisms to check services health (services will auto finish if the health starts, and then stops) the Frontend manager also can respawn services if detects a service shutdown.

Otherwise the application attempts to use the packaged service executables with PyInstaller (see below).

## Running the Sentinel scheduler script

An alternative way to run the backend services with no UI frontend for scheduled agentic jobs

```bash
# Start Buraeau+Orakle
scripts/scheduler.py

# stop all services
(press Control+C to quit)
```

The services script handles virtualenv activation, health-check polling, and log tailing (same log directories as Polaris).

## Running Tests

There is no unified test runner. Tests are individual scripts:

```bash
# Nexus state check (submodule pins, discovery, payload, pack prereqs)
bash scripts/nexus_state_check.sh

# Nexus licensing seam + installer protocol gates (offline)
# (these require the private licensing core — expected to fail from a public checkout)
python scripts/test_nexus_licensing.py
python scripts/test_nexus_installer.py

# Closed licensing core suite (private checkout; 21 offline checks)
python <licensing-checkout>/tests/test_auth_core.py

# Full protected pack run is the pack pipeline gate (see the bundle
# repo's notes/pack_and_install.md)

# Middleware/integration tests
python scripts/evaluation/tests/test_orakle_middleware.py

# Component-level tests
python scripts/test_kokoro_tts.py
python scripts/test_capability_digest.py
python scripts/test_coinmarketcap.py
python scripts/other/test_stt.py
python scripts/other/test_cuda.py
```

`nexus_state_check.sh` anchors (EXPECT_GITLINK etc.) must be advanced
with every submodule pin commit — a RED state check blocks further work.

## Linting

Run the linters on any files you modified before finishing:

```bash
# JavaScript (Polaris, scripts) — flat config in eslint.config.mjs
npx eslint <changed .js files>

# Python — config in .flake8
flake8 <changed .py files>
```

There are no lint npm scripts; invoke the tools directly as shown.

## Building Standalone Executables

```bash
scripts/build
# or alternatively:
python scripts/_build.py
# or directly:
pyinstaller scripts/pyinstaller/servers.spec
```

## Architecture

### Request Flow

1. **Polaris** (Electron) sends user input → **Pybridge** REST API
1. **Pybridge** via `OrakleMiddleware` → **Orakle** REST API
2. **Orakle** routes via `CapabilitiesManager` → selects skill(s) and LLM(s)
3. Skills execute and return structured results → Orakle synthesizes response
4. Response is sent back to Polaris for display

### Key Source Directories

- `ainara/framework/` – Shared core infrastructure:
  - `agent/core.py` – Autonomous agent loop (Think → Act → Observe)
  - `chat_manager.py` – LLM conversation orchestration
  - `chat_memory.py` / `green_memories.py` – Persistent memory (SQLite + ChromaDB)
  - `config.py` – YAML config management with platform-specific paths
  - `mcp_client_manager.py` – Model Context Protocol integration
  - `orakle_client.py` / `orakle_middleware.py` – Client-side Orakle communication
  - `pybridge.py` – Bridge server between frontend and Python backend
  - `nexus_apps.py` – Bundle payload resolution + namespace registration (stdlib-only)
  - `nexus_licensing.py` – Subscription licensing seam + manifest identity verification
  - `nexus_installer.py` – Name-addressed remote install (protocol v0)
  - `capabilities/nexus.py` – Nexus skill discovery
  - `skill.py` – Base `Skill` class all skills inherit from
  - `template_manager.py` – Mustache (`.mu`) prompt templates

- `ainara/orakle/` – Backend server:
  - `server.py` – Flask app entry point; exposes `GET /health` and `PUT /config`
  - `skills/` – Skill plugins organized by category:
    - `search/` – Meta-search (see `docs/meta-search.md`): `SearchWeb`
      fans queries out to a pluggable engine pool (`search/web_engines/`,
      one `SearchEngineBase` subclass per module, auto-discovered).
      Engines are also user-contributable via
      `search.web.user_engines_directory` (same contract, same config
      convention `apis.search.<module name>`). Engine-declared
      specialties become dynamic `search_type` values; vertical types
      are engine-exclusive. Per-engine settings under
      `apis.search.<name>`; search.web settings declared in
      `resources/contracts/framework.config.yml` (contracts live in
      `resources/contracts/` — see `docs/architecture/contracts.md`).
    - `system/` – File ops, clipboard, command runner, URL opener
    - `tools/` – Calculator, report generation
    - `messaging/` – Inbox/email
    - `html/` – Web page fetching
    - `time/` – Weather

  - `parked_skills/` – Non-operative holding area for core skills awaiting
    review/refactor (LLM-loop violations parked with their debt notes; see
    `parked_skills/README.md`). Outside the Python package: not discovered,
    not shipped, not importable.

- `polaris/` – Electron frontend (JS/HTML/CSS)
  - `main.js` – Electron entry point

- `scripts/` – Dev utilities, evaluation suite, component test scripts
- `bin/` – Entry-point scripts for CLI invocation

### LLM Abstraction

LLM access goes through **LiteLLM**, which supports 100+ providers (Ollama, OpenAI, Anthropic, etc.). Provider configuration is set in `ainara.yaml`.
Also via **Ollama** for local LLM support.

### Configuration

Config lives at `~/.config/ainara/ainara.yaml` (Linux) with platform-specific equivalents on macOS/Windows. Managed via `ainara/framework/config.py` — supports deep-merging, schema validation, and sensitive-key masking. Never commit the user config file.

Nexus-related keys: `nexus.path` (primary root), `nexus.dev_apps`
(app_id → app repo; takes PRECEDENCE over installed apps — leave empty
in the real config to test installed copies), and `data.directory`
(installed apps live under `<data.directory>/nexus/.apps/`).

### Adding a New Core Skill

1. Create a new `.py` file in the appropriate `ainara/orakle/skills/<category>/` subdirectory.
2. Subclass `ainara.framework.skill.Skill` and implement the `run()` method.
3. Declare `required_data` for any dependencies and optionally set `default_schedule`.
4. The `CapabilitiesManager` auto-discovers skills at server startup.

### Adding a New User Skill

Skills can be added in the `user_skills > directory` (as per ainara.yaml config) without needing to touch the core skills, skills there will be prefixed in the Orakle `/capabilities` endpoint with `user_`. Nexus interfaces (web components) are available for user skills as well.

## Nexus Apps & Subscriptions

Nexus Apps are vendor bundles of skills/UI discovered from `nexus.json`
manifests. Contracts that must not be broken:

- **Layout**: app repos carry the bundle in `payload/` (repo = dev
  material); installed apps have the bundle at their top level under
  `<data.directory>/nexus/.apps/<vendor>.<app>/`. Identity (`provider` +
  `name`) is manifest-derived, never directory-derived; first-wins dedup
  across `nexus.dev_apps` → installed apps → primary root.
- **Identity scheme (byte-identical across implementations —
  `framework/nexus_licensing.py` and the private packing/signing
  tools)**: canonical JSON (sorted keys, compact separators,
  `signature` field excluded) signed with the creator's ed25519 Solana
  key; verified against `manifest.creatorId`. Fail-closed: missing/invalid
  signature = untrusted.
- **Licensing**: per-bundle subscriptions only. The licensing core
  (`nexuslicensing.auth_core.NexusSubscriptionCore`) is private and
  closed-source — it is NOT distributed with this repo. The import is
  optional and absent from public checkouts → fail-closed by design, so
  licensing-dependent tests and guards cannot run from a public checkout.
  Packaged builds ship the compiled core; source runs get it via the
  prebuilt `nexuslicensing` wheel (this repo only carries the installer,
  `scripts/install_nexus_licensing.py`). README's "Nexus licensing
  (optional)" section is the canonical, up-to-date reference. Note there
  is currently no public code for authoring gated Nexus apps. Polaris has
  NO app-level auth (the Supporters Edition and its `/auth/*` endpoints
  are fully retired).
- **Install protocol v0**: `https://<host>/.well-known/nexus-app.json`
  (default TLD `.nexus`), doc self-signed by `creatorId`; installer
  verifies doc identity → artifact sha256 → inner manifest identity →
  atomic swap. Platform tags: `linux-x86_64`, `win-x86_64`, ..., with
  `universal` fallback. Optional informational fields `changesUrl`
  (creator-published full `CHANGES.md`) and `changes` (newest-first
  per-version raw-markdown entries, derived from `payload/CHANGES.md`
  by the pack pipeline) power the wizard's pre-install "what's new"
  card; they are creator-authenticated via the doc signature and
  fail-open (never gate install).
- **Pack pipeline** (in each bundle repo): P0 lint → P1 registries →
  P2 stage/augment → **P2a identity signing (unconditional)** → P2b
  guard injection + PyArmor (protected only) → P3 zip → P5 verify.
- **Guard contract**: the guard-injection tooling lives in the private
  authoring/licensing tooling (currently in a closed-source, not distributed yet
  repo — a temporary arrangement while the Nexus infrastructure
  matures), NOT in this repo or in any specific Nexus app bundle. It is
  planned to move into a future "Nexus Developer Toolkit". The contract
  itself: it extracts `_machine_id`, `_derive_key`, `_machine_hash`,
  `_verify_session_token` + `TOKEN_VERSION`, `KDF_INFO`, `TOKEN_MAX_AGE`
  from `auth_core.py` — those symbol names are frozen.
