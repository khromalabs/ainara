# Proposal: Ring-press pointer grammar — pointer parity for the lifecycle contract

**Status:** draft (2026-12-29).
**Owner:** Rubén + agent
**Related:** the normative principle is "Every medium reaches every action"
in [../guidelines/ui-philosophy.md](../guidelines/ui-philosophy.md); windowing
mechanics in [../architecture/polaris-windowing-model.md](../architecture/polaris-windowing-model.md);
voice capture in [../architecture/voice-pipeline.md](../architecture/voice-pipeline.md);
issues #19 (lifecycle/PTT), #20 (STT rework — wake word shipped), #21 (stray clicks).

## Motivation

"Every medium reaches every action" was added to the UI philosophy
(2026-12-29). Auditing the current lifecycle contract against it exposes
real pointer gaps — actions reachable by keyboard only:

| Action | Keyboard | Pointer today |
| --- | --- | --- |
| Summon / toggle visibility | F1 | ✅ tray click, body-click |
| Leave / hide | Escape | ✅ body-click, tray menu |
| Hold-to-talk (PTT) | F1 hold | ❌ **no path** |
| Summon typing input | any letter | ⚠️ only via paste-into-ring |
| Ring → history (Tab) | Tab | ❌ no path from the ring |
| Mute / stop reproduction | Escape press/hold | ❌ pointer-only |

The design below closes every gap with one unifying idea: **the ring is a
physical object — pressing it makes Ainara listen.** The verb is the same
everywhere a ring-shaped presence appears (ComRing, tray icon): *press to
talk*, with summoning inherent in listening (a conversation started while
hidden brings the UI up — the pointer twin of F1's dual-role).

Two rejected alternatives are recorded at the end (global mouse chords;
corner-pull) so the reasoning survives.

## Design

### 1. The ring grammar (in-surface, DOM-level, all platforms)

Gestures live on the ComRing graphic itself — not on `document.body`,
whose click already means *hide* (`com-ring.js` body-click handler checks
`event.target === document.body`, so the zones are already separate):

| Ring gesture | Meaning | Discoverability |
| --- | --- | --- |
| **Hold** | PTT — capture starts on `mousedown` | guessable (press the object) |
| **Click** (release < ~150 ms) | summon typing input (floating bar) | guessable |
| **Corner bracket** | toggle history — the Tab twin | hover-invited |
| **Right-click** | the Escape twin: leave; press/hold carries Escape's full temporal semantics (press = mute, hold = stop reproduction) when a response is in flight | semi-learned; tray menu documents it |

- **Latency**: no summon has to happen first and no click-toggling
  conflict forces a long threshold on the ring — capture starts
  immediately on `mousedown`. The instant visual wake *is* the feedback,
  which retires the accidental-recording trust cost: a misfire is
  self-evident and a fast release discards silently.
- **Release edge**: `setPointerCapture` on `mousedown` so dragging off the
  ring cannot lose the `mouseup`; `key-state.js` mouse-button polling as
  backstop (same arming pattern as the PTT key watch, one more consumer of
  existing machinery).
- **The set-state-before-await gotcha applies verbatim**: `mousedown`
  flips the recording state synchronously before any `await`, or a fast
  release lands in the gap (documented failure class, AGENTS.md).
- **Corner bracket affordance**: an inverted-L arrowhead in the top-right
  corner of the ring window, pointing toward the corner. Rest state
  ~10–15% opacity (perceivable-but-quiet — an invisible affordance cannot
  invite the first hover); brightens on hover (common button practice).
  Invisible hit zone larger than the drawn mark (the ring's corner is not
  a screen-edge target; Fitts does not apply). Ring/history modes only —
  in document view the corner must never intercept (wheel and clicks
  belong to reading). Symmetric: in history mode the same target returns
  to the ring, so the pointer verb stays "the corner toggles surfaces",
  exactly as Tab does. The history prev/next buttons remain the
  within-history navigation.
- **Context menu**: the component must suppress the default `contextmenu`
  for right-click to be usable as a verb (check existing suppression).

### 2. Tray hold (summon + talk, atomically)

Long-press on the tray icon is the pointer twin of F1's dual-role:

- **Click** = toggle visibility (unchanged, existing `tray.on('click')`).
- **Hold** (≥ ~250–300 ms) = **show the UI and start capture in the same
  beat** — one gesture does both, no sequencing. Visible + hold = just
  talk. **Release** = stop capture, UI stays (you were summoned into a
  conversation, not into a button-press).
- The threshold exists only to separate hold from the existing click
  toggle; a recognized hold must swallow the click event the shell
  delivers on release (armed flag).
- **Audio accumulator is core, not an optimization**: capture buffers from
  the instant the hold is recognized while the ring is still animating in;
  buffered audio is prepended to the utterance — zero clipped first words
  regardless of animation timing. Precedent: the dictate-into-draft
  accumulator.
- **Release edge**: dragging off the tray may never deliver `mouseup` to
  the icon — same disease as the Space PTT drop; same cure. Extend
  `key-state.js` with mouse VKs (`VK_LBUTTON = 0x01`, `VK_RBUTTON = 0x02`)
  and poll while armed (X11: button mask from `XQueryPointer`; macOS:
  `CGEventSourceButtonState`).
- **Tray icon needs no new state.** The icon's two axes (hue = mode:
  grey/white mechanical vs green wake word; brightness = UI visibility)
  already tell the truth: the hold summons the UI, so the brightness
  transitions anyway, and the capture feedback is the ring waking. Green
  keeps meaning *wake word listening*; hold-to-talk is user-initiated
  capture and never touches the hue axis.
