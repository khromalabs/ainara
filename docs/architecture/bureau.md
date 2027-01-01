# Bureau reference

Bureau is the agents-and-orchestration server of the Ainara framework: it
hosts long-running agentic work (ephemeral agents spawned per task) and the
**Conductor**, the DAG-based plan orchestrator. It is a Flask REST server
(`ainara/bureau/server.py`, default `127.0.0.1:8010`), started alongside
Orakle by Polaris or `scripts/scheduler.py`.

This page records the facts learned while integrating the conversational
plan-trigger skill (`orakle/skills/system/conductor.py`, 2026-12-24) and the
contracts added since: the completion watch (§ Outcome surfaces) and the
plan-cancel protocol (§ Cancelling a run).

## Components

| Module | Role |
|---|---|
| `server.py` | Flask app; agent step execution, step registry, conductor REST endpoints |
| `conductor.py` | Plan loading, DAG execution, locks, forensic reports, failure notifications |
| `plan.py` | Plan YAML parsing/validation (`Plan`, `StepNode`) |
| `scratchpad.py` | Per-run scratchpad: step outputs, static bindings, dotted-path refs |

## Conductor plans

- **Location**: `<config directory>/bureau/*.yaml` (derived from the config
  file actually loaded, so `AINARA_CONFIG` redirects it consistently).
- **Shape**: DAG of steps (`type: agent` or `type: skill`), plan-level
  `on_failure` (default `notify`), `max_parallel` (default 4),
  `scratchpad_max_chars` (default 10000), declared `variables` with defaults.
- **Safety gates inside the plan**: `avoid_step_if` skips a step based on a
  dot-path into an earlier result; `avoid_if` (between plans) blocks a run
  when a conflicting plan is executing; a per-plan `threading.Lock` means two
  runs of one plan never overlap.
- **Determinism contract**: plans are deterministic artifacts. Runners choose
  *which* plan and *which declared variables*; nothing composes or reorders
  steps from a conversation.

## Execution model

- Each plan run executes in a Bureau **daemon thread** — outside every Orakle
  skill timebox. Skill steps call Orakle via `call_skill` in a subprocess
  whose timeout is bracketed against the step's `execution_timeout`
  (default 300 s); agent steps spawn Bureau agents.
- The Orakle middleware brackets **agent** spawns with
  `bureau.agent_timeout` (default 600 s) and polls — that pattern is for
  work bounded by one turn (see #26). Plan runs are deliberately *not* polled;
  they are fire-and-observe.
- Shutdown (`Conductor.shutdown()`) terminates running `conductor-*` steps
  via the same `_terminate_step` machinery used for aborts.

## Trigger paths

1. **Cron**: `scripts/scheduler.py` schedules plans from `scheduler.yaml`
   (`plans:` entries, optional per-schedule `variables:`).
2. **CLI**: `scheduler.py --run-plan NAME [--var name=value]`.
3. **Conversation**: the `assistant_conductor` Orakle skill POSTs to
   `POST /v1/conductor/plans/<name>/run`. Gated deny-by-default by
   `bureau.plan_runner.allowed_plans` (declared in
   `resources/contracts/framework.config.yml`); with an empty allowlist the skill is
   advertised as observe-only (`list` / `status`).
4. **Cancellation**: `POST /v1/conductor/plans/<name>/cancel` (see below).

## Cancelling a run

Cancellation is **cooperative and run-scoped**. `cancel_plan` aims a flag
(`plan_name -> run_id`) at the CURRENT run; the executor consumes it between
poll cycles (latency ~seconds) and — same machinery as a plan-failure abort —
stops launching new steps, terminates the ones in flight and marks the plan
`stopped` with failure reason `"Cancelled by user request"`. Two guarantees
fall out of the run-scoping:

- a cancel racing a natural completion is dropped at finalize; it can never
  leak into the NEXT run of the same plan;
- a cancel landing in the trigger-to-executor window aborts the run before
  any step launches.

The skill exposes this as `action='cancel'` behind the **same allowlist as
`run`** (cancelling is at least as sensitive as triggering). The stop itself
is confirmed mechanically by the completion watch (below) as a `stopped`
terminal event through the notification pipeline — the trigger receipt only
says the cancel was requested. The endpoint returns 404 (unknown plan) / 409
(nothing running); cancel latency is accepted over synchronous termination
because it keeps the endpoint race-safe against step harvesting.

`GET /v1/conductor/status` additionally publishes `running_steps` (sorted
step names) while a plan is executing, so surfaces can show what a running
plan is doing right now.

## Outcome surfaces (today)

- **Status**: `GET /v1/conductor/status` — per-plan `state`
  (`idle|running|failed|stopped`), last run, last result, last failure, and
  `running_steps` while running. Exposed conversationally by the skill's
  `status` action.
- **Forensic reports**: written per run to
  `<logging.directory>/bureau/reports/plan_<name>-<ts>-<run_id>.md`
  (honours the local logging directory like every other log; suppressible on
  success via `avoid_report_if`; cancelled runs are recorded with the
  cancellation as failure reason).
- **Failure notification**: on failure (when `on_failure: notify`) a message
  is routed to the connector target `conductor_notifications` — which is not
  configured by default.
- **Completion watch (the reliable surface)**: the `assistant_conductor` skill
  schedules itself (`default_schedule`, one-minute interval, overridable via
  `scheduler.overrides.assistant_conductor`) and polls `/v1/conductor/status`. Bureau's
  per-plan `last_run` timestamp only changes when a NEW run starts and
  survives the run's transition back to `idle`, so diffing it against a map
  persisted in the skill's data dir (`conductor_plan_watch.json`) yields
  exactly one event per completed run — even for runs that start and finish
  entirely between two polls, or finish while Orakle is down (reported once
  on the first poll after restart). Events carry mechanical facts only
  (plan, run start, state, failure detail, synthetic id `plan:last_run`) and
  flow through the scheduler push channel → NotificationManager →
  consolidation. Idle/error polls return an empty result, discarded by the
  notification manager's emptiness filter — silence by construction. Noise
  gate: `bureau.plan_runner.notify` = `always` (default) | `failure` |
  `never`; suppressed events are still tracked, so toggling never replays
  old runs. The `poll` action is deliberately absent from the skill's
  advertised `Literal` — it is a framework-facing surface consumed by the
  scheduler, which never reads annotations.

## Known gaps

A **uniform job record** across plan runs and agent runs (Bureau-owned
registry with list/get/cancel), a `jobs` listing skill action, the #18
posture migration for the allowlist gate, and a Polaris jobs panel do not
exist yet. Provenance for the completion watch is carried by
`plan_status`/`current_run_id` for now; the registry becomes necessary the
same day agent runs join the watch (background agent missions), since the
conductor skill cannot watch Bureau's whole agent registry without spamming
itself with conductor-step agents.
