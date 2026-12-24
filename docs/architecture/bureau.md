# Bureau reference

Bureau is the agents-and-orchestration server of the Ainara framework: it
hosts long-running agentic work (ephemeral agents spawned per task) and the
**Conductor**, the DAG-based plan orchestrator. It is a Flask REST server
(`ainara/bureau/server.py`, default `127.0.0.1:8010`), started alongside
Orakle by Polaris or `scripts/scheduler.py`.

This page records the facts learned while integrating the conversational
plan-trigger skill (`orakle/skills/system/conductor.py`, 2026-12-24); the
open gaps it exposed are tracked in
`docs/proposals/conductor-jobs-surface.md`.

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
3. **Conversation**: the `system_conductor` Orakle skill POSTs to
   `POST /v1/conductor/plans/<name>/run`. Gated deny-by-default by
   `bureau.plan_runner.allowed_plans` (declared in
   `resources/config.schema.json`); with an empty allowlist the skill is
   advertised as observe-only (`list` / `status`).

## Outcome surfaces (today)

- **Status**: `GET /v1/conductor/status` — per-plan `state`
  (`idle|running|failed|stopped`), last run, last result, last failure.
  Exposed conversationally by the skill's `status` action.
- **Forensic reports**: written per run to
  `<logging.directory>/bureau/reports/plan_<name>-<ts>-<run_id>.md`
  (honours the local logging directory like every other log; suppressible on
  success via `avoid_report_if`).
- **Failure notification**: on failure (when `on_failure: notify`) a message
  is routed to the connector target `conductor_notifications` — which is not
  configured by default, so in practice the report file is the only reliable
  surface.

## Known gaps

Outcome **push delivery into the conversation**, plan-level **cancel from a
conversation**, and a uniform job record across plan runs and agent runs do
not exist yet — see `docs/proposals/conductor-jobs-surface.md` for the staged
design (job registry in Bureau → poll-on-turn trail delivery → cancel/jobs
skill actions → Polaris panel).
