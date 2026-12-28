# Proposal: One input control — drop the embedded document composer

**Status:** IMPLEMENTED (2026-12-27). The float is the only input
control in every view; the embedded composer is deleted. The document
surface keeps an invisible `.composer-anchor` marking the bar strip so
the float window re-wraps to the exact spot the old bar occupied.
Follow-on: `one-window-surface.md` proposes the next stage (one WINDOW
instead of two).
**Owner:** Rubén + agent
**Trigger:** Rubén's insight — the document composer was built to solve
ONE problem (document view blocking the float); it spawned the entire
two-surface seam machinery. Making the float always-on-top across views
solves the original problem and deletes the machinery.

## Motivation

The application has two composer surfaces implementing the same logical
draft — floating bar (`chat-display.js`, own BrowserWindow) and embedded
document composer (`document-view.js`, inside the com-ring window) —
synchronized by ~10 ad-hoc IPC channels. Every bug in the layered-Esc /
accumulator wave was a symptom of this split: missing relays, stale
typing-mode mirrors, migration ordering races, gate deferrals, focus
theft, text varying between controls on migration.

The v1 proposals (shared ComposerModel / main-process DraftStore) kept
both surfaces and only unified the state. Rubén asked the better
question: **why is there a second surface at all?** The document
composer exists solely because document view blocked the float. Fix
that directly and the second surface — with all its seams — disappears.

## Why the original blocker is already gone

The two hard problems the embedded composer was designed around are
already solved in the current code:

1. **Z-order**: ComRingWindow's document branch already calls
   `setAlwaysOnTop(false)` (view-switch handler, ~line 379). The float
   stays `alwaysOnTop: true` — so in document view the float naturally
   sits ABOVE the document window. No z-order work needed.
2. **Blur-hide**: the comRing `onBlur` guard already returns early when
   `chatDisplay.isTypingMode` — while the user types in the float, the
   unpinned document view does NOT blur-hide. The exact interplay the
   embedded composer avoided is already handled.

## Design

- **The float is the only input control**, in every view.
- **Geometry per view**: on `set-view-mode document`, ComRingWindow
  also moves the float — a bit lower and a bit wider (Rubén's note:
  wider is optional polish) — and restores ring-mode bounds on return.
  One orchestrator, one concern, no state choreography.
- **Tab keeps switching views** (ring ⇄ document): the draft never
  moves, only the backdrop changes. All migration seams are deleted:
  `composer-state:export`, `composer-state:from-ring`,
  `composer-state:return`, `composer-tab-switch` relay, join-on-migrate
  rules, the showOrDefer document gate, `focus-document-composer`.
- **Dictation always routes to the float** — `stt-phrase` and the
  `sendDictationToComposer` review modes lose their surface-selection
  branch.
- **Esc layering unchanged** (composer → view → hide), one
  implementation.
- **Document-specific affordances** that lived in the embedded
  composer (docFormat switch, staged code references) need a home:
  either context-aware extras on the float while document view is
  active, or document-view toolbar buttons that act through the float.
  Decide during implementation by feature inventory.
- Document view content gets bottom padding where the float rests, so
  no content hides behind it.

## What gets deleted (net negative LOC)

- Embedded composer: ~119 `composer` references in
  `document-view.js`, its template/CSS block, clear/Esc/history/send
  duplication.
- All handoff IPC + the relay/listener triads in ComRingWindow and
  ChatDisplayWindow.
- The `isDocumentViewActive()` gate and pendingRestore dance.

## Risk / open items

- **Feature parity inventory** before deleting: list every affordance
  of the embedded composer and confirm each has a home (float or
  toolbar). No silent feature loss.
- Float-over-content interaction: clicks in the float's area must not
  leak to the document underneath (separate windows — true by
  construction; verify scroll-under behavior feels right).
- The float's `showOrDefer` simplification must keep the
  `!manager.isAnyVisible()` pendingRestore path (cold summon).

## Non-goals

- No UX/behavior changes beyond geometry: layered Esc, accumulator,
  ✕/Esc/Enter/Tab, review modes are locked (`stt-pipeline-rework.md`).
- No windowing-model changes: both windows keep their roles; only
  float bounds become view-aware.

## Conformance checklist

- [ ] Feature-parity inventory of the embedded composer, each item
      resolved (float / toolbar / dropped-by-agreement).
- [ ] `document-view.js` contains zero draft state; the only draft in
      the app lives in `chat-display.js`.
- [ ] Composer-related IPC channels reduced to: `stt-phrase`,
      `typing-key-pressed`, typing-mode state, focus routing.
- [ ] Full regression script passes: append-after-Esc,
      dictate-into-typed-text, ✕/Esc/Enter/Tab, ring⇄document round
      trips, blur/pin behavior, volume ducking, F1 hold-to-talk.
- [ ] Float geometry transitions are animated (no teleport between
      views).
