# Proposal: Deep Recall refactor — mechanical skill + agent-tier investigation

**Status:** Draft — no issue opened yet (open one when implementation starts, per the proposal workflow in `AGENTS.md`).
**Date:** 2026-11-30
**Related:** `ainara/framework/deep_recall.py` (engine, 915 lines, superseded by this refactor), `ainara/orakle/skills/memory/deep_recall.py` (capability card, retained), `ainara/framework/agent/core.py` (`Agent.run`), `ainara/bureau/` (Conductor/plans), `ainara/framework/green_memories.py` (memory-tier chain), `docs/proposals/deep-recall-inner-links.md`, `docs/architecture/orakle-routing.md`

---

## 1. Motivation

Deep Recall was implemented as an encapsulated skill that runs its own
LLM investigation loop inside `framework/deep_recall.py`: a bespoke
text-marker protocol (`<tool>`/`<final>`), hand-rolled rejection/nudge
ladders, a grace repair turn, and a citation-handle parser. This
duplicates machinery the framework already owns:

- `framework/agent/core.py::Agent.run` is the canonical Think → Act →
  Observe loop (blueprint, `allowed_skills`, turn limits, goal
  completion, journal) executing **skills** through Orakle middleware.
- `Agent._scrub_forged_results` already implements the anti-forgery
  doctrine the engine re-implemented as its citation registry.
- `bureau/` (Conductor, plans, scratchpad, `spawn_agent`) is the
  orchestration layer for agentic routines.

The duplication is not benign. A production report (2026-11-30, gemini
provider chain, 0% success over 4 investigations) traced every failure
to the bespoke protocol, none to the investigation itself:

1. **Grouped-citation parser defect**: the engine's citation regex
   (`_CITATION_RE`) parses `[L:5, L:6, M:14]` as the single phantom
   handle `5,` — a digest with 100% real citations is rejected as
   "fabricated". Confirmed by controlled reproduction against the same
   provider: a fully accurate digest was rejected on exactly this.
2. **Wrapper fragility**: the model drops the `<final>` wrapper on
   synthesis and repair turns; the engine has no salvage for a fully
   missing wrapper (only unclosed-tag and `# Digest` boundary cases).
3. **Shared nudge counter**: citation, ungrounded and protocol
   rejections share one counter (abort at 3), so one mechanicality
   cascades into total failure.

A rule-of-thumb check that is now doctrine: **the LLM loop is not
skill logic; it is agent logic.** Skills stay mechanical — they
execute, return structured results, and never drive a multi-turn
conversation with a model. When a capability needs agentic behavior,
the agentic machinery that already exists (Bureau + `Agent.run`) is
the home for it, and the skill becomes the thin routing surface into
it.

## 2. Goal

- `framework/deep_recall.py`'s investigation loop (marker protocol,
  nudges, grace machinery, handle parser: the large majority of the
  file) is **deleted**, not fixed.
- The retrieval instruments (`window_overview`, `search_memories`,
  `search_logs`, `browse_logs`, `list_topics`) become **mechanical
  capabilities** — plain, single-call, LLM-free — following the
  established PyBridge→REST→Orakle-skill split.
- The investigation runs as an **agent-tier routine** (Bureau) whose
  `allowed_skills` is exactly that retrieval capability.
- The anti-hallucination guarantee survives as a **mechanical
  validator** on the digest, not as protocol text the model must obey.
- The Orakle capability card (`memory_deep_recall`, `compound_scope`)
  is unchanged for routing; its `run()` becomes a thin mechanical
  trigger of the Bureau routine and returns the structured digest.

## 3. Design sketch

### 3.1 Mechanical retrieval capabilities

Promote the engine's private tool methods to **one grouped mechanical
capability** (`memory_research`; actions: `window_overview`,
`search_memories`, `search_logs`, `browse_logs`, `list_topics`;
action contract in the `action` parameter's annotation, per the
`crypto/tradingaccount.py` reference):

- PyBridge exposes REST endpoints over GREEN/ChatMemory
  (`window_overview`, `get_relevant_memories`, `search_entries`,
  `browse_window`, `get_all_topics`) — it already owns these
  components.
- Orakle skill consumes them mechanically. Annotations carry the
  parameters; docstring carries the semantic contract; `matcher_info`
  stays routing-quality.
- One card, not five: every discovered skill is a semantic-matcher
  candidate for every query (core-bloat doctrine); a single card with
  a tight semantic docstring serves routing, the conversation model's
  ability menu, and the agents' lean projection alike.
