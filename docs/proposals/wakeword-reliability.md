# Proposal: Reliable wake word (Phase D)

**Status:** Active — the remaining phase of the STT pipeline rework.
**Owner:** Rubén + agent
**Date:** 2026-12-28
**Related:** the shipped pipeline is documented in
[voice-pipeline.md](../architecture/voice-pipeline.md); issue #20. The
transport/accumulator/correction stages (A/B/C) shipped 2026-12-28 —
this proposal carries forward ONLY the wake-word reliability design and
the still-open diagnostics from the rework.

## Motivation

The wake word is the last hands-free piece that did not go through the
rework. It has no fallback (by design — dictation degrades to the
frozen MediaRecorder path on socket outage; wake word stays down) and
its false-negative/positive behavior was never tuned. Everything below
targets the `aye_nah_rah` openWakeWord model over the unified `/audio`
socket's wakeword branch.

## Design

1. **Silero gate in front**: only voice reaches the detector (the
   streaming VAD from the rework runs always in pybridge already —
   reuse it as the gate).
2. **N-of-M confirmation**: 3 of 5 frames (~400ms) above threshold
   (deque maxlen=5) instead of a single-frame trip.
3. **Semantic verification**: on trigger, greedy whisper over the last
   2s of `pcm_history` (~300ms); if the phrase does not appear
   normalized, cancel.
4. **`model.reset()`** after every firing (already implemented in the
   socket path — keep).
5. **Cooldown 4s** (fix the stale "2s" comment) + WS reconnection
   logic.
6. **A/B against pre-trained `hey_jarvis`** + TTS self-hearing test (see
   diagnostics below).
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

## Diagnostics (5-minute scripts from the rework audit)

1. **Chromium DSP**: record 10s with a fan in the background, with and
   without flags, and listen. If they sound equally dirty → the DSP is
   not applied in PipeWire → RNNoise filter as fallback. **STILL OPEN.**
2. **TTS self-hearing**: play Kokoro with wake word active and watch the
   scores in logs. If they rise while Polaris speaks → echoCancellation
   is not acting → own-voice false "Hey Ainara".
3. **Model A/B**: load `hey_jarvis` next to `aye_nah_rah`; music/TV in
   the background for 1 min; compare score traces. Jarvis sleeps and the
   custom sings → model quality is the root cause.
4. **Ghost messages**: wake word active, say nothing, check if text
   appears in the chat (hallucination in silence). With `vad_filter`
   already active: if they appear, noise is entering BEFORE Silero
   (capture).

## Leftovers from the rework (not wake-word, tracked here so they
## do not get lost)

- **Latency budget check on real voice**: warm phrase decode measured
  3.34s for 2.4s of adversarial audio (capped chain); clean speech
  decodes faster — confirm §budget holds on the user's machine (§8.6 of
  the rework, live-verified conversationally but not formally timed).
- **Coexistence soak**: dictation while Kokoro speaks and the chat LLM
  generates — cpu_threads headroom and Silero/VAD contention check.
- **Accumulator edge tests**: mid-turn manual edit + incoming phrase;
  PTT release during correction flight; WS drop mid-turn → fallback
  path.
- **[ViewTrace] / debug logging cleanup** in com-ring.js and
  chat-display.js at merge time.
- **Tab-while-typing re-enable** — direct element transition once
  `one-window-surface.md` merges.
- **Recalibrate `shouldReview`** to 0.70–0.75 (now that phrases are
  segmented; correction pass changed the trade).
- Phase E ideas (GPU reopen, word-level highlighting, beam-5 re-decode
  on low confidence, rolling live partial, speaker verification layer as
  reliability signal) live in the rework's git history — revisit on
  demand, none scheduled.
