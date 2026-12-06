# Proposal: File browser surface — native document-view listing driven by a skill

**Status:** Draft — slices 1–2 implemented (surface, fuzzy filter,
keyboard navigation, `/testbrowser`); slice 3 (interaction model rework)
implemented; slices 4–5 pending. No issue opened yet (open one when the
remaining slices start, per the proposal workflow in `AGENTS.md`).
**Date:** 2026-12-15
**Related:** `polaris/components/document-view.js` (`renderConsentCard`, the precedent surface), `polaris/components/document-view.css` (`.consent-*` visual grammar), `polaris/components/com-ring.js` (`documentview-consent-decision` handler, event→action routing), `ainara/orakle/skills/system/filescanner.py` (`SystemFilescanner`), `ainara/orakle/skills/system/finder.py` (`SystemFinder`), `docs/guidelines/ui-philosophy.md`, `docs/architecture/skills-doctrine.md`, issue #26 (consent card, the seed of mechanical authorization #18)

---

## 1. Motivation

Referencing and exploring files is a missing everyday capability. The
conversational path exists — `SystemFinder` (natural-language file search)
and `SystemFilescanner` (overview / search / list / exists) — but its
results come back as text, with no visual surface to browse, filter or act
on. Composer-level affordances (an `@` fuzzy picker, à la Slack/Discord)
were considered and **rejected** as the primary design: a keyboard-driven
control surface is developer culture, not the absent interface (see
`docs/guidelines/ui-philosophy.md` — "the conversation is the main
interface", "content over chrome").

The design that fits the philosophy is the one the consent card already
proves: **a mechanical surface rendered natively by the framework, driven
by a skill's structured result, whose interactions flow back through the
conversation pipeline as user turns.** Navigation *is* conversation; the
listing is a view over conversational state, not a parallel control
surface.

Goals:

- Browse directories, fuzzy-filter entries by name, and reference or open
  files — with big type, soft motion, zero chrome.
- Keep every fact mechanical: names, sizes, dates and counts are
  framework-computed in the payload; the model never states them.
- Add no new cross-component contract (no iframe reverse channel, no
  parallel lifecycle). Reuse the consent card's patterns verbatim.

## 2. Design sketch

### 2.1 Skill side: `SystemFilescanner` gains a `browse` action

Extend the existing skill rather than adding a core skill (core bloat
degrades routing — one more candidate for every query). `browse` returns a
UI-ready listing of one directory:

```
{
  "success": True,
  "cwd": "/home/user/Documents",
  "parent": "/home/user",          # None at filesystem roots
  "entries": [
    {"name": "report.pdf", "path": "/home/user/Documents/report.pdf",
     "is_dir": False, "size": 48213, "mtime": "...", "n_children": 0},
    ...
  ],
  "truncated": False, "total_entries": 57
}
```

- Sorted mechanically (directories first, then by name); hidden entries
  and ignore rules follow the scanner's existing conventions.
- `n_children` (for directories) lets the renderer show "12 items" without
  a second round-trip.
- Result carries `instance_key: "filebrowser"` so re-invocations update
  the same document item instead of stacking (reserved field, view-mode
  semantics).

Fuzzy *filtering* is presentational (client-side, §2.3) — it re-renders
data already returned. Deeper discovery stays conversational (`search`
action, `SystemFinder`).

### 2.2 Orakle → Polaris: a new signal format

A skill result marked as a file listing reaches Polaris like
`consent_request` does today: a new signal type (e.g. `file_listing`) →
`switchToDocumentView('filebrowser')` → `appendDocumentContent(content,
'filebrowser')`. The payload is fully backend-composed and localized
(title line, entries, parent path) — the renderer stays a generic,
strictly presentational listing renderer, exactly as `renderConsentCard`
renders any consent client unchanged.

### 2.3 Renderer: native, in `document-view.js`

- **Rows**: one soft text row per entry — name (dominant), mechanical
  meta line (size / date / item count, framework-computed). Big type,
  borderless, touch-sized targets, `textContent` only. The model's
  framing stays subordinate (spoken synthesis; optional quote line) —
  the consent invariant applied to browsing: facts dominate, prose
  supports.
- **Fuzzy filter**: a soft input styled after the existing
  `.search-input` popup; filters the received entries client-side with a
  small subsequence scorer (~100 lines, no dependency). Empty query shows
  the full listing. The filter is an in-surface aid, not chrome: it
  appears with the listing, dissolves with it. It doubles as a
  subdirectory navigation aid (type "proj", Enter on the `projects/`
  row). It is TWO-TIER: current entries match by name, and a capped
  directory index shipped in the payload (`subdirs`, directories only,
  relative paths, bounded breadth-first walk — shallow directories
  first, honest truncation flags) surfaces ranked "Deeper matches"
  below the listing when the query matches beyond it: typing `ainara`
  at home offers `lab/src/ainara` without walking there level by
  level. Selecting a deep match navigates and stages exactly like a
  directory row. Escape is two-staged with a query typed: the first
  Escape clears the filter (in-surface), a second leaves the view.
  With the filter empty, Escape falls through untouched — the mute/leave
  gesture must never need two presses.
- **Selection**: the single highlight color (`#f0f000`) marks the
  keyboard-focused row — same palette discipline as consent (yellow is
  reserved for the framework's question and the user's decision).
- **In-place updates**: a navigation turn replaces the listing inside the
  same document item with a soft cross-fade. The conversation record
  holds the exchange; the surface is a live view of one location, not a
  log.

### 2.4 The interaction model: mechanical navigation + terminal selection

Browsing is a **UI activity, not a conversation activity** (agreed
design; supersedes the original turn-injection sketch): clicks never
send messages, never synthesize speech, never write history — and the
composer is never touched while browsing (no focus fight, no overlap:
the ChatDisplay input stays hidden until a terminal action). The
conversation is where the *use* of a picked file happens.

| Gesture | Browser | Composer | Focus | Record |
| --- | --- | --- | --- | --- |
| Click dir / Enter | navigate (mechanical REST) | untouched | stays on the filter | none |
| `..` | navigate up | untouched | stays on the filter | none |
| Cwd chip click / Shift+Enter | dissolves | `@<cwd>` staged; typing mode | → composer | none yet |
| Click file / Enter | dissolves | `@<file>` staged; typing mode | → composer | none yet |
| Esc (doc view) | dissolves to ring | untouched — pure cancel | — | none |
| Conversational opening | opens via routing + synthesis | — | — | turn recorded |

Rules:

- **The pick chip**: below the filter, a filled chip shows the current
  directory — the explicit "pick where I am" action (click, or
  Shift+Enter from the filter, the chip's keyboard twin). The chip is
  the terminal action for directories; file rows are the terminal
  action for files. Both stage the reference and dissolve the view.
- **Esc = cancel, trivially**: since browsing never writes to the
  composer, Escape has nothing to undo — the staged-candidate
  disappear­ance needs no undo machinery at all.
- **Staged-span discipline (composer side, terminal only)**: ONE span
  holds the staged reference; re-picking replaces it if the user left
  it intact (picking a file after a directory supersedes it),
  otherwise it appends ("summarize " survives). The moment the user
  edits over the span, staging yields. Send, history recall and draft
  restore end the staging.
- **Focus split**: the composer only appears at a terminal action,
  with focus — browsing never competes for it.
- **Mechanism**: navigation runs through a pybridge passthrough
  (`/framework/browse` → Orakle `/run/system_filescanner`, browse
  action only, read-only by construction) — com-ring→pybridge stays
  the single seam. Failures surface as the mechanical error line.
- **Voice**: mechanical navigation is silent; only the conversational
  opening keeps its synthesis sentence.

### 2.5 Later accelerators

Reveal-in-file-manager (a purely mechanical OS action, com-ring side,
same tier as `urlopener`) and Alt+first-letter accelerators follow the
consent-button grammar when they land. Shift+click multipick (append
instead of replace) is deferred with them.

### 2.6 `/browse`: the mechanical shortcut

Advanced users can trigger the surface by command: `/browse [path]`
joins the existing command dispatcher (`_handle_command` in
`framework/chat_manager.py`), which intercepts `/...` input **before any
LLM routing** and already carries the precedent (`/testconsent`
mechanically produces a document-view surface with zero model calls).

- `/browse` invokes the browse capability directly and emits the
  `file_listing` signal: zero LLM calls, deterministic, instant.
- It rides the existing convention that executed commands are kept out
  of the model's view — no context pollution.
- It records the listing in the chat history like other surfaces do, so
  the record stays complete.

It is a third entry point to the *same* surface, not a parallel feature:
voice ("open my Documents"), plain conversational typing ("browse
Documents") and `/browse ~/Documents` all converge on the same surface.
A `/testbrowser` command (same dispatcher, real `$HOME` sample listing,
no skill execution) exercises the surface without Orakle.

### 2.7 Lifecycle & dissolution

The listing is **content, not a pending offer**: no TTL, no
dismiss-with-consume semantics.

- Escape (document view) returns to the ring — dissolution already works;
  the listing persists as part of the record, recalled like any doc item.
- On the next user turn the live listing is *swept* like resolved consent
  cards (soft fade) if superseded — it is a view, not a receipt to
  manage.
- Voice: the skill's synthesis sentence announces what is shown ("Here is
  what's in your Documents folder…"); the surface is the visual aid. A
  user who never looks at the screen still gets the answer.

## 3. Implementation slices

1. **Vertical slice** — DONE: `browse` action → `file_listing` signal →
   native renderer → in-place updates.
2. **Fuzzy filter + keyboard navigation** — DONE (arrows, Enter, yellow
   selection, two-staged Escape), plus `/testbrowser` (real `$HOME`
   sample).
3. **Interaction model rework** — designed & agreed (§2.4): pybridge
   `/framework/browse` passthrough; com-ring navigation switch (fetch +
   addDocument, turn injection removed); staging IPC (`composer-stage`/
   `composer-unstage`) into chat-display with the staged-span stack.
4. **`/browse [path]` command** in the `_handle_command` dispatcher
   (mechanical path, no routing).
5. **Generic-surface promotion** (optional, later): any skill — core,
   user or Nexus — whose structured result carries the listing shape gets
   the surface, without shipping UI; the `_components/` iframe path stays
   untouched for richer third-party needs.


## 4. Deliberately out of scope

- **Shift+click multipick** (append instead of replace): deferred until
  the single-reference flow settles.
- **Tree widget, multi-pane, drag-and-drop**: dashboards, not pages of
  paper.
- **Content search UI**: already conversational (`SystemFilescanner`
  `search`, `SystemFinder` + recoll).
- **Write operations**: the scanner is read-only; anything that modifies
  files is an authorization-policy question (#18), not a browser feature.

## 5. Risks & open questions

- **Turn-injection text localization**: the mechanical user turn is
  composed framework-side; it can be templated per session language (user
  turns are input, not speech — a fixed template is acceptable, but the
  routing model should not be taught to expect one exact phrasing).
- **Large directories**: `truncated` + `total_entries` must surface in the
  renderer (mechanical line), with the conversational narrowing guidance
  the scanner already gives. Never paginate silently.
- **doc-view stacking**: how the listing item coexists with chat-history
  and other doc items (it is one item among the stacking grid; the
  in-place update avoids unbounded growth).
