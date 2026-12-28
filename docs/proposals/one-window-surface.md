# Proposal: One window — merge the float into the com-ring surface

**Status:** draft (2026-12-28). Natural successor to the composer
unification (one input control — implemented, documented in
`docs/architecture/polaris-windowing-model.md`): that unified the
*control*; this proposes unifying the *window* that hosts it.
Supersedes nothing else.

## Motivation

The last stretch of view-switch work surfaced a recurring pattern:
every hard bug of the session was a **two-window artifact**.

- The bounce (a queued second choreography re-entering document view)
- The triple-fire (concurrent `enterTypingMode` entries stacking
  keydown listeners, one Tab pressed firing N switches)
- The keyboard-dead bar (focusability restored on the async `'show'`
  event, after the choreography's `focus()` had already no-oped)
- The focus steal (`setAlwaysOnTop` re-map raising the ring after the
  float took focus)
- The geometry races (animating the float while the ring's `fixMouse`
  hide/show interleaved — the original "won't come back to the
  expected location" report)
- Bar blocked / typing status not carried after a ring→document
  switch while composing — the last straw: Tab-while-typing is now
  DISABLED at the trigger (chat-display composer branch) until this
  merge lands
- The choreography itself (fade → hide → morph → move-while-hidden →
  fade-in) — an entire dance that exists ONLY because the input
  control and the surface are separate OS windows that must be moved
  without racing each other

Plus standing structural costs:

- **State mirrors**: `isTypingMode` lives in three places (chat-display
  renderer, com-ring renderer, ComRingWindow main) and diverges; the
  established rule "keydownHandler is the truth, mirrors are not
  trusted" is a symptom.
- **IPC relays**: `stt-phrase`, `composer-tab-switch`,
  `focus-float-input`, `float-geometry:set`, `view-context`,
  `draft-stashed`, typing-mode state broadcasts, `get-draft-occupied`,
  `focus-chat-display`, `exit-typing-mode` (both directions),
  `ptt-start` — nearly all exist only to cross the window boundary.
- **Blur/focusability bookkeeping**: float auto-hide on blur, ring
  yield-on-blur, unpinned-document-hide-on-blur, `setFocusable`
  toggling in three handlers, cross-window guards in each.

## History: why the split exists

Both windows were created in the same commit (`56ea47fc`, the first
Polaris prototype). There was never a decision to split them against
the current requirements — the prototype launched with a standalone
conversation panel ("ChatDisplay") and an ambient ring overlay
("ComRing"), and every later feature was added around that shape.
The composer unification made the float the only input control; this
proposal finishes the arc.

## Design sketch

One BrowserWindow, one renderer page. The com-ring page hosts
`<chat-display>` as a mounted custom element (the component
architecture already supports windowless usage — custom elements are
portable across pages).

- **View switching** keeps `animateBounds` (window bounds ring ↔
  document) but loses every float phase: no fade/hide/move/fade-in of
  a second window — the bar is DOM state inside the same page. Tab
  becomes an element transition.
- **Bar geometry in document view** becomes pure CSS (the
  `.composer-anchor` layout, already spec'd) — the `float-geometry:set`
  measurement round trip dies.
- **Typing mode** is one renderer state; focus is `element.focus()`.
  The whole window-focus choreography (focusability toggles,
  focus-float-input, com-ring-focus, focus-chat-display) dies.
- **Click-through semantics** preserved by growing bounds instead of
  hit-testing: in ring mode the window bounds = ring area (captures,
  as today); when typing, bounds grow to include the bar strip (the
  union the float window already occupies today); document mode = the
  document bounds. `setIgnoreMouseEvents` keeps its existing
  typing-mode gate. Transparent-pixel clicks inside the bounds behave
  no worse than today (the ring already captures its full rect).
- **Blur policy** collapses to one: typing → keep; document && pinned
  → keep; else hide. The cross-window guards disappear.
- **AlwaysOnTop** toggling per view already exists (ComRingWindow does
  it today) and carries over unchanged.

### What does NOT change

- PyBridge/Orakle/Bureau, voice services (VoiceSession,
  pcm-capture-processor — they attach to whatever page hosts them),
  wakeword/PTT routing in main, the FSM, dictation-join, EscGuard
  (it just stops being the only guard in a cross-window world).
- The WindowManager general contract (other windows remain).

## Migration stages (each shippable)

1. **Stage 1 — mount**: com-ring's page mounts `<chat-display>` as the
   bar element; IPC between the two renderers becomes direct method
   calls/events. Both windows still exist; ChatDisplayWindow keeps
   only its legacy role (messages view) until stage 2.
2. **Stage 2 — retarget**: main retargets typing keys, `stt-phrase`,
   focus and stream routing to the merged renderer;
   ChatDisplayWindow is deleted; visibility/tray/blur logic unified.
3. **Stage 3 — cleanup**: mirrors removed (single source of truth),
   relay channels deleted, `docs/architecture/polaris-windowing-model.md`
   updated.

Regression baseline: the full manual script from the composer
unification (append-after-Esc, dictate-into-typed-text, ✕/Esc/Enter/Tab,
ring⇄document round trips, blur/pin, volume ducking, F1 hold-to-talk)
plus the view-switch choreography traces in `/tmp/electron.log`.

## Open questions

- Messages-view placement in ring mode (the float currently doubles as
  the conversation surface when not typing) — same element, needs a
  layout home in the merged page.
- `hide-window-all` and summon paths touch both windows today; the
  merge shrinks them but touches tray/visibility manager code.
- Timing: land AFTER the current dev branch settles; before Phase B/C
  (both pump text into the draft and benefit from one authority).