- **Dual exposure, no gating**: the skill is user-facing
  (capability-first routing serves direct lookups — "what did we say
  Friday 10–11" is one mechanical `browse_logs` call, synthesized
  once by the conversation model) *and* agent-facing (the
  investigator's `allowed_skills`). No `expose="agents"` attribute;
  agent-last routing decides when the investigative tier is needed.
- Each result item carries its **real id** in the payload
  (`memory id`, `log id @ timestamp`). No short-handle registry: the
  model copies real ids; mechanical validation needs no parser.

### 3.2 The investigator agent (Bureau)

- Blueprint `memory_investigator`: system prompt carries the digest
  contract (cited claims, Known gaps section, budget discipline,
  contradictions reported not resolved, untrusted tool data). This is
  persona/contract material — exactly what blueprints are for.
- `allowed_skills` = the retrieval capability only. The agent
  cannot touch anything else; authorization is structural.
- `Agent.run(goal)` receives TOPIC + TIMEFRAME + recent-conversation
  tail (same inputs the engine gets today). Turn cap mirrors the
  current `deep_recall.max_turns` semantics (0 = feature disabled).

### 3.3 Mechanical validation of the digest (non-negotiable)

After the agent declares goal completion, a mechanical step validates
the draft digest:

1. Collect the **evidence set** from the run transcript (`Agent.run`'s
   context): every `[M:id]` / `[L:id @ ts]` id appearing in context
   messages with role ≠ `assistant` (skill results are injected
   verbatim there, and `_scrub_forged_results` already purges
   result-shaped text the model authors — the evidence set cannot be
   poisoned by assistant text). Pure function over (context, digest):
   no state, no `Agent.run` changes, no result-payload journaling.
2. Check the digest's citations ⊆ evidence set.
3. Enforce `DIGEST_MAX_CHARS`.
4. Fail → one mechanical re-prompt citing the invalid ids (the agent
   tier's existing repair path); fail again → **fail to silence**
   (return no digest), same doctrine as today.
5. Pass → the digest is returned as-is. The framework, not the model,
   guarantees grounding. Journal the verdict (`digest_validated:
   accepted/rejected` + offending ids) so the audit surface (issue
   #26) stays complete.

The guard's strength is its asymmetry: a fabricated id in the
assistant's final text is in the evidence set only if a skill result
actually contained it. Direct (capability-first) lookups need no
validation by design: the conversation model quotes framework-computed
skill output and authors no citation set — the validator exists for
the case where a model authors claims (the digest).

This validator is a small, pure function — a fraction of the code it
replaces, and it cannot be defeated by model phrasing.

**Framework home, not skill machinery.** The validator lands as a
registered mechanical validator (`framework/agent/validators.py`) and
a blueprint-declared output contract (`output_validator:
cited_digest`). `Agent.run` owns the gate: on goal completion, run the
blueprint's validator → journal the verdict → on failure, grant ONE
corrective turn carrying the mechanical note (invalid ids, size
bound) → on repeated failure, close the run with `failure_reason`
(fail to silence). Nothing in the gate knows Deep Recall: any future
agent whose product is a claims-bearing report (inbox triage, profile
analysis, comparison reports) declares the same contract and inherits
the same guarantee. Production already needs this: plan agents today
carry mandatory output formats enforced only by prose (the sentinel
trading plan's "MANDATORY OUTPUT FORMAT" blocks) — the gate turns
them into machine-checkable contracts.

### 3.4 Routing surface unchanged

`memory_deep_recall` keeps its capability card, `compound_scope`, and
matcher quality; selection LLM and capability digest see the same
ability menu. Its `run()` becomes: resolve investigation inputs →
trigger Bureau routine → await digest → return
`{"success": bool, "result": digest}`. The compound-recall routing
doctrine (capability-first, agent-last) is intact: the *user-facing*
synthesis still happens exactly once, in the conversation model.

### 3.5 Model and effort policy

The investigator's model is blueprint configuration (Bureau-side),
not `MEMORY_REASONING_EFFORT`. GREEN's own memory-tier chain stays
decoupled (consolidation), and the per-provider `reasoning_effort`
override keeps its existing meaning. Provider failover needs no new
code: `blueprint.llm_providers` already implements it (§4) — the
investigator declares its chain and inherits per-attempt forensics.

### 3.6 Execution shape: a single-agent Bureau plan

The investigation runs as a Bureau plan carrying ONE agent step —
not a multi-step DAG. The reason is the tier taxonomy itself: a DAG
formalizes a *known* pipeline (see the sentinel trading plan:
guardian → screener → news → analyst); the investigation is *adaptive*
(reformulate on thin results, page logs, switch corpora) — exactly
what `Agent.run` exists to sequence. Multi-step decomposition would
lose adaptivity and reintroduce protocol machinery.

The plan wrapper is still worth it for what it adds around the one
step: `execution_timeout` bounding hung providers, `max_turns`
defaults, `on_failure: notify`, and the forensic report (every
provider attempt stamped onto the result — the 2026-11-30 diagnosis
would have been a forensics read, not log archaeology).

Future DAG possibility (post-matrix, not a dependency): compound
timeframe recalls (`['last week', 'in March']`, handled sequentially
by the legacy engine) could become parallel investigator steps — one
per timeframe, via the Conductor's dynamic step generation — followed
by a merge agent step under the same validation gate. Revisit only
if the single-agent shape proves too slow on compound recalls.

## 4. What dies, what survives — generalized

Every valuable engine element re-homes as a **generic agent-tier
feature**; nothing is recreated as one-off skill machinery:

| Engine element (today) | Generalized home | Who benefits |
|---|---|---|
| Marker protocol, nudges, repair ladders | Deleted — `Agent.run` owns the loop and its robustness | all agents |
| Citation registry + expansion (short handles made citing a copy-error, not a recall failure) | `validators.py` accepts real ids; session short-handles are an optional enhancement the runner can assign mechanically (both maps framework-known) — decide via the test matrix (§7) | all agents with cited outputs |
| Ungrounded-digest / protocol rejection ladders | `Agent.run` validation gate (validator verdict + one corrective turn) | all agents with output contracts |
| Evidence budget (`MAX_EVIDENCE_CHARS`) | Blueprint-declared per-run budget; `Agent.run` accounts injected result sizes mechanically | all budgeted agents |
| Boundary "BUDGET NOTE" (forced synthesis) | Generic deadline hint in `Agent.run` (fires N turns before the cap) | all agents |
| Memory-tier failover chain | **Already exists**: `blueprint.llm_providers` failover with per-attempt forensics and blacklisting (`bureau/server.py`) — the 2026-11-30 single-entry chain is the counterfactual | all routines |
| Digest contract prose (cited claims, Known gaps, untrusted data, no invented numbers) | Blueprint system prompt (templates reused) | per-blueprint |
| Timeframe → date-bounds resolution (`resolve_date_bound`) | Mechanical util inside the retrieval skill / PyBridge endpoint | the skill's users, direct and agent |
| Adaptive `top_k` by context window (`MEMORY_TOP_K_TIERS`) | PyBridge endpoint mechanics | ditto |
| Fail-to-silence + trail digest (`_orakle_offload_digest_`) | Survives at the skill boundary (skill wrapper semantics) | conversation surface |
| Capability card / compound_scope routing | Unchanged | routing |

## 5. Migration steps (coordinated, per-minor-version branches)

1. PyBridge REST endpoints for the five retrieval instruments (+ tests
   against `scripts/evaluation/tests/` conventions).
2. Orakle mechanical skill `memory_research` (single grouped skill;
   annotations carry parameters, docstring carries the semantic
   contract, `matcher_info` stays routing-quality).
3. Framework validator surface: `framework/agent/validators.py`
   (registry + `cited_digest` validator), `output_validator` blueprint
   field, `Agent.run` validation gate (+ unit tests for the validator:
   grouped/missing/foreign ids, poisoned-evidence attempts).
4. Rewire `orakle/skills/memory/deep_recall.py::run` to trigger the
   routine; keep the old engine behind a config flag for one release
   (`deep_recall.engine: agent|legacy`, default `agent`) so rollback
   is config-only.
5. Remove `framework/deep_recall.py` and the `legacy` flag in the next
   minor; update `docs/architecture/orakle-routing.md` (encapsulated
   skill = mechanical + agent routine, NOT bespoke in-skill loop) and
   prune the superseded engine sections from related docs.
6. Update `docs/proposals/deep-recall-inner-links.md`'s references to
   the CitationLedger to the new validator.

## 6. Risks / open questions

- **Small-model protocol fit**: Bureau agents currently address skills
  via `<orakle>intent</orakle>` markers too; if the investigator
  blueprint shows the same marker-sloppiness the engine saw, the fix
  belongs in `Agent.run` (one place, all agents benefit) — that is the
  point of the refactor.
- **Id transcription by small models**: the engine's short handles
  existed because copying `[M:3]` beats transcribing a long id. If the
  matrix (§7) shows small models mangling real ids, the runner assigns
  session short-handles mechanically (§4) — framework feature, not
  protocol text.
- **Latency**: skill → Bureau → Orakle middleware round-trips are the
  accepted cost of the agent tier everywhere else; Deep Recall is a
  deliberate multi-second operation.
- **Session-scoped evidence tracking**: resolved — the evidence set
  derives from the run transcript (pure function; see §3.3). One
  residual assumption: `Agent.run` context is not summarized/trimmed
  mid-run (true today); if trimming ever lands, revisit (a run-scoped
  accumulator in the routine runner is the fallback).
- **Bureau availability**: the capability card must fail cleanly
  (fail-to-silence) when Bureau is unreachable.

## 7. Validation plan: provider test matrix

Mechanical validation makes the evaluation objective. Before removing
the legacy flag (step 5), run a fixed query set — single-day recall,
compound periods, empty-period (Known-gaps honesty) — through the
investigator blueprint across every configured provider. Measure:
validator verdict, turns used, citations cited vs. valid, re-prompt
count, digest length. Baseline to beat: the 2026-11-30 legacy run
(0/4 with gemini). The same matrix exercises `Agent.run`'s
`<orakle>intent</orakle>` protocol with small models (see §6); any
marker-sloppiness fix lands once in `Agent.run`. If useful, graduate
the matrix into `scripts/evaluation/` as a standing regression suite.

## 8. Immediate practical note (pre-refactor)

Until this lands, the 2026-11-30 production failure is mitigable only
behaviorally (per-provider `reasoning_effort` on the investigating
model). No parser patches should be invested in the legacy engine
beyond what step 4's flag requires.
