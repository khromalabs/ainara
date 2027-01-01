# Voice pipeline architecture

Canonical reference for the STT/voice pipeline reworked by the
stt-pipeline-rework proposal (shipped 2026-12-28, A/B/C live-verified;
the remaining wake-word work lives in
`docs/proposals/wakeword-reliability.md`). This page holds the
contracts and decisions; the field-lessons narrative is git history.

## Pipeline at a glance

```
[PTT press]
  → AudioWorkletNode (float32 PCM, native rate)          polaris/services/voice/
  → WS /audio (pybridge, ONE unified socket)             binary = PCM, text = control
       {"type":"mode","value":"wakeword"|"dictation"}
       {"type":"turn_start"} | {"type":"turn_end"}
  → pybridge: soxr resample @16k → Silero streaming VAD endpointing
  → per closed phrase: transcribe_pcm() greedy (beam_size=1)
  ← {"type":"phrase", "text", "confidence"}              raw, immediate
  → Polaris: per-turn accumulator APPENDS into the float input
  [PTT release] → {"type":"turn_end"} → final flush phrase
  → pybridge: LLM correction pass over the turn's raw text
  ← {"type":"corrected", "text", "turn"}                 async, non-blocking
  → Polaris: swap raw ⇢ corrected in place (fail-open)
```

Design principles:

- One unified audio socket; Silero runs **always** in pybridge (VAD gate
  for wake word, endpointing for dictation).
- Greedy per phrase; the whole gesture (PTT release) stays authoritative
  at turn level — phrases are never dispatched as independent chat
  messages.
- The webm → temp → ffmpeg → wav chain is dead: `transcribe_pcm(pcm:
  float32 @16k)` is the only live capture path. `POST /framework/stt`
  remains as legacy/compat (and for the `whisper` remote module).
- Duration cap on every capture path (`stt.streaming.max_turn_seconds`,
  default 600).

## The `/audio` socket protocol

Client → server: binary frames are float32 mono PCM at the declared
capture rate (no client-side downsampling — the server resamples with
soxr, which killed the `downsampleBuffer` aliasing bug). Text frames:

- `hello` {sample_rate} — first frame of a connection
- `mode` {value: wakeword | dictation | off}
- `turn_start` / `turn_end` — dictation turn lifecycle

Server → client (JSON):

- `{"type": "wakeword", "detected": true, "model", "score"}`
- `{"type": "phrase", "text", "confidence"}` — a phrase closed by
  endpointing, already transcribed
- `{"type": "transcription", "text", "confidence", "language", "turn"}`
  — the turn summary (concatenated phrases, weakest-link confidence),
  keyed by a monotonic server-side turn id
- `{"type": "corrected", "text", "turn"}` — the LLM correction pass
  result, keyed by the same turn id; may never arrive (fail-open)
- `{"type": "error", "message"}`

WS reconnection with backoff lives in VoiceSession. When the socket is
down, capture falls back to the legacy MediaRecorder → `/framework/stt`
path — **frozen**: entered only when the socket is down, extended never,
its known bugs (e.g. the replace bug) not fixed there. It covers PTT
dictation ONLY — wake word runs over the socket too, so a socket outage
leaves wake word down. Degradation is user-visible ("voice: limited"),
never silent.

## Phrase streaming (endpointing)

- `framework/stt/silero_stream.py` — stateful streaming wrapper around
  the Silero v5 ONNX sessions shipped inside faster-whisper (zero new
  dependencies). Streaming probabilities verified identical to the batch
  model; 0.28ms per 32ms frame.
- `PhraseSegmenter` closes phrases on silence:
  `stt.streaming.min_silence_ms` (default 600), threshold 0.4, minimum
  speech 250ms, 40ms trailing pad, 30s phrase ceiling (constant noise
  can never grow an unbounded transcription). Per-turn arm/reset — stale
  speech dynamics never bleed across turns.
- Each closed phrase transcribes greedily (`beam_size=1` — cheap enough
  to keep up conversationally) and ships immediately: the input fills
  **while** the user talks. No token streaming required.
- **Temperature fallback is capped at `[0.0, 0.2]` on the phrase path**
  (measured: the full 6-level ladder multiplies decode 3x on
  low-confidence audio — 2.64s → 8.11s for one 2.4s phrase — and the
  confidence gates drop that result anyway; clear speech never retries,
  so it pays nothing). The batch path keeps the full ladder.

## Per-turn accumulator (client)

The composer input **is** the accumulator. Dictation reaches it through
its own IPC channel (`stt-phrase`) and APPENDS with the shared join
rules (`framework/dictation-join.js`: smart spacing, capitalize after
sentence-ending punctuation, no leading space on empty input);
`typing-key-pressed` serves only actual keystrokes. There is no replace
path — the "dictation replaces my draft" bug class is structurally dead.

- Append-until-sent: a re-pressed PTT continues the same draft.
- Turn lifecycle: press opens the turn, release closes it; the
  `transcription` frame settles it. `stt.review` semantics:
  `off` sends blind on release; `on` always leaves the turn in the input
  for review; `auto` sends on release only if the input held no
  pre-existing text (dictation into an occupied draft always appends and
  stays for review). The accumulator draft clears only via the ✕, the
  exit-typing-mode clear on send, or the Esc hold-to-discard.
