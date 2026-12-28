# STT Pipeline Rework — Capture & Transport Architecture

> Reference note and working roadmap for the voice pipeline improvements.
> Graduated from local working notes. Based on a full audit of:
> `polaris/components/com-ring.js`, `polaris/services/stt/whisper.js`,
> `ainara/framework/stt/faster_whisper.py`, `ainara/framework/pybridge.py`,
> `ainara/framework/wakeword/openwakeword.py`.
>
> Status: proposed. Supersedes the closed tracking issue #20 (fresh start —
> same diagnosis, re-scoped plan). This document is the single record for
> the whole STT rework: real-time dictation, the turn accumulator, the LLM
> correction pass, and wake-word reliability.

## 0. Goal and vision

Project motto: **"Just talk to her"**. TTS already delivers (streaming per
phrase, Kokoro on CPU, LLM streaming even with skills). STT is the missing
half for closing the Samantha-style conversational loop. Guiding principle:
everything that can run locally, runs locally (privacy by design,
sovereignty).

Current state: STT only works in a mostly silent environment. General diagnosis:
**it is not the model, it is the capture and transport architecture.** The
proof: `faster_whisper.py` already has Silero `vad_filter`,
`condition_on_previous_text=False` and reasonable parameters — the chain
around them wastes them.

The rework targets three concrete failures of today's PTT flow
(capture-everything-then-transcribe):

1. **No live feedback.** The user talks into a void; latency grows with
   turn length; long silences feed Whisper hallucinations.
2. **The replace bug.** A new transcription wipes text already present in
   the input instead of appending to it (drafting by voice is impossible).
3. **Raw ASR output.** Commercial voice services run an LLM pass over the
   transcription to fix recognition errors; we currently ship raw Whisper
   text.

STT experience is a central product element: if voice input frustrates,
users revert to typing and the voice-first paradigm fails. The real metric
is not WER but: *does the user still reach for their voice tomorrow?*

## 1. Lessons from the field (r/LocalLLaMA)

A LocalLLaMA thread on local dictation pipelines (paraphrased takeaways),
absorbed into this design:

- **Small ASR + memory-resident LLM correction ≈ near-perfect dictation.**
  A user runs whisper-small on constrained VRAM and compensates with their
  already-resident daily-driver LLM (~9B) as a correction pass; results
  allow fluid dictation "with almost no errors to correct". Latency is the
  local advantage: correction rounds happen in-memory, no network.
