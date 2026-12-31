# CHANGES

Release notes for Ainara. Newest first. One line per change; each entry
ends with the short hash(es) of the commit(s) that introduced it, linked so
developers can jump straight into the git history (release tags: `v0.12.0`,
`v0.11.0`, ...).

Releases before 0.11.0 predate this file — the git history and the
`v0.10.x` / `v0.9.x` tags are the reference for those eras.

## 0.12.0 (unreleased)

### Deep Recall & GREEN memory

- New Deep Recall capability: deliberative recall of past events through a
  bounded investigation loop over GREEN memories and chat logs that returns
  a cited digest before the answer is generated (anti-confabulation,
  honest failure) [4da24ac0](https://github.com/khromalabs/ainara/commit/4da24ac0).
- Deep Recall exposed as the `memory_deep_recall` core skill, with the
  engine living in PyBridge behind a REST surface; the in-process
  system-skill tier is retired and digest trail delivery is unified
  [d444911d](https://github.com/khromalabs/ainara/commit/d444911d), [84ae323c](https://github.com/khromalabs/ainara/commit/84ae323c), [566d7ac5](https://github.com/khromalabs/ainara/commit/566d7ac5).
- Mechanical citation handles ([M:1], [L:2], ...): digests cite copyable
  integers validated against what the tools actually returned; fabrication
  becomes a copy error, with repair turns and salvage for small-model
  citation and protocol slips [10859b89](https://github.com/khromalabs/ainara/commit/10859b89), [c8d4c6b0](https://github.com/khromalabs/ainara/commit/c8d4c6b0).
- Bounded evidence budget per attempt and ledger trimming keep context
  proportional to the evidence, not to breadth × turns [10859b89](https://github.com/khromalabs/ainara/commit/10859b89).
- Period recall: date-scoped semantic search (vector recipes v2/v3),
  windowed GREEN memories, window overview and chronological log browsing
  answer "what did we talk about in September" queries honestly — including
  periods predating GREEN extraction [720df46e](https://github.com/khromalabs/ainara/commit/720df46e), [1144dcef](https://github.com/khromalabs/ainara/commit/1144dcef).
- GREEN contextual retrieval: semantic-only injection floor (#33),
  generated session topic with rank-capped topic boosting, extraction-time
  topic reuse to converge the topic vocabulary, and a per-retrieval
  injection trace for floor tuning [46c674c0](https://github.com/khromalabs/ainara/commit/46c674c0), [8be74a28](https://github.com/khromalabs/ainara/commit/8be74a28), [2f490516](https://github.com/khromalabs/ainara/commit/2f490516), [396d336a](https://github.com/khromalabs/ainara/commit/396d336a).
- Vector score-space contract fixed (unit normalization, startup probe,
  rebuild recipes); the injection floor fails open after sustained 100%
  prunes instead of silently blinding retrieval [9c53965f](https://github.com/khromalabs/ainara/commit/9c53965f).
- Two-phase memory consolidation: a holistic pass reads the conversation
  before touching the store, then each candidate memory is assimilated
  individually — fewer merge mistakes, validated retractions, condensed
  prompt [7d4b3c48](https://github.com/khromalabs/ainara/commit/7d4b3c48), [698f2ad0](https://github.com/khromalabs/ainara/commit/698f2ad0), [079db304](https://github.com/khromalabs/ainara/commit/079db304), [d1fb9b05](https://github.com/khromalabs/ainara/commit/d1fb9b05).
- Supersession sweep: a periodic pass finds and resolves contradictions
  between stored memories, so the memory store self-cleans instead of
  accumulating stale facts [9efd67c8](https://github.com/khromalabs/ainara/commit/9efd67c8), [b82126e4](https://github.com/khromalabs/ainara/commit/b82126e4), [53486cb3](https://github.com/khromalabs/ainara/commit/53486cb3).
- Lexical-coverage fusion on dense retrieval closes the recall gap for
  exact names and rare terms vector search alone misses
  [d63840c4](https://github.com/khromalabs/ainara/commit/d63840c4), [42c9dba7](https://github.com/khromalabs/ainara/commit/42c9dba7).
- Reflex recall tuned: relevance floor and artifact cap [1b593677](https://github.com/khromalabs/ainara/commit/1b593677),
  fires on big-picture transitions [272fb4c9](https://github.com/khromalabs/ainara/commit/272fb4c9), an ambient topic-profile
  layer [902aea4d](https://github.com/khromalabs/ainara/commit/902aea4d), and memory relevance surfaced to the model
  [db7a5d12](https://github.com/khromalabs/ainara/commit/db7a5d12); injection floor default raised to 0.30 [d40b6554](https://github.com/khromalabs/ainara/commit/d40b6554).
- Proactive Deep Recall: when contextual memories fall short, the
  assistant investigates instead of guessing; unclear shared-past
  references trigger a clarifying recall step first
  [3d84719c](https://github.com/khromalabs/ainara/commit/3d84719c), [9e45952f](https://github.com/khromalabs/ainara/commit/9e45952f).
- Every fact in a Deep Recall digest now carries its date
  [942e64e7](https://github.com/khromalabs/ainara/commit/942e64e7).

### Polaris agent loop

- Interactive ephemeral agents in Polaris: steps, cancel, execution trail,
  plus context offloading with spend policy, consent cards and derived
  sizing (#26, #35, #37) [f2fd88fa](https://github.com/khromalabs/ainara/commit/f2fd88fa).
- Skill-less watchdog: a corrective evaluation prompt instead of an
  immediate abort, and a salvage turn that turns gathered data into an
  honest partial answer whenever a run ends uncompleted [3dcf9880](https://github.com/khromalabs/ainara/commit/3dcf9880).
- Agent turn budgets are derived from the context window (8–48) and
  self-extend while the run stays productive; `bureau.agent.max_turns`
  remains as an expert override [3dcf9880](https://github.com/khromalabs/ainara/commit/3dcf9880).
- Com-ring progress labels carry the executed skill plus its intent (#35)
  [53617b2c](https://github.com/khromalabs/ainara/commit/53617b2c).

### Voice: the dictation loop reworked

- **The show key (F1 by default) is now the voice trigger too**: tap it
  to summon the input as always, HOLD it to talk — push-to-talk
  dictation lives on the same key. Space is retired as a voice trigger.
  [329084ef](https://github.com/khromalabs/ainara/commit/329084ef), [e9e210f1](https://github.com/khromalabs/ainara/commit/e9e210f1).
- **The input fills while you talk**: server-side voice detection closes
  phrases as soon as you breathe and each one lands in the input
  immediately — no more waiting for the full recording to come back
  [030aac26](https://github.com/khromalabs/ainara/commit/030aac26), [6068f0d1](https://github.com/khromalabs/ainara/commit/6068f0d1), [81a2a20f](https://github.com/khromalabs/ainara/commit/81a2a20f).
- **The turn self-corrects**: after you release the key, an LLM
  correction pass fixes homophones, casing/punctuation and stutters and
  swaps into the input. It never invents content and never overwrites
  your edits — if you touched the text or already sent it, the raw
  version stays [5adfcb55](https://github.com/khromalabs/ainara/commit/5adfcb55), [7baadf80](https://github.com/khromalabs/ainara/commit/7baadf80).
- **Layered Esc**: with a real draft on the input, tapping Esc does
  nothing (the bar stays open, text intact); holding Esc ~1 second —
  the frame flashes white→red while arming — discards it. Short drafts
  still discard instantly on tap. The ✕ button clears too.
  [83577882](https://github.com/khromalabs/ainara/commit/83577882), [0fa78f78](https://github.com/khromalabs/ainara/commit/0fa78f78), [73efa72a](https://github.com/khromalabs/ainara/commit/73efa72a).
- **One input control everywhere**: the floating composer bar is the
  only input in every view — the document view no longer has its own
  composer, and your draft stays put when you switch views. With the
  composer focused, hold-to-talk dictates INTO what you are writing
  [3175f3ce](https://github.com/khromalabs/ainara/commit/3175f3ce), [24318910](https://github.com/khromalabs/ainara/commit/24318910), [b0ce8fc8](https://github.com/khromalabs/ainara/commit/b0ce8fc8).
- **Voice state machine**: a single authority now gates capture and
  playback — recordings no longer get wedged after an answer plays, and
  fast PTT events are no longer dropped
  [329084ef](https://github.com/khromalabs/ainara/commit/329084ef), [4eb5284c](https://github.com/khromalabs/ainara/commit/4eb5284c).
- **Tab no longer switches views while typing** (temporarily, until the
  two windows merge — Tab keeps its composer-internal uses)
  [95545e2d](https://github.com/khromalabs/ainara/commit/95545e2d).
- **Press the ring to talk**: the com-ring itself is now a push-to-talk
  button [ed316162](https://github.com/khromalabs/ainara/commit/ed316162).
- One-shot voice turn: the dictated turn is dispatched complete, and the
  draft is cleared at dispatch — no double-send window
  [8e5a7440](https://github.com/khromalabs/ainara/commit/8e5a7440).
- Faster Esc discard arming: the red transition drops from ~1.5s to 0.5s
  [73efa72a](https://github.com/khromalabs/ainara/commit/73efa72a).
- The wake word is unchanged this cycle; its reliability work is the
  next phase [39f89568](https://github.com/khromalabs/ainara/commit/39f89568).

### Routing reliability (Orakle)

- Intent-first `<orakle>` tag contract: the action intent is a short,
  self-contained query attribute and extensive detail rides in the tag
  content, enforced mechanically with intent/data-split guardrails and
  corrective retry [3f353415](https://github.com/khromalabs/ainara/commit/3f353415), [64df5314](https://github.com/khromalabs/ainara/commit/64df5314).
- Structural tag guardrails: format mutations are detected by fuzzy
  distance instead of hardcoded variant lists; empty tags, malformed
  constructs and forged skill results all get explicit recovery paths (the
  stream is killed immediately on forgery detection) [48ffa08c](https://github.com/khromalabs/ainara/commit/48ffa08c), [bcf04ae5](https://github.com/khromalabs/ainara/commit/bcf04ae5).
- Id-free capability digest menu in the main system prompt: an
  LLM-generated, mechanically validated ability menu replaces raw
  capability IDs (stealth rule) [9fa74a52](https://github.com/khromalabs/ainara/commit/9fa74a52).
- Selection prompts de-biased (no self-exemplifying search example),
  selection sampling pinned, and matcher rankings logged for diagnosis
  [be053673](https://github.com/khromalabs/ainara/commit/be053673).
- Opt-in `compound_scope` / `interpretation_template` capability
  attributes: encapsulated skills absorb compound requests directly
  (capability-first, agent-last routing) [8c998aa7](https://github.com/khromalabs/ainara/commit/8c998aa7), [a049c895](https://github.com/khromalabs/ainara/commit/a049c895).
- Command trace records persist to history to anchor the executed-command
  format; mechanical result facts plus a budget-aware paging ladder serve
  paged skill results faithfully [51c1795e](https://github.com/khromalabs/ainara/commit/51c1795e), [ceb196c5](https://github.com/khromalabs/ainara/commit/ceb196c5), [bdde8701](https://github.com/khromalabs/ainara/commit/bdde8701).
- Routing benchmark harness with stage-attributed failures
  (scripts/evaluation) [a48c9bdb](https://github.com/khromalabs/ainara/commit/a48c9bdb).
- Per-skill `embeddings_boost_factor` removed (measured harmful on the
  live roster); matcher top_k default raised 10 -> 12 [2d0bc3e7](https://github.com/khromalabs/ainara/commit/2d0bc3e7), [3f353415](https://github.com/khromalabs/ainara/commit/3f353415).
- Degraded-start recovery: a slow Orakle boot no longer leaves the session
  routing against a crippled menu [48ffa08c](https://github.com/khromalabs/ainara/commit/48ffa08c).

### File skills & security

- File skills reshaped: `system_fileread` (paged slice reads) and the new
  `system_filescanner` (tree overview + content search, .gitignore-aware)
  replace the catch-all `system_fileop` read path [bb650330](https://github.com/khromalabs/ainara/commit/bb650330), [40fc5f72](https://github.com/khromalabs/ainara/commit/40fc5f72).
- Mechanical secret redaction for file content before it reaches any model
  (`security.redaction`, built-in + user patterns) — a framework guard,
  never a model instruction [0b200441](https://github.com/khromalabs/ainara/commit/0b200441).
- Context diet for agent loops: compact scanner maps, brace-glob search
  expansion, lower read caps with paging carrying the rest [3a22a6f2](https://github.com/khromalabs/ainara/commit/3a22a6f2).
- Secret redaction test harness (scripts) with layered leak heuristics
  [9f8a68b4](https://github.com/khromalabs/ainara/commit/9f8a68b4).
- New `system_filewrite` skill with a refuse-if-exists guard — the
  assistant can save files without ever silently overwriting one
  [3abdf215](https://github.com/khromalabs/ainara/commit/3abdf215).
- Standalone file-browse composer decoupled from any skill
  [37b3fc4d](https://github.com/khromalabs/ainara/commit/37b3fc4d), [00c50bfe](https://github.com/khromalabs/ainara/commit/00c50bfe).
- Security hardening: restricted CORS on PyBridge, fixed an audio path
  traversal and a portal XSS, and added a shared source-network guard
  across services [27a9877c](https://github.com/khromalabs/ainara/commit/27a9877c), [025aed92](https://github.com/khromalabs/ainara/commit/025aed92).
- CodeQL static analysis runs on every push (#CI) [0805c914](https://github.com/khromalabs/ainara/commit/0805c914).

### Nexus Apps & licensing

- New Nexus Apps framework for third-party bundles [fbf68753](https://github.com/khromalabs/ainara/commit/fbf68753), [1a2de1ad](https://github.com/khromalabs/ainara/commit/1a2de1ad).
- Signed manifests, install protocol v0 and a verification pack pipeline
  [349ccd68](https://github.com/khromalabs/ainara/commit/349ccd68), [efcf88fd](https://github.com/khromalabs/ainara/commit/efcf88fd).
- Per-bundle subscription licensing with a fail-closed verification seam
  [a3b015c5](https://github.com/khromalabs/ainara/commit/a3b015c5), [e1c4f6ed](https://github.com/khromalabs/ainara/commit/e1c4f6ed).
- Reworked Nexus UX in the wizard (install/uninstall, auto-subscribe,
  changelog cards) [5eba8c9c](https://github.com/khromalabs/ainara/commit/5eba8c9c), [fe80dd31](https://github.com/khromalabs/ainara/commit/fe80dd31).

### Search & web (#22)

- User-contributable search engines with dynamic specialties (abdf9726,
  ba0ebaff).
- Fetched web pages render with Chromium by default, so JavaScript-heavy
  sites return real content instead of empty shells
  [424179b2](https://github.com/khromalabs/ainara/commit/424179b2), [03f3399d](https://github.com/khromalabs/ainara/commit/03f3399d).
- Vertical search types are now engine-exclusive [81d1b30a](https://github.com/khromalabs/ainara/commit/81d1b30a).
- Generalized engine contract (init, participation policy, result metadata)
  [c9af0982](https://github.com/khromalabs/ainara/commit/c9af0982), [fd138288](https://github.com/khromalabs/ainara/commit/fd138288).
- Search capability contract derived from annotations instead of docstrings
  [a7dea965](https://github.com/khromalabs/ainara/commit/a7dea965).

### Polaris (frontend)

- Karaoke-first streaming turn UX with mute-only TTS abort (#19) [4542efb7](https://github.com/khromalabs/ainara/commit/4542efb7).
- Release notes (bundled CHANGES.md) shown in the wizard welcome step
  [30f0f14f](https://github.com/khromalabs/ainara/commit/30f0f14f).
- In-flight turn queue so fast PTT events are no longer dropped (#19)
  [4542efb7](https://github.com/khromalabs/ainara/commit/4542efb7).
- PTT release now detected via OS key-state polling, fixing stuck
  recordings (#19) [51457a56](https://github.com/khromalabs/ainara/commit/51457a56).
- ChatDisplay input fixes: focus recovery, draft preservation, shadow-DOM
  event handling (#19) [efa4ec96](https://github.com/khromalabs/ainara/commit/efa4ec96), [99243dbc](https://github.com/khromalabs/ainara/commit/99243dbc).
- **`/browser` file browser**: browse the filesystem in the document view
  — tree navigation, home hop, deep directory index and a compact facts
  line [7dddbbf4](https://github.com/khromalabs/ainara/commit/7dddbbf4), [a54fce8d](https://github.com/khromalabs/ainara/commit/a54fce8d), [17ddd92e](https://github.com/khromalabs/ainara/commit/17ddd92e), [05b7102e](https://github.com/khromalabs/ainara/commit/05b7102e).
- Document view takes advantage of the whole screen, and view switches
  are choreographed (fade, morph, crossfade) instead of jarring
  [f71ef9a7](https://github.com/khromalabs/ainara/commit/f71ef9a7), [680c2d09](https://github.com/khromalabs/ainara/commit/680c2d09), [4dc45fb2](https://github.com/khromalabs/ainara/commit/4dc45fb2).
- Splash window gains a quit button so a stuck startup can be exited
  cleanly [c0098437](https://github.com/khromalabs/ainara/commit/c0098437).
- Loud startup error when the PTT key-state backend is missing
  [8c6c40d4](https://github.com/khromalabs/ainara/commit/8c6c40d4).
- Stacked document panels and the new `view`/`panel` UI surface contract
  [7d470f9a](https://github.com/khromalabs/ainara/commit/7d470f9a), [562e1bb4](https://github.com/khromalabs/ainara/commit/562e1bb4).
- `/compact` condenses the session into a summary; `/context` shows live
  context-window usage [e9e6041d](https://github.com/khromalabs/ainara/commit/e9e6041d), [770a6e47](https://github.com/khromalabs/ainara/commit/770a6e47).
- Keyboard accelerators shown in the tray menu [271bfcd2](https://github.com/khromalabs/ainara/commit/271bfcd2).

### Skills framework

- Capability denylist (`skills.disabled`) with wizard toggles [13a9200e](https://github.com/khromalabs/ainara/commit/13a9200e).
- Skill enablement unified under the denylist; the wizard finish step
  honors the effective state and renders per-skill advice
  [d0df7ce4](https://github.com/khromalabs/ainara/commit/d0df7ce4), [1c5ff929](https://github.com/khromalabs/ainara/commit/1c5ff929), [71044e83](https://github.com/khromalabs/ainara/commit/71044e83), [d5adcec2](https://github.com/khromalabs/ainara/commit/d5adcec2).
- `run_system_command` ships disabled by default; powerful meta-skills
  stay behind explicit opt-in flags [20afa5ba](https://github.com/khromalabs/ainara/commit/20afa5ba), [9115a356](https://github.com/khromalabs/ainara/commit/9115a356).
- Agent spawn enabled by default [06ae6e16](https://github.com/khromalabs/ainara/commit/06ae6e16).
- Capabilities hot-reload for the skill-builder flow: new user skills are
  usable without a restart [4dacf600](https://github.com/khromalabs/ainara/commit/4dacf600); `/reloadcapabilities` forces a
  manual roster reload [03bf43c5](https://github.com/khromalabs/ainara/commit/03bf43c5).
- Opt-in skill builder for LLM-scaffolded user skills (#12) [bbc1081c](https://github.com/khromalabs/ainara/commit/bbc1081c).
- New core skills: habit-tracker and timezone (#11) [10f846a9](https://github.com/khromalabs/ainara/commit/10f846a9).
- Multi-word skill class names derived in PascalCase (#5) [bd7daffb](https://github.com/khromalabs/ainara/commit/bd7daffb).

### PyBridge & Bureau

- Context windows resolved from LiteLLM with kind-aware defaults
  [8247b211](https://github.com/khromalabs/ainara/commit/8247b211), [eadef643](https://github.com/khromalabs/ainara/commit/eadef643).
- Context trimming never drops the newest user turn [314da009](https://github.com/khromalabs/ainara/commit/314da009).
- GREEN recent-memories summary becomes an event timeline [e5fae42e](https://github.com/khromalabs/ainara/commit/e5fae42e).
- Orchestration plans gain variables, skill properties and aliases
  [0a456e4c](https://github.com/khromalabs/ainara/commit/0a456e4c).
- Orchestration plans can splice files from Nexus app bundles
  (`!include @vendor.bundle/...`) with multi-pass, plan-dir-anchored
  resolution [29d2f4ea](https://github.com/khromalabs/ainara/commit/29d2f4ea).
- Bureau: failure/provider forensics now propagate through flattened task
  records — exhausted fallback chains fail steps loudly instead of
  reporting empty successes [b018be64](https://github.com/khromalabs/ainara/commit/b018be64).
- Bureau steps stop on timeout under Windows (#16) [8c5ebf02](https://github.com/khromalabs/ainara/commit/8c5ebf02).
- Agents plan from a lean capability menu with per-step provider forensics
  [e9582278](https://github.com/khromalabs/ainara/commit/e9582278), [085f832a](https://github.com/khromalabs/ainara/commit/085f832a).
- Orchestration plans get a formal format contract with validation and
  reload endpoints; malformed or duplicate-key plans are rejected before
  they run [4782a7a2](https://github.com/khromalabs/ainara/commit/4782a7a2), [4ebeb45d](https://github.com/khromalabs/ainara/commit/4ebeb45d).
- Running plans can be canceled from the chat, and the conductor skill
  reports plan completions on a scheduled poll
  [9ca0473d](https://github.com/khromalabs/ainara/commit/9ca0473d), [78af6766](https://github.com/khromalabs/ainara/commit/78af6766).
- The `conductor` plans skill relays plan artifacts into the session
  [42f5bca8](https://github.com/khromalabs/ainara/commit/42f5bca8).
- STT: explicit ASR gates, hotwords string and session-language prompt
  (first stage of the STT rework) [20ba9a44](https://github.com/khromalabs/ainara/commit/20ba9a44).
- Orakle startup phase timing logs make boot stalls attributable
  [b3ab4bc3](https://github.com/khromalabs/ainara/commit/b3ab4bc3).
- Scheduler misfire grace and size-rotated service logs (#8, #15)
  [0ca21de4](https://github.com/khromalabs/ainara/commit/0ca21de4), [2a8b0db9](https://github.com/khromalabs/ainara/commit/2a8b0db9).

### Reliability & startup

- Startup requirements guard: after a `git pull`, new Python dependencies
  install automatically at the next service start (fail-open, serialized
  across concurrently spawned services) [ebc0adfc](https://github.com/khromalabs/ainara/commit/ebc0adfc).
- Config self-heal can no longer wipe the whole file on a validation error;
  all config writes are atomic (the 2026-12-04 wipeout cascade)
  [efe7c606](https://github.com/khromalabs/ainara/commit/efe7c606).
- Activity-gated service startup deadlines: progress heartbeats extend the
  deadline while boots are active; dead child processes are detected within
  one poll tick [35b1f582](https://github.com/khromalabs/ainara/commit/35b1f582).
- Boot gates on vector mirror rebuilds with visible progress instead of
  silently degraded semantic search [4ea45947](https://github.com/khromalabs/ainara/commit/4ea45947).
- **User-cancelable chat turns**: slow model responses can be stopped
  mid-turn; liveness timeouts replace fixed wall-clock caps so a working
  model is never abandoned mid-answer [e529aae6](https://github.com/khromalabs/ainara/commit/e529aae6), [bb7be979](https://github.com/khromalabs/ainara/commit/bb7be979).
- Wedged pip installs during the requirements guard time out and fail open
  instead of hanging startup [69133f22](https://github.com/khromalabs/ainara/commit/69133f22).

### Other

- Per-model `reasoning_effort` default on providers, configurable in the
  wizard [2a068d06](https://github.com/khromalabs/ainara/commit/2a068d06), [61813d9a](https://github.com/khromalabs/ainara/commit/61813d9a).
- `chat()` gains an explicit temperature parameter; the inert
  reasoning-effort mapping is removed [64455746](https://github.com/khromalabs/ainara/commit/64455746).
- Capped LLM call wait time (#24) [55f32e93](https://github.com/khromalabs/ainara/commit/55f32e93).
- Partial config updates deep-merge instead of deleting absent keys (#4)
  [ead0df83](https://github.com/khromalabs/ainara/commit/ead0df83).
- `logging.rotation.max_size_mb` honored as megabytes (#14) [fc64ef4e](https://github.com/khromalabs/ainara/commit/fc64ef4e).
- UTF-8 file operations in the `fileop` skill (#23) [edfa186c](https://github.com/khromalabs/ainara/commit/edfa186c).
- aiohttp resolves hostnames through the system resolver (#25) [66a756aa](https://github.com/khromalabs/ainara/commit/66a756aa).
- PyBridge attaches to already-running services instead of duplicating them
  (#7) [d976c431](https://github.com/khromalabs/ainara/commit/d976c431).
- Launch-at-login option (#9) [37572cc8](https://github.com/khromalabs/ainara/commit/37572cc8).
- Wizard: CoinMarketCal API (v2) configurable; API key validation failures
  surface the API's own error message; scheduler params omit unset values
  instead of saving nulls [f7f4957f](https://github.com/khromalabs/ainara/commit/f7f4957f), [2d8583b5](https://github.com/khromalabs/ainara/commit/2d8583b5), [6fc4a650](https://github.com/khromalabs/ainara/commit/6fc4a650).
- Docs overhaul: `AGENTS.md`, subsystem references, design proposals,
  README quick-install; skills-doctrine page (skills are deterministic
  pills, no LLM loops); proposals-first workflow; config schema backfill
  [5fb748a2](https://github.com/khromalabs/ainara/commit/5fb748a2), [1a5ab548](https://github.com/khromalabs/ainara/commit/1a5ab548), [e6bdbc11](https://github.com/khromalabs/ainara/commit/e6bdbc11), [4f0647f7](https://github.com/khromalabs/ainara/commit/4f0647f7).

## 0.11.0 (2026-09-26)

### Sentinel mode

- New Sentinel mode (`AINARA_SENTINEL_MODE` / `--sentinel`): minimalistic UI
  for running scheduled agentic jobs without the chat frontend.
- Font size control, ANSI sanitization, and Windows shutdown fixes in the
  Sentinel UI.

### Skill properties system

- Configurable skill properties surfaced in the wizard: schema validation,
  shared properties, grouped/ordered cards and a search filter.
- Nexus Apps properties are configurable from the wizard (PyArmor-compatible
  metadata read); properties also usable inside orchestration plans.
- `SystemProperties` meta-skill exposes properties to the assistant session.
- Properties can define defaults directly in `ainara.yaml`.

### Wizard

- Wizard refactored into modules; the "APIs" step split into "API Setup" and
  "Skills".
- Brave and SearXNG offered as web search engines; Google CSE hidden
  (shutting down) but still available via config.
- Dedicated model selection for Orakle/GREEN memories; Hyperliquid API
  support; user skills directory configurable from the wizard.
- Button to generate sample files in a user-picked directory; updated
  recommended models.

### Vault & security

- New vault subsystem: sensitive API keys stored encrypted in the OS
  keyring, with the backend as source of truth for encryption policies.

### User skills

- User-defined skills supported by the backend; all user skill categories
  are discovered.
- User skill web components (UI) supported; `/nomemory` command added.

### Polaris & UX

- Com-ring: Esc no longer cuts AI messages; TTS mute issue fixed;
  "Answering..." indicator and copy-button improvements in chat-history view.
- Splash window UX improvements; Saved Games folder resolution fixed.

### STT & TTS

- Kokoro TTS generation no longer slows down low/medium-resource systems.
- New `aye_nah_rah` wake word model (ONNX); default STT review policy
  changed.

### Packaging & builds

- Docker-based manylinux builds to avoid GLIBC compatibility issues
  (backward compatible to Ubuntu 22.04).
- npm stack upgraded (Electron pinned to v42, v43 broke the tray icon);
  Windows bundle fixes.

### Other

- Healthier timeouts for LiteLLM, the Orakle client and skill execution.
- Bureau: orchestration plans support skill properties, `config_aliases` and
  variables; forensics report fixes.
- Strengthened server shutdown across services.
- README overhaul (branding); PR template with contributing
  agreement; Terms of Service update.