- **User edits are authoritative** — the user is the authority on their
  own machine; nothing overwrites touched text (see correction below).
- Esc contract (2026-12-28): on a real draft (> 12 chars, `minChars: 12`
  in the wiring) an Esc tap does NOTHING — the bar stays open and the
  draft intact; the ONLY Esc exit is the completed 1s hold-to-discard
  (frame flashes white→red while arming). Putting the bar away with
  content is the blur/switch-away path; the draft lands in the input
  history there anyway. Trivial drafts (≤ 12 chars) still discard
  instantly on tap. Pure logic in `framework/esc-guard.js`.
- The show key doubles as hold-to-talk while the composer is focused
  (dictate into what you are writing).

## LLM correction pass (Phase C)

Runs in pybridge after `turn_end` (daemon thread; the whole dictation
loop stays one transport). The deterministic surface — prompt contract,
message builder, mechanical guard — lives in
`framework/stt/correction.py`; pybridge and the offline eval harness
(`scripts/evaluation/tests/test_llm_correction.py`) consume the same
code. The LLM call itself never lives in that module.

- **Model**: the resident chat provider via LiteLLM (`stt.correction.model`
  overrides); `stt.correction.timeout_s` bounds the wait (default 25).
  The corrector instance is cached. It is a standalone completion with
  its own system prompt — NEVER ChatManager, which would wrap it in the
  assistant's persona and answer the user.
- **Prompt contract**: rewrite the transcription, never answer it; fix
  homophones, split/merged words, stutters, casing/punctuation; preserve
  language and register exactly; never add content (hotwords from
  `stt.modules.faster_whisper.hotwords` are the allowed-vocabulary hint);
  when unsure, keep the raw form; output corrected text only.
- **Mechanical guard** (`correction_diverges`): empty output, > 2×
  length, < 1/3 length → rejected, raw kept. Framework-computed, not
  prompt-hoped. Identical-to-raw output never ships a frame.
- **Fail-open, async**: phrases land raw and instantly; the corrected
  turn swaps in whenever ready. Any error, timeout or disabled config →
  nothing happens; raw text is already on screen. Silence (raw) beats a
  blocked input.
- **Client swap**: the `corrected` frame carries the server turn id;
  com-ring relays only when it matches the current turn; the composer
  replaces the raw turn text IN PLACE only while the draft still holds
  it verbatim — user edits, clears and sends are never overwritten.
- Offline validation: 52-utterance ES+EN eval set (homophones,
  merges/splits, stutters, casing, hotwords, clean controls) through the
  resident model at temperature 0 — fix rate, invention rate, guard
  behavior, language preservation.
- Config keys (schema in `resources/contracts/framework.config.yml`):
  `stt.correction.enabled` (default true), `stt.correction.model`,
  `stt.correction.timeout_s`, `stt.streaming.min_silence_ms`,
  `stt.streaming.max_turn_seconds`.

## Confidence, review and correction — division of labor

- **ASR confidence gates** decide whether a phrase is *trash* (below
  floor → dropped) — anti-hallucination duty.
- **LLM correction** fixes *imperfect but real* transcriptions — the
  weak-link confidence threshold (`shouldReview` at 0.80 ≈ avg_logprob
  −0.223, too strict) stops being a routing decision between "send
  blind" and "review window". `stt.review` keeps its user-facing
  meaning; the threshold is a recalibration candidate (0.70–0.75) now
  that phrases are segmented.

## Modularity seam

The rework rebuilt exactly the code it touched — it is NOT a general
com-ring refactor (an earlier attempt at fully decoupling com-ring from
"assistant interfaces" failed for lack of a state authority to cut
along — do not retry it).

- **`polaris/services/voice/session.js` (VoiceSession)** — plain
  renderer-side module owning AudioWorklet capture, the `/audio` WS
  client (framing, reconnect/backoff, fallback trigger), mode switching
  and turn lifecycle. Emits: `phrase`, `transcription`, `corrected`,
  `wakeword`, `error`, `state`, `turn_overflow`. Com-ring is a
  subscriber, nothing more. This is the contract future assistant
  interfaces would subscribe to; keep it small enough to actually hold.
- **`polaris/framework/voice-fsm.js` (VoiceFSM)** — the single state
  authority: IDLE → LISTENING → ENDPOINTING → PROCESSING → SPEAKING,
  with a validated transition table and logged rejections. LISTENING/
  ENDPOINTING authoritative, PROCESSING/SPEAKING informed mirrors.
  No private booleans shadow state. `canListen()` admits IDLE only;
  rejections are logged, never silent. The FSM settles to IDLE at BOTH
  the exchange tail and the TTS queue drain (two races, one guard: never
  touch a barge-in LISTENING) — the post-answer wedge (2026-12-28) came
  from the exchange tail running before playback started.
- **Electron constraint**: AudioWorklet needs a window context, so
  VoiceSession lives in the com-ring window's renderer — shared via
  module import, not an invisible extra window.
- **Explicitly out of scope**: conversation orchestration, TTS
  streaming, message queue, visualization, notifications, views.
  com-ring keeps all of that.