- **Multi-model fusion fails in practice.** Fusing transcripts from several
  ASR engines with custom vocab never converged ("all models behave
  slightly differently in edge cases"). One ASR + one corrector is the
  proven shape. → We build ONE transcript path, not an ensemble.
- **Quantization is free speed.** Quantized Whisper shows no measurable
  accuracy loss over hour-long recordings while speed scales down with
  model size. → faster-whisper `int8` stays the factory default (already
  the case); no reason to revisit float32 defaults.
- Cloud ASR (Cohere Transcribe, audio-token LLMs like Voxtral/Granite
  Speech) was mentioned, but those trade away the local-first principle;
  the pipeline *shape* (ASR + resident LLM filter) is the transferable
  idea, not the specific models.

## 2. Map of the current architecture

```
[Mic + Chromium DSP (getUserMedia, flags OK)]
    → MediaRecorder (audio/webm, full recording)
    → Blob → POST /framework/stt (multipart)
    → temp file → faster-whisper → JSON {text, confidence}
    → shouldReview() → direct send or review window
```

Parallel existing paths:

- Wake word: AudioContext → JS downsample → WS /wakeword → openWakeWord → raw scores
- Legacy `listen()` in Python: PyAudio + energy VAD → temp wav → transcribe_file

Two structural facts the new design must respect:

- **MediaRecorder cannot stream**: with `start(timeslice)` only the first
  WebM chunk carries the header; the following ones are not decodable on
  their own. Real-time transcription therefore requires raw PCM capture.
- **The replace behavior is not a one-line bug**: transcription reaches the
  input through the same `typing-key-pressed` IPC used for simulated
  keystrokes, always preceded by `enterTypingMode()` which resets draft
  state (`chat-display.js`: `enterTypingMode()` then
  `this.textInput.value = key`). Patching `+=` there would leave the
  draft-history re-anchoring and typing-mode transitions wrong. Dictation
  needs its **own channel** with accumulator semantics.

## 3. Findings by module

### 3.1 com-ring.js (renderer)

- **All-or-nothing transcription on stop**: full blob with leading silence,
  pauses and tail. Latency grows with duration; silence feeds Whisper
  hallucinations.
- **MediaRecorder is a dead end for streaming**: with `start(timeslice)` only
  the first chunk carries the WebM header; the following ones are not
  decodable on their own.
- **Energy VAD only serves auto-stop** (wake word), never segments phrases.
  It sums the full spectrum: the PC fan weighs as much as the voice (if kept,
  use only bins < 4kHz).
- **`downsampleBuffer` decimates without a low-pass filter**: at rates that
  are not multiples of 16kHz it folds high-frequency noise onto the voice
  (aliasing).
- **`ScriptProcessorNode` is deprecated**, runs on the main thread.
- **No duration cap on the PTT path**: `audioChunks` grows unbounded with
  constant noise (Python `listen()` does have a 30s cap).
- DSP flags are already requested in `initializeAudioStream`
  (`echoCancellation`, `noiseSuppression`, `autoGainControl`, mono).
  **PENDING VERIFICATION**: that Chromium actually applies them on
  Linux/PipeWire (see tests §7).
- Useful existing hook: `shouldReview(text, confidence)` and
  `stt.onTranscriptionResult` are ready to receive per-phrase results.
- Bug confirmed by Rubén: the review window **replaces** the previous text
  instead of accumulating. Proposed fix: per-turn accumulator (clear per
  turn, not per phrase).

### 3.2 services/stt/whisper.js (API client)

- It is an OpenAI-compatible client; the model lives in pybridge (Python).
- `language: 'auto'` hardcoded in the formData: **misleading** (the server
  ignores it for the model). Clean up or remove.
- Unnecessary file chain: webm → temp → ffmpeg → wav → temp → server.

### 3.3 framework/stt/faster_whisper.py (pybridge)

- Language: RESOLVED — the Wizard forces `stt.language`, it is always used.
  Only pending: `initial_prompt` in English (put it in the session language).
- **Weak, biased confidence**: `min(exp(avg_logprob))` per segment. With the
  JS threshold at 0.80 this demands avg_logprob ≥ -0.223: strict. Long turns
  almost always go to review.
- **Unexploited gates**: faster-whisper applies `no_speech_threshold=0.6`,
  `compression_ratio_threshold=2.4` and `log_prob_threshold=-1.0` internally
  by default, but the code does not use that metadata for confidence or UI.
- **Bug**: empty result (VAD filters everything) returns confidence 1.0 →
  should be 0.0.
- **Latent bug**: hotwords loaded as a list; faster-whisper expects a string.
  Breaks when configuring real hotwords.
- **Context buffer (dynamic prompt)**: if garbage transcription gets in, it
  gets reinforced in a loop. Only append when confidence is above a floor.
- `cpu_threads` uses all physical cores: leave 2 free (Kokoro + LLM coexist).
- `ALLOW_GPU=False` hardcoded and VRAM detection disabled; DependencyChecker
  already knows about CUDA. Reopen when cuDNN is resolved
  (`nvidia-cudnn-cu12` pip wheels).
- Key opportunity: faster-whisper accepts **numpy float32 @16kHz directly** →
  kill the entire file chain with a `transcribe_pcm()`.

### 3.4 pybridge.py

- **Wake word fires on ONE frame** above threshold, no hysteresis, no
  confirmation. Explains the false positives ("any noise is the wake word").
- Comment says cooldown 2s, code sets 4s.
- **No reconnection**: if pybridge dies, the WS does not recover until the
  app is relaunched.
- flask_sock accepts binary and text frames interleaved → opportunity for a
  **unified audio socket**.
- `/framework/stt` (files) stays as legacy/compatibility.

### 3.5 framework/wakeword/openwakeword.py

- Custom `aye_nah_rah.onnx` model, trained with the official synthetic-voice
  (TTS) notebook, put in production directly. Customs trained on synthetic
  data are nervous with noise; the pre-trained ones (`hey_jarvis`...) carry
  far more real/augmented data.
- No VAD gate: all audio feeds the model (speex helps, does not save).
- No N-of-M: `process_chunk` returns raw scores; the N-of-M gating will be
  implemented in the socket handler (or via `threshold`/`trigger_level` of
  `predict()` if the openwakeword version is ≥ 0.5 — VERIFY version in
  requirements).
- **`model.reset()` is never called after firing**: internal state can drag
  over.
- TODO on its internal `vad_threshold`: known openWakeWord bug with
  onnxruntime (Conv shape error). Don't fight it: gate OUTSIDE with Silero.
- `download_models()` with `HF_HUB_OFFLINE=1`: fails silently, harmless.
- openWakeWord supports **verifier models** per wake word: a trainable second
  line of defense for "Ainara".

## 4. Target architecture

```
[PTT press]
  → AudioWorkletNode (float32 PCM, native rate; replaces MediaRecorder,
    retires the deprecated ScriptProcessorNode of the wake-word path)
  → WS /audio (pybridge, ONE unified socket):
       binary frames = PCM
       text frames = JSON control:
         {"type":"mode","value":"wakeword"|"dictation"}
         {"type":"turn_start"} | {"type":"turn_end"}
  → pybridge: soxr resample @16k → Silero VAD endpointing
       (min_silence 500–700ms)
  → per closed phrase: transcribe_pcm() greedy (beam_size=1)
  ← {"type":"phrase", "text", "confidence"}       (raw, immediate)
  → Polaris: per-turn accumulator APPENDS phrase into ChatDisplay input
  [PTT release] → {"type":"turn_end"} → final flush phrase
  → pybridge: LLM correction pass over the turn's raw text (LiteLLM,
     resident chat model or configured corrector)
  ← {"type":"corrected", "turn_id", "text"}       (async, non-blocking)
  → Polaris: swap raw accumulated text ⇢ corrected text (fail-open: on any
     correction error or user edit, keep the raw text)
```

Design principles carried through the whole plan:

- One unified audio socket; Silero runs **always** in pybridge (VAD gate
  for wake word, endpointing for dictation).
- Greedy per phrase; the whole gesture (PTT release) stays authoritative at
  turn level — phrases are never dispatched as independent chat messages.
- The webm → temp → ffmpeg → wav chain dies: `transcribe_pcm(pcm: float32
  @16k)` is the only live capture path. The `/framework/stt` file POST
  remains as legacy/compat (and for the `whisper` remote module).
- Duration cap on every capture path (10-minute class, resource concern).

## 5. Design details

### 5.1 Transport (AudioWorklet + unified socket)

- Client captures float32 PCM with an `AudioWorkletNode` and posts frames
  to the same WS as wake word. No client-side downsampling — the server
  resamples with soxr (kills the `downsampleBuffer` aliasing bug).
- `transcribe_pcm()` on the STT backend accepts numpy float32 @16k; the
  faster-whisper call reuses the (already sensible) defaults plus the
  quick fixes of Phase A (explicit gates, empty→0.0, hotwords string,
  session-language `initial_prompt`, `cpu_threads = cores − 2`).
- WS reconnection with backoff; capture falls back to the legacy
  MediaRecorder → `/framework/stt` path if the socket is down (feature
  degrades to today's behavior, never fails hard).
- **Fallback scope (minimal degradation, decided):** the legacy
  MediaRecorder → `whisper.js` client code is kept FROZEN — entered only
  when the socket is down, extended never, its known bugs (e.g. the
  replace bug) not fixed there. It covers PTT dictation ONLY: wake word
  runs over the socket too, so a socket outage leaves wake word down —
  no parity pretense. Degradation is user-visible (status hint, e.g.
  "voice: limited"), not silent. Retirement: MediaRecorder capture stops
  being reachable from the happy path when Phase B ships; delete it in
  the same cycle as Phase C. `POST /framework/stt` stays regardless
  (compat surface + the `whisper` remote module).

### 5.2 Real-time granularity: phrase-chunked streaming

True token-level streaming (SimulStreaming-style) would require a different
model wrapper and fights faster-whisper's segment model. Instead, the
server closes phrases with Silero endpointing and transcribes each closed
phrase immediately:

- Phrase boundary: `min_silence_duration_ms` 500–700ms.
- `beam_size=1` (greedy) per phrase on CPU — cheap enough to keep up
  conversationally; beam-5 re-decode only on low confidence.
- Each phrase returns as soon as the user breathes: the input visibly
  fills **while** they talk. This is the UX the commercial services sell;
  it does not require token streaming.
- **Temperature fallback is capped at `[0.0, 0.2]` on the phrase path**
  (measured 2026-12-28: the full 6-level ladder multiplies decode 3x on
  low-confidence audio — 2.64s → 8.11s for one 2.4s phrase — and the
  confidence gates drop that result anyway; clear speech never retries
  so it pays nothing). The batch path keeps the full ladder.
- Optional later enhancement (Phase D): rolling "live partial" over the
  in-progress phrase (~1s cadence, decode of the trailing window,
  discarded once the real phrase lands). Deferred — it doubles decode cost
  for cosmetic gain.

### 5.3 Per-turn accumulator (the replace-bug fix)

- A new IPC channel `stt-phrase` carries dictation phrases to
  ChatDisplay; `typing-key-pressed` keeps serving only actual keystrokes.
- The ChatDisplay input **is** the accumulator: each phrase is appended at
  the caret/end with smart spacing/casing joins (capitalize after
  sentence-ending punctuation; no leading space on an empty input).
- Turn lifecycle: PTT press opens a turn (`turn_start`), release closes it
  (`turn_end`). The `stt.review` semantics agreed in #19 carry over
  naturally — `off` sends the accumulated turn on release; `on` leaves it
  in the input for review; `auto` sends on release only if the input held
  no pre-existing text (dictation into an occupied draft always appends
  and stays for review).
- **User edits are authoritative.** If the user manually edits the input
  during a turn, the accumulator marks the draft dirty: auto-send is
  suppressed and the correction pass (§5.4) applies only if it can do so
  without clobbering edits (simplest safe rule: skip correction for that
  turn; raw text wins). The user is the authority on their own machine.
- **FSM refactor is a prerequisite, not an afterthought**:
  IDLE → LISTENING → ENDPOINTING → PROCESSING → SPEAKING, single authority
  replacing the soup of ~10 boolean flags (symptom: "not showing 2nd
  time"). PTT press/release, typing mode and the accumulator all consume
  the same state machine. The OS-level key-state poll
  (`polaris/framework/key-state.js`, built during #19) provides the
  reliable PTT-release edge. The FSM is a standalone module (see §5.6);
  com-ring consumes it instead of owning it.
- Known landmines in the current typing-mode web (all verified while
  fixing #19 — see `docs/architecture/polaris-windowing-model.md`): two sources
  of truth for typing mode (main-side flag vs renderer state) that
  diverge; the renderer component's own `isTypingMode` is never assigned
  (always `undefined`, so `typing-key-pressed` always re-enters typing
  mode); `ChatDisplayWindow.onBlur` sends a `set-typing-mode-state` event
  no renderer listens for (dead code), so typing mode persists across
  hide/show cycles; `exit-typing-mode` has multiple handlers across two
  windows with unclear ownership.
- PyAudio `listen()` and MediaRecorder become legacy; duration cap on
  every path.

### 5.4 LLM correction pass

- **Where**: pybridge (it already owns LiteLLM, config and the resident
  chat model). Exposed over the audio socket (`turn_end` → `corrected`
  frame), so the whole dictation loop stays one transport.
- **Model**: `stt.correction.model` if set, else the chat model — the
  field lesson: use the memory-resident daily driver; no second model is
  loaded for this. A small/cheap corrector remains an available option,
  not a requirement.
- **Prompt contract** (system-level, hard rules):
  - Rewrite the transcription; NEVER answer, continue or comment on it.
  - Fix ASR-typical errors: homophones, split/merged words, stutter and
    repetitions (the thread's "already filters out stuttering" behavior),
    wrong casing/punctuation, falsely capitalized proper nouns.
  - Preserve language and register exactly; never translate.
  - Never add content: facts, numbers, names may only be corrected if the
    raw text contains a plausible variant (hotwords from
    `stt.modules.faster_whisper.hotwords` are supplied as the allowed
    vocabulary hint). When unsure, keep the raw form.
  - Input: raw turn text (+ optionally the previous user turn for
    continuity); output: corrected text only.
- **Mechanical guard**: correction output that diverges implausibly from
  the input (e.g. > 2× length change, or empty) is rejected and raw text
  is kept. Framework-computed guard, not prompt-hoped.
- **Fail-open, async**: phrases land raw and instantly; the corrected turn
  swaps in whenever it is ready (streamed into the input when available).
  If the LLM errors, times out or is disabled, nothing happens — raw text
  is already on screen. Silence (raw) beats a blocked input.
- **Config keys** (added to `resources/config.schema.json`):
  - `stt.correction.enabled` (default: `true` once Phase C ships — the
    field evidence is strong and the fail-open path is safe; revisit if
    CPU contention with Kokoro/LLM proves annoying),
  - `stt.correction.model` (default: chat model),
  - `stt.streaming.min_silence_ms` (default 600),
  - `stt.streaming.max_turn_seconds` (default 600 — the duration cap).

### 5.5 Confidence, review and correction — division of labor

With an LLM corrector in the loop, the roles clarify:

- **ASR confidence gates** (Phase A quick fixes) decide whether a phrase
  is *trash* (below floor → dropped from the accumulator, or at minimum
  excluded from the dynamic prompt) — anti-hallucination duty.
- **LLM correction** fixes *imperfect but real* transcriptions — the
  weak-link confidence threshold (`shouldReview` at 0.80, effectively
  avg_logprob ≥ −0.223, too strict) stops being a routing decision between
  "send blind" and "review window": low confidence now just means
  "correction pass matters more". The `stt.review` modes keep their
  user-facing meaning (auto-send vs. review) but the smart threshold
  should be recalibrated (0.70–0.75) once phrases are segmented.

### 5.6 Modularity seam (voice input ONLY — scoped, decided)

The rework extracts exactly the code it is already rebuilding; it is
**not** a general com-ring refactor (an earlier attempt at fully
decoupling the com-ring design from "assistant interfaces" failed for
lack of a state authority to cut along — do not retry it here).

- **`polaris/services/voice/session.js` (VoiceSession)** — plain
  renderer-side module owning AudioWorklet capture, the `/audio` WS
  client (framing, reconnect/backoff, fallback trigger), mode switching
  and turn lifecycle. Emits events: `phrase`, `turn_end`, `corrected`,
  `wakeword`, `state`. Com-ring is a subscriber, nothing more. This is
  the contract future assistant interfaces would subscribe to; keep it
  small enough to actually hold.
- **FSM as a standalone module** — `polaris/framework/voice-fsm.js`
  (location negotiable): the single state authority; com-ring,
  VoiceSession and the accumulator all read it. No private booleans
  shadowing state.
- **Electron constraint:** AudioWorklet needs a window context, so
  VoiceSession lives in the com-ring window's renderer — shared via
  module import, not an invisible extra window.
- **Explicitly out of scope:** conversation orchestration, TTS
  streaming, message queue, visualization, notifications, views. com-ring
  keeps all of that.

## 6. Phased work plan

Each phase ships value alone.

### Phase A — Transport + accumulator (was: quick wins + kill the files)

Split into four independently shippable stages (each ≈ one commit/PR).
The deliberate re-order: A1 lands `transcribe_pcm()` BEFORE the
AudioWorklet so the inference refactor and the transport refactor never
change at the same time — the batch path temporarily keeps
blob → server → ffmpeg decode → numpy → `transcribe_pcm`, making it the
single inference entry point while the capture side is still legacy.
Regressions stay bisectable.

- [x] **A0 — faster_whisper.py quick fixes** (batch path, zero transport
  risk; SHIPPED). Explicit confidence gates per segment
  (`no_speech_prob > 0.6`, `compression_ratio > 2.4` — dropped segments
  logged at debug); empty result → confidence 0.0 (also covers the
  VAD-filtered-everything case); hotwords list → single comma-separated
  string; `initial_prompt` in session language (user-set prompt wins;
  en/es/fr/de/pt/it defaults, English fallback); dynamic prompt fed only
  above a confidence floor (`CONTEXT_PROMPT_FLOOR = 0.6`); `cpu_threads`
  = cores − 2 (min 2; Kokoro/LLM headroom).
- [x] **A1 — `transcribe_pcm(pcm: np.float32 @16k)` as the single
  inference entry point** (SHIPPED). Batch path decodes the blob
  server-side via faster-whisper's own `decode_audio` (PyAV, no ffmpeg
  subprocess) to numpy and calls it; shared segment processing lives in
  `_collect_transcript()` (gates, weakest-link confidence, dynamic-prompt
  floor). Input normalization: int16 rescaled to ±1.0, any-channel layout
  folded to mono; empty/silence → confidence 0.0; decode failures return
  the structured error. Verified E2E against real Kokoro speech wavs
  (file path ≡ PCM path, int16/stereo normalization, silence, bad file).
- [x] **A2 — AudioWorklet PCM capture + unified `/audio` socket**, built
  as the VoiceSession module (§5.6). SHIPPED — live-verified in daily
  use 2026-12-28 (PTT dictation over the socket, user report:
  "dramatic improvement of the STT experience"): server socket (hello/mode/turn control frames, binary
  float32 PCM, per-connection soxr `ResampleStream` @16k, wakeword
  branch with threshold/cooldown/reset + AINARA_WW_PROBE port, dictation
  branch buffering the turn → `transcribe_pcm()`, 10-min cap, legacy
  `/wakeword` frozen in place); client (`polaris/services/voice/session.js`
  + `worklets/pcm-capture-processor.js`): Blob-URL worklet attach,
  reconnect w/ backoff, mid-turn reconnect re-arms the turn, mode
  switching, [WakeWordWatch] diagnostics ported; com-ring: PTT dictation
  over the socket with the frozen MediaRecorder fallback (§5.1,
  user-visible "voice: limited" hint), wake word as a VoiceSession
  subscriber, `downsampleBuffer`/ScriptProcessor retired, shared
  `_handleTranscriptionResult()`. Server protocol verified E2E against
  real speech (dictation turn ≡ batch result, empty turn → 0.0,
  wake-word silence → no frames, garbage frames ignored, reconnect).
  Wake-word live soak stays with Phase D's testing; the legacy
  `/wakeword` route was deleted with Phase B (the unified socket is the
  only transport; `/framework/stt` stays as the compat surface).
- [x] **A3a — FSM refactor** (IDLE → LISTENING → ENDPOINTING →
  PROCESSING → SPEAKING; folds the #19 key-state PTT edges) as a
  standalone module (§5.6). SHIPPED, live-verified in daily use
  2026-12-28: `polaris/framework/voice-fsm.js` (validated transition
  table, context:
  source/triggerKey/typingMode; LISTENING/ENDPOINTING authoritative,
  PROCESSING/SPEAKING informed mirrors — voice-input scope per §5.6).
  com-ring: capture admission and the wake-word gate read the FSM
  (four-flag suppression check retired), VAD silence-wait maps to
  ENDPOINTING (speech resume returns to LISTENING), TTS playback hooks
  SPEAKING, teardown resets. **Show-key dual role folded in** (the
  original one-key design): UI hidden → F1 summons (unchanged); UI up
  and focused → the global-shortcut callback forwards the press to the
  renderer as hold-to-talk — the registration swallows the keypress
  before any renderer keydown could see it, which is why earlier
  in-window attempts never worked; the release edge comes from the OS
  key watch polling the held key (ptt-start now carries the actual key;
  F1–F12 mappings added to key-state.js for all three platforms).
  Inert during typing mode until A3b lifts the gate for
  dictate-into-draft — this also dissolves the Space conflict: Space is
  PTT only when the UI is hidden (the composer cannot be focused), F1
  is PTT when it is. Typing-mode landmine fixed:
  ChatDisplayWindow.onBlur's dead 'set-typing-mode-state' send (no
  renderer listener) replaced by a real `setTypingModeState()` mutator
  shared with the invoke handle. FSM transition table unit-tested (28
  checks: PTT loop, wake flow, both barge-in edges, invalid
  rejections, reset, events); F-key mappings verified against X11.
- [x] **A3b — `stt-phrase` accumulator IPC** with per-turn semantics
  (§5.3) as a thin consumer of the FSM. SHIPPED, live-verified in daily
  use 2026-12-28. Decisions locked with Rubén: **append-until-sent** (a
  re-pressed PTT/F1 continues the draft — no more typing the ending to
  avoid re-transcription), **✕ button clears** the draft, **Esc hides
  and preserves** it (reappears on reopen), mid-turn typing accepted
  (stall is fine; Phase C's correction pass must skip edited turns).
  **Space retired as a voice trigger** (follow-up): the show key is the
  only PTT key — hidden it summons, visible it is hold-to-talk; the
  separate `shortcuts.trigger` config key and its wizard field are
  removed (legacy config values inert). **Layered Esc** (follow-up,
  agreed 2026-12-27, retuned 2026-12-28): Esc peels one layer at a time
  and never destroys work by accident — composer → surface → app hide.
  Final contract: with a real draft (>12 chars, tunable in the wiring)
  a tap does NOTHING — the bar stays open, the arming glow recedes;
  only the completed 1s hold (white→red glow fade,
  `framework/esc-guard.js`, shared by both composer surfaces) discards;
  trivial drafts keep the old instant-discard muscle memory. Putting
  the bar away with content is the blur/switch-away path (the draft
  lands in the input history there anyway). Shipped:
  `stt-phrase` dictation channel appends into the draft via
  the shared join rules (`framework/dictation-join.js`: spacing,
  capitalize-after-sentence; both composer surfaces — floating bar and
  document composer — accumulate), `typing-key-pressed` keeps serving
  only actual keystrokes. Review modes: `off` sends blind; `auto`
  appends-and-reviews into an occupied draft (occupancy queried via
  `get-draft-occupied`, fail-safe occupied) and keeps the confidence
  gate from an empty one; `on` always appends for review. Second
  replace-bug half killed: the `typing-mode-changed` false broadcast no
  longer wipes the draft (flag flips never destroy content). The
  typing-mode gate on the show key is lifted: with the composer
  focused, F1 is hold-to-talk appending into the draft (dictate into
  what you are writing). Cross button lives in the floating bar; the
  document composer's Esc still abandons its draft (pre-existing
  semantics, untouched).

### Phase B — Phrase streaming (SHIPPED 2026-12-28, live-verified)

- [x] Silero endpointing in the dictation path: stateful streaming VAD
  wrapping the Silero v5 ONNX sessions shipped inside faster-whisper
  (`framework/stt/silero_stream.py`, zero new dependencies — streaming
  probabilities verified identical to the batch model, 0.28ms per 32ms
  frame); `PhraseSegmenter` closes phrases on silence
  (`stt.streaming.min_silence_ms`, default 600; threshold 0.4, min
  speech 250ms, 40ms pad, 30s phrase ceiling); offline checks in
  `scripts/evaluation/tests/test_phrase_segmenter.py`.
- [x] Per-phrase greedy `transcribe_pcm(pcm, beam_size=1)`; each closed
  phrase ships as `{type:"phrase"}` immediately; the turn summary
  (concatenated text, weakest-link confidence) keeps arriving as the
  `transcription` frame on turn_end so the client review modes keep
  their turn-level meaning. Never send each phrase as an independent
  message — the turn stays authoritative.
- [x] Live append while talking (client): VoiceSession emits `phrase`;
  com-ring appends into the draft via `stt-phrase` mid-turn (FSM stays
  LISTENING); on the summary the review/send decision runs WITHOUT
  re-appending — 'off' and empty-draft high-confidence 'auto' send and
  clear the accumulator draft; review paths leave it untouched.
- [x] Legacy MediaRecorder path demoted to fallback (A2 state); legacy
  `/wakeword` socket route DELETED (unified socket is the only
  transport); PyAudio `listen()` still legacy-retired.
- [x] Headless E2E against the live server: real speech streamed at
  48k over the socket → two bursts split at a 1s gap into two live
  `phrase` frames, turn summary = exact concat @ weakest-link
  confidence; warm phrase decode 3.34s for 2.4s of ADVERSARIAL audio
  with the capped temperature chain (see §5.2) — clean speech decodes
  faster (first pass succeeds, no retries).
- [ ] 5-minute test of Chromium DSP in PipeWire (§7); if it does not
  apply, RNNoise filter in PipeWire as fallback.
- [x] Live PTT mic run (2026-12-28, user: "works like a charm,
  dramatic improvement of the STT experience"): phrases appear in the
  input mid-speech; latency is conversational on real voice.

### Phase C — LLM correction

- Correction pass on `turn_end` (prompt contract §5.4, mechanical guard,
  fail-open streaming swap); config keys; schema + wizard exposure.
  - **Offline validation SHIPPED** (2026-12-28): the deterministic
    surface lives in `framework/stt/correction.py` (prompt contract,
    message builder, divergence guard — no LLM call in the module, so
    pybridge and the harness consume the same code);
    `scripts/evaluation/tests/test_llm_correction.py` runs two layers —
    guard unit checks (LLM-free) and a 52-utterance ES+EN eval set
    through the resident chat model at temperature 0. First run:
    45/45 error cases fixed or kept conservative where the raw form was
    plausible, 20 content-changing fixes, 0 inventions (8/8 clean
    controls content-preserved), 0 guard trips, 0 language swaps.
    Semantic pairs reviewed by hand. Next: socket wiring.
  - **Socket wiring SHIPPED** (2026-12-28): turn_end spawns the pass in
    a daemon thread (standalone completion — never ChatManager, which
    would answer the user); LiteLLM with bounded request_timeout and
    optional model override; corrector cached per connection; guard +
    identity skip; new `{type:"corrected", text, turn}` frame keyed by
    a monotonic turn id. Client: VoiceSession emits `corrected`; com-ring
    relays on turn match; the composer swaps the corrected text in place
    only while the draft still holds the raw turn verbatim (edits,
    clears and sends are never overwritten). E2E verified: real
    homophone fix delivered live (Ajo→Ojo).

### Phase D — Reliable wake word

1. Silero gate in front: only voice reaches the detector.
2. N-of-M confirmation: 3 of 5 frames (~400ms) above threshold (deque
   maxlen=5).
3. Semantic verification: on trigger, greedy whisper over the last 2s of
   `pcm_history` (~300ms); if the phrase does not appear normalized, cancel.
4. `model.reset()` after every firing.
5. Cooldown 4s (fix the comment) + WS reconnection logic.
6. A/B against pre-trained `hey_jarvis` + TTS self-hearing test (see §7).
7. Depending on results: retrain `aye_nah_rah` with more negatives and
   augmented noise, and/or train a verifier model.
8. **Multilingual / custom-name wake words** (product direction):
   `aye_nah_rah.onnx` only matches an English-like pronunciation of
   "Ainara" — the natural Spanish wording differs, breaking the
   hands-free magic for non-English users. Roadmap: select the wake
   model file(s) from `stt.language` (per-language .onnx set), and
   longer-term allow users to name their assistant freely, which means
   training a custom .onnx per name (openWakeWord synthetic-voice
   pipeline) shipped alongside — or instead of — the default. Interacts
   with item 7 (retraining) and the verifier idea: a custom name is a
   natural verifier-training use case.

### Phase E — Optional / later

- Reopen GPU: DependencyChecker + `nvidia-cudnn-cu12` wheels; large-v3
  `int8_float32` on machines with VRAM. Factory default remains CPU.
- Word-level highlighting with `word_timestamps=True` (with per-phrase
  segments, `avg_logprob` is nearly the phrase confidence already).
- Greedy per phrase + re-decode with beam 5 only if confidence is low (CPU
  economy).
- Rolling "live partial" over the in-progress phrase (§5.2).
- **Speaker verification layer** (candidate, not yet evaluated): enroll the
  user's voice once (speaker embedding); after capture, compare the segment's
  embedding against the enrolled voice print as a *reliability signal*, never
  a gatekeeper. Use cases: PTT captures dominated by another voice; optional
  second gate after the wakeword. It is speaker *verification* ("is this the
  user?"), deliberately not full diarization (fragile locally in the target
  environment: overlapped speech, identity swaps). Fail-open: verification
  failure degrades to normal transcription. Evaluate first on real noisy home
  audio (dinner-table noise, overlapping voices) measuring true/false-positive
  rates against a cosine-similarity check.

## 7. Recommended parameters

```python
# faster-whisper per phrase (dictation)
language=<config>,               # fixed by the Wizard
beam_size=1,                     # greedy; re-decode beam 5 only if conf low
vad_filter=True,
vad_parameters={"min_silence_duration_ms": 500-700, "threshold": 0.4,
                "min_speech_duration_ms": 250, "speech_pad_ms": 30-50},
condition_on_previous_text=False,
no_speech_threshold=0.6,         # anti-hallucination gate (make explicit)
compression_ratio_threshold=2.4, # anti-loop gate (make explicit)
log_prob_threshold=-1.0,
initial_prompt=<session language + context above confidence floor>,
# confidence
confidence = exp(avg_logprob) with gates; empty → 0.0
# review threshold: recalibrate to 0.70-0.75 after per-phrase segmentation
# (current 0.80 ≈ avg_logprob -0.223, too strict for the weak-link)
```

## 8. Testing & diagnostics

5-minute diagnostics (unchanged from the audit):

1. **Chromium DSP**: record 10s with a fan in the background, with and
   without flags, and listen. If they sound equally dirty → the DSP is not
   applied in PipeWire → RNNoise.
2. **TTS self-hearing**: play Kokoro with wake word active and watch the
   scores in logs. If they rise while Polaris speaks → echoCancellation is
   not acting → own-voice false "Hey Ainara".
3. **Model A/B**: load `hey_jarvis` next to `aye_nah_rah`; music/TV in the
   background for 1 min; compare score traces. Jarvis sleeps and the custom
   sings → model quality is the root cause.
4. **Ghost messages**: wake word active, say nothing, check if text appears
   in the chat (hallucination in silence). With `vad_filter` already active:
   if they appear, noise is entering BEFORE Silero (capture).

New for the dictation/correction scope:

5. **Correction eval set**: ~50 synthetic ASR-error utterances (real
   sentences with injected homophone/segmentation/stutter errors, ES +
   EN) → measure fix rate / content-invention rate of the correction
   prompt before wiring it live. The guard from §5.4 is validated here.
6. **Latency budget**: phrase latency (speech-end → text-in-input) must
   stay conversational (< ~1.5s CPU for typical phrases with int8);
   correction swap-in latency measured separately (non-blocking, so it is
   a quality metric, not a UX gate).
7. **Accumulator edge tests**: mid-turn manual edit + incoming phrase;
   dictation into occupied draft with all three `stt.review` modes; PTT
   release during correction flight; WS drop mid-turn → fallback path.
8. **Coexistence soak**: dictation while Kokoro speaks and the chat LLM
   generates — cpu_threads headroom and Silero/VAD contention check.

## 9. Open questions

1. Correction model default — **DECIDED: the chat model** (resident,
   zero extra VRAM); `stt.correction.model` stays as an opt-out for a
   dedicated tiny corrector.
2. Should the corrected swap be a silent replace, or a brief visual
   affordance (e.g. subtle flash) so the user understands the text
   changed? (Lean: silent replace + docs; the OCR-style weak-part
   highlighting from earlier drafts stays deferred.)
3. Correction context — **DECIDED: one previous user turn** (cheap,
   fixes cross-phrase consistency; never assistant messages) plus
   hotwords as the allowed-vocabulary hint.
4. Interaction with the `whisper` (remote OpenAI-compatible) module:
   streaming is faster_whisper-only initially; remote module keeps the
   legacy batch path. Acceptable?

## 10. Alignment with the vision

Mode 3 (direct send) is the one that sustains "Just talk to her": speaking
without looking at text. Fixed language + verified DSP + Silero phrases +
anti-hallucination gates + LLM correction (fail-open) + barge-in via
echoCancellation make it trustworthy for the first time. The accumulative
input with doubt highlighting (mode 2) remains a safety net, not a patch.

---

PS. TODO: also record the openwakeword version in requirements when verifying
the `trigger_level` question — it is the only missing datum in this note.
