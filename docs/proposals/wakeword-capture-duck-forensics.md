# Wake-word capture attenuation ("the duck") — forensic report

**Status:** OPEN — investigation paused 2026-12-23. Root cause not found.
Every in-app mechanism-level hypothesis has been experimentally eliminated.
The bug is real, reproducible on demand in Polaris, and does NOT reproduce in
any standalone harness built from the same Electron binary. Suspected layer:
Chromium audio service state machine (long-standing, present in Chromium 132
and 144) or machine-local (PipeWire/DMIC environment). Upstream report is
blocked only on a standalone repro.

Related: `docs/proposals/wakeword-reliability.md` (the rework's Phase D
design). This report is the evidence record for that phase; fold durable
findings into `docs/architecture/` when resolved.

## Symptom

- First wake-word utterance after app boot works; subsequent attempts require
  shouting. Persists for the rest of the session.
- Model threshold is 0.5 (pybridge `ainara.yaml` default; the polaris.json
  `wakeword.threshold` key is dead config — nothing reads it).
- Independent of the DSP flags: reproduces identically with EC/NS/AGC on
  (`{exact:true}`) and off (`{exact:false}`), and with the original
  plain-boolean constraints (which Chromium ignored — `getSettings()` proved
  APM stayed on regardless).
- Predates the Electron 34 → 42 upgrade (Chromium 132 → 144): the "works once,
  then shout" pattern was the original complaint before the jump. Version
  bisect is therefore moot; Electron 34 additionally cannot boot the current
  codebase (`BrowserWindow before ready` — the codebase evolved on 42).

## Hard evidence (instrumented sessions, 2026-12-23)

All measured in Polaris (`polaris/components/com-ring.js` WakeWordWatch
traces; pybridge `[WakeWordProbe]` server-side RMS + 60s rolling dumps to
`/tmp/ww_dump_*.wav`):

- Healthy speech at the ScriptProcessor input: ~870–2456 RMS. Ducked attempts:
  105–330 RMS (the same physical effort). Ambient floor ~110.
- Attenuation is **uniform** (peaks scale with RMS) with **zero dropouts**
  (`z% = 0.0` in every window). Not starvation, not a gate that zeroes samples.
- **Independent second tap** (analyser `getFloatTimeDomainData`) is identical
  to the ScriptProcessor input (`anRMS ≈ inputRMS` in every window) — the duck
  is upstream of the WebAudio node graph: the renderer receives attenuated
  samples from the audio service itself.
- **No renegotiation events**: `track.onconfigurationchange` never fired,
  `getSettings()` never changed (logged only on change), no track
  ENDED/MUTED/unmuted, no `devicechange`.
- **OS level is healthy throughout**: simultaneous `arecord` (16k mono) and
  `pw-record` (48k stereo, Chromium-like) on the same source deliver healthy
  audio while Polaris's stream is ducked. Source-output volume 100%, not
  corked, same source node as the healthy captures.
- Mics are in-phase (L/R corr +0.82; downmix harmless). Card 0 `Master`
  volume has no effect on the mic (speech peaks identical at 0% / 100%).
- Dump timeline: boot detection at 873–1340 received (score 0.879); minutes
  later, attempts at 105–330 fail; a 4032-RMS burst during the ducked zone
  ALSO failed to trigger; a 2251 shout scored 0.574 (marginal pass). The
  score-vs-level mapping degrades beyond mere attenuation — model input
  quality degrades in the ducked state.
- Healthy-during-recording correlation exists (recording windows 868–1372)
  but is NOT causal: a persistent keep-alive MediaRecorder held open across
  conversations did NOT prevent the collapse.

## Exonerated mechanisms (standalone harness, same electron binary)

Harness preserved at `scripts/debug/ww_minimal_repro/` (run:
`ELECTRON_ENABLE_LOGGING=1 node_modules/electron/dist/electron
scripts/debug/ww_minimal_repro`). None of these reproduced the duck:

1. Plain `<audio>` element playback (file://)
2. TTS replica: `new Audio()` → `createMediaElementSource` on a fresh
   AudioContext + analyser → `close()` on ended (file://)
3. Same TTS replica over **HTTP** source (last test — no duck)
4. MediaRecorder start/stop cycle on the same stream
5. Feedback-beep replica (880→1760 Hz oscillator, gain ramp) on the capture
   AudioContext
6. Window hide/show (visibilitychange) — speech stays healthy while hidden
7. 10 s oscillator playback on the capture context
8. `amixer set Master 0%/100%` (card 0, what `loudness` npm touches — also
   found `stt.lowerVolume` sets system volume 0 on ptt-start; output-side
   only, mic unaffected)
9. Device format sensitivity: 16k/mono vs 48k/stereo both healthy at OS level
10. DMIC phase/downmix cancellation (mics in-phase)

## Conclusion

The attenuation happens inside Chromium's capture pipeline for Polaris's
stream only, statefully (session-scoped, first-utterance-healthy), with no
observable renegotiation, independent of all APM constraints, and not
reproducible outside the full app. Remaining unexplored differences:
multiple renderer windows sharing the audio service, the main process, the
profile state, and coexistence with the pybridge/orakle/bureau service
processes.

## Next steps (next session)

1. **Chromium audio-service logging** on Polaris: run with
   `--enable-logging --vmodule=audio_service_impl=2,audio_manager=2` (or
   similar) and diff APM/echo-reference state around the duck onset.
2. **Multi-window repro**: extend the harness to two windows (capture in one,
   TTS playback in the other) plus profile sharing — the last structural
   difference from Polaris.
3. **Upstream report** (issues.chromium.org, `Blink>WebRTC` /
   `Internals>Media>Audio`): file once (1)/(2) yields a standalone repro. The
   characterization above is the report body; include one ducked dump.
4. **Machine-local check**: correlate the bug's first appearance with
   PipeWire/wireplumber/firmware updates in the system journal.
5. **Optional mitigations if upstream stalls**: wake-model threshold lowering
   (backend `ainara.yaml` `wakeword.threshold`, currently 0.5), or
   per-utterance gain normalization in the OWW path (framework-level, not
   skill-level).

## Code state (uncommitted at pause)

- `polaris/components/com-ring.js`: WakeWordWatch instrumentation (layer
  discriminators + event markers), config-driven DSP flags with `{exact}`
  semantics and fallback retry. The periodic 10s sampler line is gated
  behind `wakeword.debugWatch` (default off); the low-frequency event
  markers (`rec-start`, `tts-start`, …) always log. The keep-alive recorder
  was removed (diagnostic only; refuted as a fix).
- `ainara/framework/pybridge.py`: `[WakeWordProbe]` RMS logging + rolling
  dumps, now **opt-in** via `AINARA_WW_PROBE=1` (it buffers raw user voice
  and writes `/tmp/ww_dump_*.wav` — never on by default), and
  `model.reset()` after firing (Phase D item 4 — keep this one).
- `resources/config.schema.json`: `wakeword.echoCancellation/
  noiseSuppression/autoGainControl/debugWatch` keys.
- `polaris.json` (user, untracked): DSP flags now config-driven; current
  effective state = full APM on (EC/NS/AGC). The `wakeword.threshold` key
  there is dead config (only the backend `ainara.yaml` threshold is read).
- Diagnostic artifacts: `/tmp/electron.log`, `~/.local/share/ainara/logs/
  pybridge.log` (`WakeWordProbe`, `Wake word detected`), `/tmp/ww_dump_*.wav`
  (wiped on reboot — regenerate via the probe).
