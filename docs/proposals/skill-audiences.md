# Proposal: Skill audiences — tier-scoped skill visibility

**Status:** Draft — design agreed, not implemented.
**Author:** Rubén Gómez
**Date:** 2027-01-01
**Related:** `docs/proposals/plan-builder.md` (the case that surfaced the
need, §3.3/§3.6 surface reorganization); `docs/architecture/skill-standard.md`
(the pill-per-consumer doctrine this extends); `docs/architecture/orakle-routing.md`
(the routing surfaces this filters); issue #18 (postponed indefinitely —
see §3.4: the enablement flag is the consent fence).

---

## 1. Motivation

Ainara has four capability consumers — the conversation (assistant),
Bureau agents, the scheduler, the setup wizard — but skills are visible
to all LLM tiers equally. The plan-authoring case made the cost concrete
(2027-01-01 session): three skills touching "plans" (`system_conductor`,
`system_plans`, `system_plan_builder`) with overlapping verbs, cards
stealing each other's intents ("create a plan" magnetized by
`system_plans`' format-contract keywords), and an unguarded recursion
path (an agent or plan step invoking `conductor.run`, each run spawning
more agents).

Patching cards ("avoid this if you are an agent") is the failure class
the doctrine rejects: prompt-resident discipline, drift-prone, leaked by
every consumer that doesn't read it. Suppression must be a **payload
fact**, mechanically composed per consumer — never prompt language.

## 2. The principle

**If a skill's outcome is more autonomous work, it belongs to the
assistant tier by default.** Spawning agents, plan executions or
authoring routines is a user-proxy act: one explicit, user-conscious
trigger at the top. Ordinary tools that run short-lived subprocesses
(command runner, file ops) are unaffected — the criterion is autonomous
work, not "spawns any process".

Exceptions (an agent legitimately spawning work) are evaluated
carefully and made *mechanically*: as deliberate changes to the skill's
audience declaration in code — visible in the tree, reviewable in a
diff — never as per-blueprint config.

## 3. Design

### 3.1 Declaration

- `Skill.audiences` class attribute; default `("conversation", "agent")`.
- Reserved category directories make the common case self-evident,
  mirroring the `user_` namespacing (derivation, not parallel truth —
  no drift between name and visibility):
  - `skills/agent/` → id prefix `agent_` → **agents only**
  - `skills/assistant/` → id prefix `assistant_` → **conversation only**
- `hiddenCapability` keeps its absolute role (hidden from every tier;
  container skills).

### 3.2 Serving

- `/capabilities` gains an audience axis alongside the existing `view`
  parameter; the llm view is filtered by audience at the same predicate
  that applies `hidden`/`disabled` (`CapabilitiesManager.get_capabilities`).
- Bureau fetches the **agent** view for `global_capabilities`;
  PyBridge fetches the conversation view. Everything downstream
  self-corrects with zero changes: matcher candidates, capability
  digest, authoring roster — each consumes its tier's payload, so a
  hidden-from-agents skill never appears as plan-step vocabulary (and
  must not: plan steps execute in agent middleware, such a call would
  fail at runtime).
- The **scheduler stays unfiltered**: its job discovery and direct
  `run()` invocations go through the capabilities manager, not an
  LLM-facing view. Audience filtering lives in the serving layer for
  LLM-mediated consumers only.

### 3.3 Enforcement — the advertised menu is the callable menu

The middleware rejects calls to capability ids outside its tier's
payload (mechanical, one place — vocabulary is permission at tier
level, the mirror of `allowed_skills` at the per-agent level). Direct
`/run/{id}` REST calls remain a manual power-user surface (curl-level
trust, unchanged).

**`allowed_skills` cannot escalate across the tier boundary.**
Blueprints narrow within a tier; they never widen across it — otherwise
any blueprint would bypass the guard. Audience is authoritative;
`allowed_skills` selects a subset of what the tier already grants.

### 3.4 Deliberately NOT this proposal

- **Action-level audience filtering inside one skill** was considered
  and rejected: it muddies pill-per-consumer (a skill serves one tier),
  requires annotation-convention surgery and per-audience description
  composition. Revisit only if a genuine single-skill multi-tier need
  appears.