- **Platform matrix**: Windows ✅ and macOS ✅ (`mouse-down`/`mouse-up`
  events). **Linux depends on tray protocol**: libappindicator /
  StatusNotifierItem exposes only activate + menus — no press/release
  events (XEmbed fallback may deliver them). Empirical test on the
  dev DE required; where events are unavailable the gesture degrades to
  click-only and the ring grammar carries pointer PTT (it always does).

### 3. Implementation order

1. **Ring grammar first** — universal (DOM-level), zero platform
   dependencies, closes PTT/input/history/mute-stop on every platform.
2. **`key-state.js` mouse extension** — prerequisite for both pieces.
3. **Tray hold second** — Windows/macOS + empirical Linux `mouseup`
   delivery test; graceful degrade where unavailable.

## Non-goals & parked alternatives

- **Global mouse chords (LMB+RMB)** — rejected. No sanctioned registration
  path (unlike `RegisterHotKey` for F1): detection requires a *suppressing*
  global hook, handing Polaris authority over every mouse event system-wide;
  collides with deliberate chording in games and X11 `Emulate3Buttons`;
  mechanically fatiguing (the sync problem). Not pursued.
- **Corner-pull gesture** — parked, opt-in if ever wanted. Detectable with
  *passive read-only polling* (`GetCursorPos`/`XQueryPointer` + button
  state — the same games-approach rail as `key-state.js`, no hooks, no
  suppression), so it is far less invasive than a chord, and it would fill
  the hidden-state pointer gap on Linux-X11 where tray press events are
  unavailable. Costs: the initial press cannot be intercepted (collateral
  click on whatever occupies the corner), Windows colonizes corners
  (tray/Start/close buttons), Wayland makes global cursor reading
  impossible, and hover-style hot corners have a notorious accidental-trigger
  history (press+drag with a travel threshold is the deliberate variant).
  Not needed while the tray click already covers pointer summon.
- **Wake word** — not part of this proposal: shipped, opt-in, disabled by
  default (see [wakeword-reliability.md](wakeword-reliability.md)). It is
  the voice medium's summon; press-to-talk here is *user-initiated capture
  by definition* and needs no privacy gate — the complementarity is clean.

## Config

- Tray-hold and ring gestures: **default on**, no gate — they are
  user-initiated capture paths, no more intrusive than F1.
- Corner-pull (if ever revived): opt-in flag, described honestly as
  cursor-position polling while hidden.

## Open questions

1. Does the dev DE's tray deliver `mouseup` after a hold (Linux
   AppIndicator vs XEmbed)? Empirical test before implementing tray-hold.
2. Right-click temporal disambiguation: one verb (press = mute, hold =
   stop, idle = leave) mirrors Escape exactly — confirm it does not
   conflict with any planned context-menu use of right-click.
3. Threshold values (click/hold boundary on ring ~150 ms, tray ~250–300 ms)
   — tune by feel during implementation.
