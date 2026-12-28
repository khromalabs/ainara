# Proposal: Background job registry & result delivery (first consumer: Conductor plans)

**Status:** Draft (§3.2 delivery and §3.3 plan cancel: **implemented**
2026-12-24 — see §3.2a and §3.3)
**Author:** Rubén Gómez
**Date:** 2026-12-24
**Related:** Issue #12 (skill builder — the other gated meta-capability), Issue #18 (operation authorization policy — the posture layer these gates will migrate into), Issues #26/#35 (agent runs: poll bracket + user-facing cancel — the existing partial precedent)

---

## 1. Problem

Long-running work can be *started* from a conversation but its outcome never
returns to one. The concrete case that exposed the gap: the `system_conductor`
skill triggers Bureau Conductor plans (DAG workflows, potentially many agents
in parallel, minutes to hours). Bureau runs the plan in its own threads —
correctly outside every Orakle skill timebox — but from the user's point of
view the interaction is **fire-and-void**:

- **No delivery.** Nothing reports the outcome back. On failure Bureau sends a
  notification to a connector target (`conductor_notifications`) that does not
  exist in a default setup; on success only a forensic report file and the
  `/v1/conductor/status` endpoint are written.
- **No observation** (fixed interim: the skill now exposes `action='status'`).
- **No cancellation.** Agent runs can be cancelled from the conversation
  (middleware `_agent_runs` registry, #35), but a triggered plan cannot be
  stopped from the conversation at all — Bureau has no plan-level cancel
  endpoint.

The same gap class will hit every future capability that outlives its turn:
background jobs, parallel work, anything the steer capability would
interrupt. The conductor integration did not create the gap; it is the first
consumer that cannot be shoehorned into the synchronous patterns.

## 2. Precedents (why existing patterns don't transfer wholesale)

| Pattern | Works because | Why it doesn't transfer |
|---|---|---|
| **deep_recall** (thin skill, sync REST, 600 s budget) | The engine completes within one turn's budget | A plan run is minutes-to-hours; blocking the conversation on a poll is wrong |
| **Agent runs** (#26/#35: middleware spawns ephemeral Bureau agent, polls with `bureau.agent_timeout` bracket, cancel registry) | Bounded by an execution timeout; one poller per turn | The turn ends before the work does; there is no poller alive to deliver or cancel |
| **Inbox/messaging** | Push channel exists | It is for third-party content, not framework job lifecycle; no job identity, no cancel, no observation contract |

The conductor skill is architected correctly per doctrine (thin mechanical
trigger over a service-tier engine — same shape as deep_recall). What is
missing is the framework surface it assumed: **jobs, their delivery, their
observation and their cancellation**.

## 3. Design sketch

### 3.1 Job registry (Bureau-owned)

Bureau already tracks conductor plan runs (`plan_status`, run ids) and agent
runs (step registry). Formalize rather than duplicate:

- A uniform **job record**: `{kind: plan|agent, id, state, started, ended,
  outcome_ref}`. Conductor runs and Bureau agent runs both produce one.
- REST surface: list jobs (filter by state), get job, **cancel job** (plan
  cancel = terminate running steps + release the plan lock, reusing the
  shutdown/`_terminate_step` machinery that already exists for server
  shutdown).
- Ownership stays in Bureau; Orakle/Polaris only consume the API.

### 3.2 Delivery: mechanical trail events, not speech

Completion (success or failure) must reach the conversation as a **mechanical
trail record** — the same channel class as the digest trail — carrying
framework-computed facts only (plan name, run id, state, failure reason,
report path). The conversational delivery then words it in a later turn, per
the "one synthesis per turn" rule: the triggering turn ended with its own
synthesis ("triggered"); the outcome arrives as its own event, like an inbox
message, not as a second synthesis inside the old turn.

Delivery path options (to be decided):
- **(a) Poll-on-turn**: when a new user turn arrives, the middleware checks
  the registry for terminal jobs since the last check and injects trail
  records. Simple, local-first, no new transport; delivery latency = next
  user turn.
- **(b) Push via PyBridge → Polaris**: true async delivery even with no user
  turn; heavier (new event path into the conversation pipeline).

Start with (a); (b) can layer on later for proactive notification.

### 3.2a Decision (2026-12-24): poll-on-schedule through the notification
pipeline — implemented

A third path beat both options on simplicity, reusing machinery that already
existed on both ends: the `system_conductor` skill now **schedules itself**
(`default_schedule`, one-minute interval, overridable via
`scheduler.overrides.conductor`) and polls Bureau's `/v1/conductor/status`.
Bureau's per-plan `last_run` timestamp only changes when a NEW run starts and
survives the run's own state transition back to `idle`, so diffing it against
a map persisted in the skill's data dir (`conductor_plan_watch.json`) yields
exactly one event per completed run — even for runs that start and finish
entirely between two polls, and even for runs that finished while Orakle was
down (reported once on the first poll after restart). Emitted events carry
mechanical facts only (plan, run start, state, failure detail, synthetic
`id = plan:last_run`) and flow through the scheduler's existing push channel
(`/framework/queue/push` → NotificationManager → consolidation →
profile-evaluated notification). Idle/error polls return an empty `result`,
which the notification manager's emptiness filter discards — silence by
construction. Noise gate: `bureau.plan_runner.notify` = `always` (default) |
`failure` | `never`; suppressed events are still tracked, so toggling the
never replays old runs.

What this closes: plan-completion delivery (the §1 "No delivery" bullet) for
the *notification* surface. What remains open: a formal Bureau job registry
with cancel (§3.1) and cancel/jobs skill actions (§3.3) — delivery alone does
not give observation or cancellation.

### 3.3 Skill surface

`system_conductor` (or a successor `jobs` capability) grows:
- ~~`action='cancel'` with the same deny-by-default posture as `run`~~ —
  **DONE 2026-12-24** (same allowlist governs which plans may be cancelled
  from a conversation; the stop itself is reported by the §3.2a watch as a
  `stopped` terminal event, so the user gets mechanical confirmation);
- `action='jobs'` — registry listing (all kinds, not just plans) — open.

Plan-level cancel is implemented cooperatively (2026-12-24): Bureau exposes
`POST /v1/conductor/plans/<plan_name>/cancel`; `cancel_plan` aims a
run-scoped flag at the current run (a cancel racing a natural completion can
never leak into the next run), the executor stops launching steps, aborts
the in-flight ones with the same machinery as a plan-failure abort, and
marks the plan `stopped` with "Cancelled by user request" as the failure
reason. `GET /v1/conductor/status` also publishes `running_steps` for a
running plan (what is executing right now). The standalone uniform job
registry (§3.1) remains open — provenance for the watch is carried by
`plan_status`/`current_run_id` for now.

### 3.4 Polaris surface (later phase)

A jobs panel (running/completed, per-job outcome, cancel buttons) once the
registry and delivery exist. The wizard remains the configuration surface for
the allowlist/posture.

## 4. Staging

1. **Done (this task, 2026-12-24):** `action='status'` + honest trigger
   receipt in `system_conductor`; observe-only matcher steering when the
   allowlist is empty; `docs/architecture/bureau.md` reference page.
2. **Phase 1:** Bureau job registry + plan cancel endpoint. Cancel endpoint
   and cooperative executor protocol — **DONE 2026-12-24** (see §3.3); the
   standalone registry remains open.
3. **Phase 2 (delivery — DONE, superseded by §3.2a):** plan completion now
   reaches the user via the conductor skill's scheduled poll + notification
   pipeline. The registry-based poll-on-turn trail records remain relevant
   only for non-plan job kinds (agent runs), if ever needed.
4. **Phase 3:** `cancel` skill action — **DONE 2026-12-24**; `jobs` listing
   action and the #18 posture migration remain open.
5. **Phase 4:** Polaris jobs panel; the optional push delivery (option b) is
   unnecessary for plan completions — the notification pipeline covers it.

## 5. Non-goals

- No DAG composition from conversation (plans stay deterministic artifacts).
- No steering/interruption semantics for *steps* (steer is its own roadmap
  item; job cancel is coarse-grained and suffices for now).
- No new transport into the conversation pipeline in phase 1–2.