- **Not issue #18**: this is tier *visibility*, not user-level
  authorization of dangerous operations. #18 (runtime operation
  authorization policy) is postponed indefinitely (2027-01-01): the
  leaning is to keep the enablement flag as the only consent fence —
  power skills ship disabled by default and enabling them is the user
  assuming the risk, consistent with the local-first,
  user-authoritative philosophy. The static model is then three layers:
  enablement (consent, wizard, `enabled_by_default`), audience (tier,
  this proposal), `allowed_skills` (per-agent narrowing). If #18 ever
  revives, it composes on top — the audience guard already gives it a
  mechanical boundary to hook into.

## 4. The plans verb map (first migration)

| Skill | Audience | Verbs |
|---|---|---|
| `assistant_plan_builder` | conversation only | `build`, `edit`, `status`, `cancel` |
| `agent_plans` (today's `system_plans`) | agents only | `schema`, `check`, `save`, `list`, `read` |
| `assistant_plan_conductor` | conversation only | `run`, `list`, `status`, `cancel`, `read` |

- Each concern has exactly one surface per tier: plans as *intentions*
  (builder), plans as *artifacts* (agent toolbox), plans as *runtime
  objects* (conductor). No `list` collision: conversational "list my
  plans" stays with conductor (richer: run state + allowlist);
  `agent_plans.list` is the authoring agent's naming-collision check.
- Conversational `read` moves from `agent_plans` to
  `assistant_plan_conductor` (inspection is conductor's natural territory;
  Bureau serves the same parsed+raw payload to both).
- `edit` is new: fetch the existing plan's YAML mechanically, embed it
  plus the requested change in a follow-up authoring agent's context,
  revalidate, save with overwrite (consent is implicit in the user's
  explicit change request).
- Recursion dies at three layers: draft-time roster (assistant-only
  ids are unknown vocabulary for plan steps), runtime middleware guard,
  and the existing interlocks. Scheduled launches never needed the
  skill (scheduler crons are a deterministic surface); future plan
  composition, if ever wanted, is a dedicated *validated* `plan` step
  type — not the generic skill-step route through conductor.
- Known cost, accepted: agents can no longer observe plan states. If
  it chafes, a read-only observability exception is a two-line
  declaration change.

## 5. Migration steps

1. **Mechanism**: `audiences` attribute + discovery surfacing +
   audience parameter on `/capabilities` + Bureau fetch + middleware
   tier guard. Fold `conductor.poll`'s hidden-action precedent into the
   model conceptually (scheduler-facing, never advertised).
2. **Plans migration** *(landed 2027-01-01)*: the three skills moved and
   renamed per §4 (`assistant/` and `agent/` categories), conversational
   `read` moved to `assistant_plan_conductor` (with the plan-name traversal
   guard), `edit` added to `assistant_plan_builder`, blueprint
   `allowed_skills` → `agent_plans`, cards rewritten; `agent/` and
   `assistant/` shipped with package inits. Sweep of shipped plans for
   conductor step references: no shipped plans existed outside user
   state, and the code-owned routine blueprint in
   `bureau/routines.py` was updated to `agent_plans`. Shipped-plan
   sweep: the only existing plan file (user state,
   `sentinel_guardian.yaml`) references no renamed ids. The
   `system_routines` skill (whose seed `plan_authoring` routine was
   the superseded authoring path) was parked with a debt note — the
   conversation keeps ONE authoring spawn surface
   (`assistant_plan_builder`); the Bureau routine registry stays
   dormant for a future second routine.
3. **Routing probes**: evaluation-suite queries asserting the right
   skill wins per verb and tier ("create a plan that…", "run the
   morning plan", "what format do plans use", "what's in my morning
   plan"), in both enablement states of the builder.
4. **Docs**: skill-standard.md (audience declaration), routing doc
   (tier payloads + guard), AGENTS.md (the §2 principle for adding
   skills). Delete this proposal, folding the durable content into
   those pages.
