# Proposal: Document View as a Self-Contained Surface (Embedded Composer + In-Window Stream)

**Status:** Draft — agreed direction, staging pending execution.
**Author:** Rubén Gómez
**Date:** 2026-11-16
**Related:** Issue #19 (lifecycle/blur work — this proposal executes its item 1 follow-through), `docs/architecture/polaris-windowing-model.md` (canonical windowing reference, needs updating with this), `docs/guidelines/ui-philosophy.md` (design intent), commit `1eaabaf4` (document view survives blur)

---

## 1. Problem

Document view (the expanded ComRing surface) recently stopped auto-hiding on
blur (`1eaabaf4`, #19 item 1). That change is correct — the philosophy doc
itself concedes that "blur = free the screen" is a ring-mode behavior, wrong
for reading/comparison surfaces — but it exposed a structural mismatch that
was previously masked by the hide:

**The two-window model was designed for ring mode, and document view quietly
broke its premises.** `ChatDisplayWindow` remains, in every view mode, an
unconditional always-on-top transparent float (`level: 'floating'`,
`alwaysOnTop: true`) hosting two things: the composer (typing-mode input bar)
and the karaoke streaming reveal. Concretely:

1. **Z-order fight** — in document view both windows are visible; the #19
   item 8 "deterministic z-order" fix (`moveTop`) papers over the stacking
   ambiguity instead of removing it.
2. **Floats over foreign windows** — since document view survives blur, the
   always-on-top ChatDisplay hovers over the app the user deliberately
   switched to.
3. **Focus stealing during streaming** — `llm-stream` calls `showOrDefer()`
   on every chunk; `show()` + `setIgnoreMouseEvents(false)`, plus
   `focus-chat-display` and `restoreAfterBackgroundWork`, all grab focus
   unconditionally. While karaoke runs, the floating window repeatedly wins
   focus from whatever the user is doing.
4. **The karaoke lines exist only in the ChatDisplay renderer** — by explicit
   philosophy decision ("the floating lines are the answer's single visual
   trace, in every view mode"). That decision predates blur-survival; it is
   what forces the floating window to exist during streaming in document
   view at all.

The floating-window model works well in ring mode and should stay there. The
problem is specific to document view: once the ring window becomes a
peer, app-like surface, a second always-on-top float is architecturally
incoherent.

## 2. Direction (decided)

**One view mode = one window.** Document view collapses to a self-contained
surface:

- The composer is **embedded at the bottom of the document surface**
  (classic chatbot placement, `ChatDisplayWindow` becomes ring-mode-only).
- The karaoke stream renders **inside the document window** (ephemeral
  floating layer), never in an external window.

Decisions taken during discussion:

- **Composer layout** (Q1): soft, translucent, constrained-width bottom bar
  aligned with the document column — the "everything is soft" principle wins
  over a full-width bar.
- **Stream visibility** (Q2): the stream must remain visible in document
  view — it is the transition aid from chatbot habits to the conversational
  model (text synchronized with the stream/TTS). Hiding it while unfocused
  is not an option; it just must never leave the document window's bounds or
  interact with focus.
- **Karaoke semantics unchanged** (Q2 follow-up): ephemeral floating lines,
  dissolving as spoken — the record-vs-speech philosophy is preserved; only
  the *hosting* changes (in-window instead of external window). Streaming
  inline into the chat-history log was rejected: the log is a record, not a
  parallel chat surface.
- **Ring mode: zero changes.** The floating ChatDisplay is genuinely good
  in ambient mode; its flow (typing-key relay, history, draft stash) stays.
- **Typing summons while unfocused** (Q resolved): in document view the
  surface must be focused to capture typing — matching the ring, which only
  captures typing while focused (F1 restores that focus). The "type anywhere"
  magic stays an ambient-ring-mode behavior; the document surface is a peer
  window the user summons with F1.

## 3. Key structural fact

`document-view` lives **inside the com-ring renderer** (`com-ring.js` hosts
the `<document-view>` element). Stream events already terminate in
com-ring.js before being forwarded cross-window to ChatDisplay. So both the
in-window stream layer and the embedded composer need **no new windows and
no new IPC paths** — only rerouting of existing events, and in the
muted/fast-karaoke path the reveal can happen same-renderer, skipping the
`ipcRenderer.send('llm-stream')` → main → ChatDisplay round-trip entirely.

## 4. Staged plan

Ordered so the system is never left with invisible streaming; each stage is
independently committable, testable and revertable.

### Stage 1 — stop the bleeding (small, partially throwaway)

Gate `ChatDisplayWindow` on `comRing.isDocumentView`: skip `showOrDefer()`
(`llm-stream`, `typing-key-pressed`, `composer-stage`), skip `moveTop` and
focus in `onShow`, skip the `focus-chat-display` grab. Known temporary cost:
no visible text trace in document view while streaming. Ring mode untouched.
Superseded branches get deleted in stage 4.

### Stage 2 — in-surface stream layer (restores visual feedback early)

Ephemeral stream layer in `document-view.js`: floating lines over the
chat-history area, above the future composer slot, same reveal semantics and
speed derivation (`flags.duration`) as chat-display's. com-ring.js routes
reveals to the in-surface layer when `currentView === 'document'` instead of
forwarding to chat-display; the fast-karaoke/muted path (`streamChunkFast`,
backpressure via `animation-completed`) ports over naturally. Stage 1 guard
stays (harmless — the float simply never shows in document view).

### Stage 3 — embedded composer (the structural change)

Soft constrained-width composer at the bottom of the document surface.
`ChatDisplayWindow` hides on entering document view. Reroute in document
view: `ready-for-transcription` / typing review, `typing-key-pressed`,
`composer-stage` terminal staging (file browser), draft/history migration
both directions on view switch. Ring mode keeps the floating bar.

### Stage 4 — cleanup + docs

Delete stage-1 guard branches superseded by stages 2–3; prune only what the
embed actually obsoletes (do **not** drive the typing-mode FSM refactor,
#20, in passing — the windowing-model doc warns the current quirks must not
be built upon, but their full resolution is a separate change). Update
`docs/architecture/polaris-windowing-model.md` (canonical reference —
currently documents the floating-bar-in-both-modes model) and
`docs/guidelines/ui-philosophy.md` view-mode wording. Lint all touched files.

## 5. Deferred decisions (settled in their stage)

- **Draft hand-off details** — during stage 3: exact migration semantics of
  input history/draft stash across view switches (full history mirror vs.
  draft only).
- **Background completion** — during stage 2: with blur-survival, streamed
  text lands in the possibly-unfocused document history with no focus grab;
  `pendingRestore` deferral stays only for the whole-app-hidden case.
  Confirm interaction with `restoreAfterBackgroundWork`.
