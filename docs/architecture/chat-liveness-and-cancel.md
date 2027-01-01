# Chat Liveness & Cancellation — Technical Reference

How the chat path (Polaris → PyBridge → LLM backends) decides when an
exchange has died, and how the user stops one that is alive. The
governing contract came out of the slow-model rework (dev012, 2026-12);
the #35 agent-run cancel is the same contract shape applied to Bureau
runs. Read this before touching `framework/llm/*`,
`chat_completion`, or the com-ring exchange keybindings.

## Principles

- **A waiting user is never interrupted by the framework.** If an
  operation is making progress there is no wall-clock cap — patience
  is the user's to spend, and the escape hatch (Ctrl+C) is always one
  key away.
- **The framework detects death, not slowness.** The thing worth a
  timer is *stall* — silence. A stream emitting tokens never times
  out, regardless of total duration.
- **Cancellation is user-authoritative** — no token, no confirmation.
  Stopping work is not a grant (contrast the consent cards, #18/#26,
  where authorization *is* the mechanism). The settlement is
  mechanical: pills and labels, never synthesized "I stopped" speech —
  silence beats a recording.

## Liveness timeout policy

Interactive calls have **no total-duration cap**. Two detectors
replace the old layering (`framework/llm/litellm.py`; per-provider
keys in `resources/contracts/framework.config.yml` under `llm.providers`):

| Detector | Default | Fires when |
|---|---|---|
| `first_chunk_deadline` | 600 s | No sign of life within the budget. For non-streaming calls the complete response IS the first token, so it bounds the whole call — which still defeats keep-alive-trick providers (blank keep-alive bytes are NOT progress for this timer). Covers cold local-model loads. |
| `stall_timeout` | 300 s | A *silent* gap between consecutive stream chunks once bytes flow. A healthy stream emitting one token a minute never fires it. |

- `0` disables a detector (unbounded). An override that fails to parse
  also means unbounded — fail-open, never a shorter timeout than
  intended.
- The legacy `response_deadline` key (whole-call wall-clock cap) is
  honored as fallback for `first_chunk_deadline` but is otherwise
  retired: it was the layer that fired precisely on willing long
  waits.
- Per-read transport `request_timeout` (default 300 s) still applies
  below the detectors; real network limits are respected, never
  fought — TCP keepalive/EOF, providers hanging up, proxies dropping
  idle connections surface via the stall deadline or an immediate read
  error.

**Unattended runs keep wall-clock caps** (`orakle.offload.timeout`,
`bureau.agent_timeout`): "the user would have waited" is unobservable
when nobody is watching, and a cap prevents zombie runs.

## The chat-turn cancel contract

Mirrors `/agent/run/<run_id>/cancel` (#35) layer by layer:

- **PyBridge** (`framework/pybridge.py`) — `/framework/chat`
  registers each turn in ChatManager's registry under a client-supplied
  `turn_id` (server-generated fallback for callers that don't care).
  Two triggers cancel:
  - **Explicit** `POST /framework/chat/cancel` — exists because TCP
    teardown timing is unreliable with keep-alive streams: the client
    cancels by address even while the connection is open.
  - **SSE disconnect** — the generator's `GeneratorExit` marks the
    turn cancelled before unwinding (a disconnect is an implicit user
    stop).
  The wrapper also closes the engine generator deterministically in a
  `finally` — GeneratorExit is delivered inside `chat_completion` at
  its current yield point instead of waiting for GC finalization
  (previously the only, accidental-and-late, cancellation).
- **LLM backends** (`framework/llm/base.py`, `litellm.py`,
  `ollama.py`) — every streaming response registers with the backend;
  `cancel_stream()` closes the underlying HTTP stream from the
  endpoint thread, so the engine's blocked read raises at once. For a
  local runtime this is what actually frees the generation slot.
  Unregistration happens in the stream chain's `finally` (exhaustion,
  error or GeneratorExit — never GC-late). Background non-streaming
  jobs never register.
- **ChatManager** (`chat_completion`) — checks
  `chat_turn_cancelled(turn_id)` at every yield boundary: each
  arriving chunk, each sentence/TTS dispatch, the tail flush. A
  cancelled turn closes the middleware chain deterministically and
  unwinds. Both cancel flavors — boundary-hit (`_ChatTurnCancelled`)
  and the stream aborted underneath the engine (which surfaces as a
  transport error) — convert to the same settlement, never an error
  surface.
- **Settlement** — the partial text persists with a mechanical
  `\n_orakle_status_|chat_cancelled\n` pill, in the in-memory history
  AND the conversation log (`chat_memory.add_entry`): a cancelled
  exchange must not look unanswered, and the log is not the memory
  corpus — GREEN's mining simply sees a truncated answer. The
  system prompt teaches the marker (see
  `framework.chat_manager.system_prompt.mu`): mid-sentence by design,
  never claim completion, acknowledge naturally if the user follows
  up.

## Polaris grammar: two verbs

`polaris/components/com-ring.js`. The axes are split deliberately —
"Ctrl+C stops a live run: the work-stopper, cleanly split from
Escape's playback-axis controls":

- **Ctrl+C — stop (work axis).** Any in-flight exchange: agent runs
  keep the #35 path (`/agent/run/<id>/cancel`), plain chat turns post
  `/framework/chat/cancel` with the turn id. Playback is torn down
  immediately (a stopped answer must not keep talking out its last
  synthesized clip) and a transient "Answer stopped" label flashes on
  the status line (guarded by the `exchangeCancelled` flag so the
  `loading stop` / `thinking stop` / `completed` handlers don't wipe
  it). The "Thinking… (Control+C to stop)" hint is the discovery
  surface. Guards keep legitimate copy working: a text selection or
  editable focus passes through.
- **Escape — mute (playback axis).** First press during an exchange
  mutes playback for the rest of it; text keeps flowing as silent
  fast-karaoke and the full answer completes into the record. Second
  press is a no-op. Idle Escape still hides the window.
- **The hold-Esc gesture is retired** (was #19 item 3): "silence the
  display but keep generating" was a half-measure that read as a stop
  without being one, and the real stop now exists. Its machinery
  (`armEscapeHold`/`silenceExchange`/`exchangeSilenced` and the keyup/
  ring-release mirrors) is gone.

## Splash window

The frameless splash has a visible ✕ (`polaris/html/splash.html`)
wired to the same quit path as Alt+F4. Quitting during startup is
clean: the startup flow bails silently when
`performShutdown`/`isShuttingDown` is already active — services
SIGINT'd mid-start otherwise surface as a bogus ServiceManager "start
failure", and the startup tail (tray creation, provider fetch,
tooltip) must not run against a dying app. `checkConfigAndProceed`
never opens the wizard mid-quit; `truncateMiddle` tolerates a failed
provider fetch.

## Deferred

Making **Orakle-side skill execution** itself cancelable (run-level
cancel into the capabilities manager) is a larger surface, deferred
until the chat path proves the pattern. Until then, a cancelled turn
stops issuing new Orakle calls and abandons the in-flight one at the
HTTP layer via the boundary checks above.

## Related

- GitHub issue #35 (agent run cancel — the contract this generalizes)
- [polaris-windowing-model.md](polaris-windowing-model.md) (splash and
  window lifecycle, composer grammar)
- [orakle-routing.md](orakle-routing.md) (selection and dispatch, whose
  per-turn composition the boundary checks unwind)
