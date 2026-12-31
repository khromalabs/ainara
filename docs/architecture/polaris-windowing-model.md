# Polaris Windowing & Input Model — Technical Reference

Companion to [ui-philosophy.md](../guidelines/ui-philosophy.md), which describes the design
*intent*. This document describes the *mechanics*: how the two-window system,
focus, typing mode, mouse events, input history, and the push-to-talk release
defense actually work, and the non-obvious traps found while debugging them
(#19, #21). Read this before touching `polaris/windows/*` or the
`polaris/components/*` renderers.

## The windows

| Window | Role | Notes |
| --- | --- | --- |
| `ComRingWindow` | Ambient presence, PTT, keyboard router, document surface host | Owns the global keydown handling when focused; routes text/keys per view mode (floating bar in ring, embedded composer in document view). Hosts the `<document-view>` element |
| `ChatDisplayWindow` | Ring-mode conversation float + review input bar | Transparent, always-on-top, click-through except while typing mode is active. **Ring-mode-only**: hidden whenever the ComRing is in document view |
| `SentinelWindow`, `SplashWindow`, ... | Auxiliary | Standard lifecycle |

All application windows plug into `WindowManager` (`showAll`/`hideAll`,
`visibility-changed`) and declare their per-window hooks in a static
`getHandlers()` (`beforeShow`, `onShow`, `onBlur`, `beforeHide`, ...). Do not
manage window visibility from components; do not add parallel show/hide
paths.

## Mouse events across the two windows

Mouse delivery is gated at two levels, and both must agree:

1. **Window level** — `BrowserWindow.setIgnoreMouseEvents(ignore)`:
   - `ChatDisplayWindow` captures mouse only while typing mode is active
     (`setIgnoreMouseEvents(!isTyping)` in its `set-typing-mode-state`
     handler). Outside typing mode it is click-through so the user's real
     desktop stays reachable.
   - `BaseWindow`'s generic `show`/`hide` handlers also toggle this flag
     (enable on show, disable on hide). Be aware this can override the
     typing gate depending on event ordering — keep the gate the single
     source of truth when refactoring.
2. **DOM level** — CSS `pointer-events` inside the component (`:host` is
   `pointer-events: none`; the interactive containers opt back in). This
   only matters while the window captures mouse; it does **not** make an
   Electron window click-through by itself.

On Linux/X11, fully transparent pixels of a transparent window pass clicks
through to windows below (input shape), so clicks "appear" in unexpected
places — this is why stray-click recovery (#21) exists. Do not rely on
transparency acting as a click barrier.

### Shadow-DOM event retargeting (trap)

All component UI lives inside a shadow root (`BaseComponent` attaches it in
`base.js`). Events observed from a **document-level** listener arrive
*retargeted*: `e.target` is the custom element host, never an inner element.
Consequences:

- A guard like `if (e.target !== this.textInput) e.preventDefault()` on
  `document` is **always true** and kills default behavior (caret placement,
  selection) for every click inside the component. This silently disabled
  mouse editing in ChatDisplay for a long time (#19).
- `e.target.closest('.message')` never matches from a document listener.

Rules:

- Listeners that need real inner targets must be attached to
  `this.shadowRoot`, or must resolve the real target via
  `e.composedPath()[0]`.
- `keydown`/`keyup` compose across the boundary, but the same retargeting
  applies to their `e.target`.

## Typing mode

Typing mode = an input surface is the active editing surface (STT review,
typed input). Which surface depends on the view mode: the floating bar
(`ChatDisplayWindow`) in ring mode, the composer embedded at the bottom of
the document surface (`<document-view>`) in document view. Both drive the
SAME main-side state (`set-typing-mode-state`), so the main-process focus
logic (`chatDisplay.isTypingMode`) works unchanged across views. Known state
of the world (evidence for the #20 Phase 3 FSM refactor — do not build on
these quirks):

- There are **two sources of truth**: main-side `ChatDisplayWindow.isTypingMode`
  and the renderers' own state. They can (and do) diverge.
- The renderer component never assigns its own `isTypingMode` flag; it is
  always `undefined`, so `typing-key-pressed` always takes the
  "enter typing mode" branch (`enterTypingMode` is idempotent, which masks
  it).
- `ChatDisplayWindow.onBlur` sends a `set-typing-mode-state` *event* that no
  renderer listens for (dead code from an earlier design). Because of this,
  main-side typing mode **survives window hide/show cycles**.
- `exit-typing-mode` has multiple handlers across windows with unclear
  ownership.

## Input history (the composer float)

The composer float (the only input control — see "One input control"
below) behaves like a shell, with identical semantics (`messageHistory`
/ `historyIndex`):

- **The in-progress draft is an implicit slot at the end of the history.**
  `ArrowUp` leaving the draft position stashes the edited text
  (`stashedDraft`); `ArrowDown` returning to the end restores it (and can
  bring it back if the box was emptied). The stash is never overwritten by a
  value restored from it.
- The stash is discarded only by the explicit terminal actions: **Enter**
  (send — draft becomes a history entry), **Escape** (discard, no history
  push), and **window hide** (draft saved into history, box cleared, index
  re-anchored).
- The hide-push is deduplicated: an unmodified recalled entry or a value
  identical to the last pushed one is not pushed again. This prevents
  phantom duplicate slots after hide/show cycles.
- When text is *injected* (transcription or first keystroke via
  `typing-key-pressed`), the index re-anchors to the end (a fresh draft).
  It must **not** re-anchor for simulated arrow keys — the first `ArrowUp`
  after F1 arrives through the ring as a simulated keydown, and re-anchoring
  after navigation made the last entry appear twice.
- Blur does not lose the draft: hide pushes it to history, and the ring
  flashes the transient `↑ recover previous text` hint (gated by
  `ui.educationalHints`).

## One input control (composer unification, 2026-12-27)

The application has exactly ONE input control: the floating composer
bar (`chat-display.js`, its own always-on-top window). The embedded
document composer was deleted (−455 lines) together with the ~10
ad-hoc IPC channels that synchronized the two surfaces — every bug in
the layered-Esc / view-switch family traced back to that seam.

- **The draft never moves.** There is no migration: the float lives
  across views, so whatever you typed stays put through a ring⇄document
  switch. The old "state migrates across view switches" machinery is
  gone.
- **The document view keeps an invisible `.composer-anchor`** marking
  the exact spot the old embedded bar occupied (just below the frame,
  column width − 30px). On a switch into document view, main re-wraps
  the float window around that strip (`setFloatDocumentGeometry`,
  measured via `request-float-geometry` → `float-geometry:set`);
  switching back re-wraps it to the ring spot.
- Dictation integrates with the float directly — per-turn accumulator,
  Esc hold-to-discard contract and the correction swap are documented in
  [voice-pipeline.md](voice-pipeline.md).
- Tab-while-typing view switch is DISABLED until the one-window merge
  (see `docs/proposals/one-window-surface.md` — merge the two windows
  into one; the relay/listener plumbing is kept for it).

## Document view: a self-contained surface

**One view mode = one window.** The floating two-window model is designed
for ring mode and stays there; document view is a peer, app-like surface
(blur-surviving, not always-on-top), and a second always-on-top float
hovering over it — or over the app the user deliberately switched to — is
architecturally incoherent. Consequences, all inside the ComRing renderer
(`com-ring.js` hosts the `<document-view>` element; stream events already
terminate there, so no new windows and no new IPC paths exist):

- **The composer is embedded** at the bottom of the document surface — soft,
  translucent, constrained-width bar aligned with the document column
  ("everything is soft" wins over a full-width bar). `ChatDisplayWindow`
  hides on entering document view (`ComRingWindow.applyViewMode`) and its
  stage-1-era defensive gates are gone: every stream/typing sender is
  view-gated in the com-ring renderer.
- **The karaoke stream renders in-window** (`.stream-overlay` ephemeral
  layer in `document-view.js`): same reveal semantics and speed derivation
  (`flags.duration`, reading-rate fallback) as the float, lines dissolving
  as spoken — the record-vs-speech philosophy is unchanged, only the
  hosting. Streaming inline into the chat-history log was rejected: the log
  is a record, not a parallel chat surface.
- **Routing is per-view, in `com-ring.js`**: the normal TTS-sequenced path
  resolves the same animation promise from the in-surface reveal (no
  cross-window round trip); the muted fast-karaoke queue
  (`streamChunkFast`) uses the reveal promise itself as backpressure.
  Ring mode keeps the float.
- **Typing relays reroute per view** (`openComposerWithText`): the
  any-letter summons, paste summons, transcription review and staged file
  references all feed the embedded composer in document view, and the float
  relay (`typing-key-pressed` + `focus-chat-display`) in ring mode. The
  "type anywhere" magic stays an ambient ring behavior: in document view
  the surface must be focused to capture typing — it is a peer window the
  user summons with F1.
- **Escape in document view** resolves by context, in order: exchange in
  flight → the mute gesture; pending consent card → dismissal; composer
  open → close the composer (the view switch waits); browser filters with
  text → clear them; otherwise → back to the ring.
- **Background completion** never grabs focus: streamed text lands in the
  possibly-unfocused document surface with no summons (the float's
  focus-grab paths are ring-mode only); the `pendingRestore` deferral stays
  only for the whole-app-hidden case.

## Push-to-talk release defense (#19 item 5)

Electron can silently drop the Space `keyup` (focus changes, compositor
hiccups), leaving PTT recording stuck. Three defenses, in order:

1. **Renderer state ordering**: `startRecording()` sets
   `state.isRecording = true` and sends `ptt-start` **synchronously, before
   any `await`**. A keyup landing during async audio initialization
   (`getUserMedia` can take hundreds of ms) must never be dropped by the
   `isRecording` check; `startRecording` aborts cleanly if a stop already
   happened during init.
2. **OS key-state watch** (`polaris/framework/key-state.js` via koffi;
   `GetAsyncKeyState` / `XQueryKeymap` / `CGEventSourceKeyState`): armed by
   an *immediate first poll* at `ptt-start` (the key is down by
   construction), polls every 250 ms, and force-stops the recording when the
   OS reports the key up.
3. **Session-level trust**: once the backend has ever reported the trigger
   key down, an "up" report is trusted even if a later recording never
   showed a down (fast tap / delayed start). Only a backend that has never
   seen the key down (e.g. XWayland with native Wayland clients) degrades to
   event-only behavior — arm-then-trust must not conflate "backend can't see
   keys" with "key released before the first poll".

## Debugging Polaris UI issues

- Run with `AINARA_LOG_ELECTRON=1`: every `Logger` line and every **renderer
  `console.log`** (captured via the `console-message` hook in `BaseWindow`,
  with `file:line` attribution) is appended to `/tmp/electron.log`.
- Run with `AINARA_DEVTOOLS=1` to open detached DevTools on every window
  load (must never be enabled unconditionally: the ComRing overlay is
  transparent and always-on-top, and an undocked attach would be
  swallowed).
- Technique that cracked #19: add temporary `[Tag]`-prefixed logs at every
  state transition of the suspect flow (e.g. `[ChatHist]`), reproduce the
  sequence, then read the trace in order. Remove the instrumentation before
  committing.
- Renderer and main-process event webs are hard to reason about statically;
  prefer a traced reproduction over more code reading once a behavior is
  reproducible.

## The file browser surface

A native document-view format (`filebrowser`) rendered by the framework —
the consent-card pattern applied to browsing: the payload is composed
by the framework browse composer (`framework/filebrowse.py`) and
consumed two ways — conversationally, via the `SystemFilescanner`
'browse' action (which wraps the composer; its reserved `_surface`
field makes the middleware emit the listing signal during the turn),
and mechanically via the static pybridge `/framework/browse`
passthrough, which calls the composer directly. That static
dependency is deliberate: skills are the user-configurable routing
tier, so framework surfaces never depend on them — a wizard-disabled
filescanner only degrades the conversational route, never the UI.
The renderer never computes or acts.

Browsing is a **UI activity, not a conversation activity**: clicks and
keyboard never send messages, never synthesize speech, never write
history. Navigation runs out-of-band; the current directory is staged
in a chip below the filter (click, or Shift+Enter) and file rows are
the terminal actions that write a plain-path reference into the
composer draft (one replaceable span — re-picking supersedes it, the
user's own text is never touched) and summon typing mode with focus.
Since the composer is embedded in the document surface, a terminal
pick keeps the view up — the browser dissolves by the user's hand
(its own × or Escape), not by the pick. **Esc =
cancel**: surface-wide, while either filter holds text the first Esc
clears them (the × equivalence) and only a second Esc closes the view.
Two tier-owned filters: directories on top (fuzzy over the current
listing plus a capped deep index with branch deduplication), files
bottom-right (collapses the listing to matching files). Accelerators:
Ctrl+D / Ctrl+F focus each filter; the composer-facing summons
exempts in-surface editables and never steals arrows or characters
from the surface.

The deep index walk is defended in depth, because filesystem reality
is hostile: remote mounts (sshfs/nfs/cifs/…) are excluded by fstype
via `/proc/mounts` prefix checks (zero stats on them — a dead share
would otherwise stall or hang the walk), symlinks are never followed
(cycles, duplicate subtrees, mount backdoors), slow-enumerating
directories are indexed but not descended into, and wall-clock (2s),
node (12k) and depth (7) budgets backstop everything.

Pending items (possible future work):

- Generic-surface promotion: any skill whose structured result carries
  the listing shape gets the surface without shipping UI (today the
  payload shape is filescanner-specific).
- Dynamic deep-row rendering: deep-match rows are pre-created per
  listing; trees near the 12k budget would want score-then-render
  (top-8 only) to keep per-keystroke filtering and DOM size bounded.
- Debug traces (`[FBAccel]`, `[FilterTrace]`, `[SummonsTrace]`) to
  trim behind a debug flag at polish time.

## Related

- Design intent: [ui-philosophy.md](../guidelines/ui-philosophy.md)
- Chat liveness timeouts and the Ctrl+C/Esc exchange grammar:
  [chat-liveness-and-cancel.md](chat-liveness-and-cancel.md)
- STT/review future (per-turn accumulator, FSM): tracked in
  [issue #20](https://github.com/khromalabs/ainara/issues/20)
- GitHub issues: #19 (lifecycle/PTT), #20 (STT rework), #21 (stray clicks)
