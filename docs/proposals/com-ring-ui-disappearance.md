# Polaris com-ring mode: random UI disappearance (windows render nothing, state desync)

**Status:** Draft — instrumentation landed, awaiting reproduction
**Related:** `docs/architecture/polaris-windowing-model.md`, issues #19
(lifecycle/PTT), #21 (stray clicks). Debug traces added 2026-01:
`[F1Trace]`, `[MinimizeTrace]`, `[ChildProcGone]`, `render-process-gone`
in `polaris/main.js` / `polaris/windows/BaseWindow.js`.

## Symptom

In com-ring mode (not document view), the UI randomly disappears while
typing in the ChatDisplay float or while just listening to a streamed
answer. Either window can be the one that vanishes. The com-ring
taskbar entry (the window is created with `skipTaskbar: false`) stays
visible. F1 alone does not restore the UI; the only recovery ritual is
switching to another application (which fully hides the UI, taskbar
entry included) and then pressing F1.

## Analysis (2026-01 session)

The recovery ritual pinpoints the bug class: at incident time Electron
considers the window(s) **visible** while they paint nothing — F1 then
takes the `comRing.window.show()` no-op branch, and because an
already-visible window does not re-emit `show`, the renderer never
receives `window-show` and never re-syncs. Switching apps triggers the
WindowManager blur handler → `hideAll(true)` → consistent hidden state;
the next F1 → `showAll(true)` → clean re-show → renderer re-sync. UI
restored. Every observed detail matches this model.

Note on "no traces in the logs": `framework/logger.js` only writes to
`/tmp/electron.log` with `AINARA_LOG_ELECTRON=1`; tray-launched runs
discard stdout, so the (already extensive) hide-path instrumentation
had simply never been captured. Any future repro must run with the
flag set.

### Candidate triggers, ranked

1. **Transient focus steal → blur auto-hide.** While typing, the
   ChatDisplay captures the mouse over its whole 70%×600px window;
   clicks through transparent pixels (X11 input shape, the #21 class)
   or any focus-stealing popup blur both windows → WindowManager hides
   everything after 300ms. Log signature:
   `Focus lost to external window - hiding all windows`.
2. **Renderer / GPU-process death.** A crashed renderer on a
   transparent window = mapped-but-invisible; taskbar entry stays.
   Signature: `Renderer process gone: {...}` / `[ChildProcGone]`.
3. **WM/compositor-initiated minimize.** Had no listener anywhere while
   `isVisible()` stays true for minimized windows (now traced via
   `[MinimizeTrace]`). Signature: `[MinimizeTrace] comRingWindow
   minimized` then `[F1Trace] ring=visible+minimized`.
4. **Renderer-alive DOM desync.** Nothing in the log but `ring=visible
   float=visible` on the next F1 press — a renderer-side event path
   emptied the UI while the window stayed up.

## Note (2026-12-29, DevTools-freeze work): the blur layering is
## duplicated, one half dead

While adding a DevTools freeze (suspend yield-on-blur while a
window's own DevTools are open, pairs with `AINARA_DEVTOOLS=1`), the
layering turned out to be:

- **Alive**: the WindowManager global blur sweep — every window's
  `blur` schedules a 300ms check; no Polaris window focused →
  `hideAll(true)`. ALL blur policy lives here (typing-mode and pin
  branches are implemented *in the sweep*, not delegated).
- **Dead**: the per-window `onBlur` handlers (`ComRingWindow`
et al) — the delegation call in the sweep is commented out
  (`WindowManager.js`). They still read as load-bearing (the pin
  logic exists in both copies) but nothing invokes them. A first
  freeze patch landed there and did nothing — the failure class of
  duplicated stale logic that looks authoritative (the AGENTS.md
  warning, instance found in the wild).

Consolidation is pending decision: either delete the dead handlers
(the sweep is the single authority) or restore delegation (the sweep
keeps only the global focus check). Either way, ONE copy.

Relevance to THIS proposal: candidate trigger #1 above IS the sweep —
its blanket "any external focus loss ⇒ hide everything" is exactly
the behavior a transient focus steal trips, and any root-cause work
here should fold the consolidation in: the sweep is also where a
more forgiving policy would live (e.g. distinguish focus lost to the
devtools/IME/our own notification popups from focus lost to another
application), and where the F1 self-repair hooks (planned work
below) would make the sweep recoverable instead of merely blunt.

## Planned work (after reproduction)

- **Root cause** from the captured `/tmp/electron.log` trace
  (`grep -E "F1Trace|HideTrace|MinimizeTrace|ChildProcGone|..."`).
- **F1 self-repair (needed regardless of trigger):** the summon's
  "ring visible" branch should perform the full repair —
  `showAll(true)` (idempotent for visible windows, re-emits `show` →
  renderer re-sync) plus `restore()` for any minimized window — so F1
  alone always heals the UI instead of only working after the blur
  cycle. Consider the same for the `visibility-changed: 'active'`
  path, and a `minimize` listener that reconciles tray state.
- **Possibly:** single-window repair paths in `WindowManager` (a
  vanished float is currently only resurrected by a full hide/show
  cycle).
