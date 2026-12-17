# Polaris UI Design Philosophy — The Absent Interface

This document describes the design intent behind the Polaris frontend: what
already exists, why it exists in that form, and what contributors building on
top of it (skills with UI, Nexus web components, panels) should aim for. It is
a guideline, not a straitjacket — but deviations should be deliberate, and it
helps to know what is being deviated from.

## Inspiration & intent

Across science fiction — from *Blade Runner* to the Marvel films' JARVIS and
FRIDAY, to the robots of *Interstellar* — one imagined interface recurs:
people do not communicate with advanced AI through chat logs, button grids,
or file menus. They *talk* to it. Conversation has been the culturally
imagined interface to artificial intelligence for decades.

Polaris aims to build what those stories depict. The design was not derived
from any single film; if something resembles a particular depiction, it is
because the same paradigm keeps being independently imagined — and, honestly,
because some of it seeps in subconsciously.

One depiction stands out as especially formative: *Her* (Spike Jonze, 2013).
Not for its overall aesthetic, but because it shows ordinary people doing
ordinary work this way. In one scene the main character dictates a custom
dedication for a letter by simply speaking, and his words appear on screen as
a beautifully written, hand-styled letter — the screen holds only the letter
itself. No windows, no buttons, no toolbars. Spoken intent in, finished
artifact out, with nothing in between that requires interpretation. That
single image captures the target quality of this interface better than any
diagram could.

The measure of success is not "does it look clean" but: **how much
interpretation does the user have to do to get value?** Every visible element
— a button, a border, a scrollbar, a mode indicator — is a small tax on
attention. The design keeps that tax near zero in the resting state, and pays
it only when there is something to exchange.

## The two states

Polaris alternates between two fundamental states, and the whole UX is built
around moving between them with as little friction as possible.

### 1. Ambient presence (the ring)

The ComRing is the resting state: a small, rounded, translucent presence that
says "I am here" and nothing else. Its defining behavior is that **it yields**:

- When the ring loses focus (the user jumps to another application), the
  visual interface disappears entirely — while the assistant's voice stays in
  the background. This is deliberate, and it is the core of the "phone call
  with the OS" feeling: you can move freely across your desktop and the
  conversation continues as audio, with no window demanding attention.
- Disappearance on blur is a *feature*, not a bug, in this state. The
  interface gets out of the way so the user's screen remains theirs.

### 2. The conversation surface (chat, history, documents)

When there is something to exchange — a question, a response, a document — the
surface appears on demand and dissolves when the exchange is over.

- **Summoning input is zero-cost**: pressing any letter or number key brings
  up the text input immediately, with a generously sized typeface. There
  is no button to find, no field to click. Typing intent is enough. In ring
  mode the input is the floating bar; in document view it is the composer
  embedded at the bottom of the surface itself — one view mode, one window.
- **Chat history** (Tab from the ring) brings the recent conversation into
  view, styled as the same soft surface.
- **Document view** renders longer content (including Nexus skill results) as
  a readable, shareable-looking document. It is a peer, app-like surface, not
  an overlay: once open it survives blur, and its composer and its karaoke
  stream live inside its own window — nothing always-on-top hovers over the
  app the user deliberately switched to. The input state (draft stash,
  history) follows the user across view switches, so the two surfaces are
  interchangeable as conversation input.

## Design principles

These are the principles behind the current behaviors. When adding UI, check
your addition against each of them.

### The conversation is the main interface

Text and voice carry meaning; visuals only *support* the exchange. UI elements
never become the primary way to operate the assistant. If something can be
expressed as a conversational turn ("what was that link you showed me?"), it
should not require reopening or navigating a window.

### Every medium reaches every action

The user arrives at the interface through whichever medium is at hand —
voice, keyboard, or mouse/touch — and no available action may be reachable
through only one of them. If an action exists in the UI at all, it must be
performable with every input medium the platform offers, whenever
technically possible: attaching a location from disk to the conversation
should work by typing it, by picking it with a pointer, and by asking for it
aloud ("add the file I just mentioned"). Convenience may legitimately differ
between mediums — typing a long path on an on-screen keyboard is a sub-par
experience, and that is acceptable — but *reachability* is not negotiable.
The test for any new affordance is simple: can it be done by voice alone,
by keyboard alone, by pointer alone? If one of those answers is "no"
without a principled reason, the action is a gap, not a design.

This is the input-side twin of "the conversation is the main interface":
where that principle says meaning flows through conversation, this one says
*control* flows through every medium. Conversational reachability is usually
the cheapest way to satisfy it — an action expressible as a spoken turn
("please open the browser window") becomes available to voice automatically —
which is one more reason skills should expose their actions conversationally
rather than as pointer-only affordances.

It is worth being honest, as elsewhere in this document, that parity is an
aim, not the current reality: voice capture (push-to-talk) today exists only
as a held Space key with the main surface visible — there is no pointer or
conversational route to recording, so a user who cannot use the keyboard
cannot talk to the assistant at all. Gaps like this are regressions against
this principle to be closed, not accepted as the model.

### Everything is soft

Slight rounded corners everywhere, smooth transitions, translucent surfaces.
Hard corners and hard edges read as "things to be avoided" — obstacles. The
system should feel like it flows: panels slide, views cross-fade, presence
fades in and out. Nothing snaps.

### Type is big, reading is effortless

Because the interface is minimal, text is not one element among many — it is
the interface. That is a side advantage to be exploited deliberately: with no
buttons, icons or chrome competing for space, fonts can and should be
reasonably big. Generous type is not an accessibility afterthought or a
nicety; it follows from the same intent as everything else — everything feels
easy. Reading, interacting, nothing to be interpreted. If text on screen
demands squinting or leaning in, the surface is carrying too much, or the
type is carrying too little. Panels contributed by skills and Nexus apps
should hold this bar: a few large words beat many small ones.

### Appear on demand, dissolve when done

Surfaces exist only while there is an active exchange. Windows should not
linger out of habit, and empty states should generally not exist — if there is
nothing to show, the surface should not be there at all. The resting state of
Polaris is the ring (or nothing).

It is worth being honest that these two halves are not equally solved.
**Appearing is the easy half**: it is event-driven (a result arrives, the user
summons input) and the triggers are unambiguous. **Dissolving is the hard
half**, because it requires inferring that the user is actually *done* with a
surface — and that intent is not directly observable. What looks obvious for
the ring (blur = free the screen, voice continues) is a blunt proxy for
reading or comparison surfaces, and no better automatic signal (turn
completion, lull decay) has been settled on yet. This is the defining open
problem of the absent interface as a paradigm: an interface that appears
perfectly but never leaves is not absent at all. Current candidates and the
discussion live in #19; until a principled signal exists, the pragmatic rule
is that every surface must at least be *cheap to dismiss* (Escape, blur in
ring mode), never requiring management.

### Voice survives the interface

The assistant is audible even when nothing is visible. Visual UI is an
optional aid to the conversation, never a requirement for it. A user who never
looks at the screen should still be able to have a complete exchange.

When the assistant's speech *is* visualized, it appears as karaoke-style text
that flows upward and disappears as soon as the spoken expression ends. This
is the voice's only visual trace — **in every view mode**: in ring mode the
floating chat surface shows the lines; in document view they render inside
the document surface itself (over the content, above the composer), never as
a second window and never as a persistent rendering of the answer, because
the log is a record of
the conversation, not a parallel chat surface. The trace's ephemerality is
deliberate: speech in a real conversation leaves no residue, so neither
should its visualization. The spoken words are not log entries to be scrolled
or managed — they exist for the moment they are heard, then vanish, and the
complete answer is recalled through the record when the exchange ends. (Chat
history remains available on demand through the conversation surface, as an
explicit act of recall — not as a permanent fixture.)

Reproduction can be stepped down without touching the record: a press of
Escape mutes the voice and lets the karaoke run at reading speed; holding it
stops the reproduction entirely — voice *and* floating text — while the
answer finishes generating into the history. Neither gesture ever marks or
cuts the recorded answer: the log is what was said, always complete.

### The voice is always live (nothing pre-recorded)

Every word the user experiences as assistant speech is generated in context
— never retrieved from a fixed string. A canned sentence, however well
localized, reads as a recording, and a recording is the opposite of the
live interaction this interface exists to create. The precedent is the
selection-time `skill_intention` sentence: the same mechanical event (a
skill was chosen) becomes natural conversation because it is composed with
the query, the conversation window and the session language in context.

Framework-composed text — card titles, button labels, estimate lines,
receipt pills — belongs to *surfaces*, not speech. The boundary is not
"backend vs frontend" but "what the assistant says vs what the UI shows".
When in-context generation fails, the assistant stays silent and the
mechanical surface carries the information: silence beats a recording.

And the model never states numbers it was not given: sizes, costs and
counts are framework-computed and injected as data. The model words the
truth; the framework owns the truth.

### Content over chrome

Panels and skill views (including Nexus web components) present *content* —
results, documents, renderings of skill data — not control surfaces. A panel
should look closer to a page of paper than to a dashboard. Prefer text that
can be read and copied over buttons that must be found and interpreted.

## The lifecycle contract (as implemented today)

These are the concrete interactions every Polaris surface currently follows.
Contributors adding UI should respect them rather than inventing parallel
mechanisms.

| Input | Effect |
| --- | --- |
| Any letter / number key | Enters typing mode; the input surface appears with generous font — the floating bar in ring mode, the embedded composer in document view |
| Escape (in typing mode) | Closes the input surface (draft abandoned) |
| Escape (document view, composer open, idle) | Closes the composer; the view switch waits for a second Escape |
| Escape (ring or document view, response in flight) — press | Mutes reproduction: TTS stops, the answer keeps streaming as fast karaoke, and lands complete in the chat history when generation ends |
| Escape (ring or document view, response in flight) — hold | Stops message reproduction: TTS and karaoke both stop; the answer still completes into the chat history, unmarked |
| Escape (ring, idle) | Hides all windows |
| Escape (document view, pending consent offer) | Dismisses the offer: the card dissolves and the one-shot decision token is consumed — a dead offer can never be honored afterwards. If the card was the only document item, the surface empties and the view returns to the ring |
| Escape (document view) | Returns to the ring view |
| Tab (ring) | Shows chat history |
| Tab (history / document view) | Returns to the ring |
| Alt + letter (pending consent card) | Resolves the decision — the keyboard's twin of the tap, bound mechanically to the first letter of each (localized) button label |
| Arrow up / down (input bar) | Steps through previous drafts; the in-progress draft is stashed and restored; ↓ ends on an empty input |
| User turn while a response is in flight | Queued (never dropped); dispatched, newline-joined, when the answer finishes |
| Window blur | Ring view hides (voice continues); typing mode is intended to be cancelled (currently persists main-side — known landmine, see the windowing model reference) |

Two keys carry structural meaning, everywhere and without exception:
**Tab switches surfaces** — it moves between views and never decides
anything; **Escape means leave** — it withdraws the user's presence from
whatever holds it, which includes withdrawing an unanswered question
(the consent card's offer dies with it). Modifier combos are in-surface
accelerators, never typing prefixes: an Alt-combo resolves a pending
decision or does nothing, but it never enters typing mode — the
any-letter-summons-input invariant is untouched by them.

The `WindowManager` (`polaris/windows/WindowManager.js`) and the per-window
handlers (`getHandlers()` in each window class) enforce the show/hide/focus
lifecycle; window-level chrome (always-on-top, focusable, transparency) is
configured there, not in the web components. New windows should plug into this
lifecycle rather than managing their own visibility rules.

The mechanics behind these interactions — mouse-event gating, shadow-DOM
event retargeting, input history semantics, the PTT release defense, and the
debugging workflow — are documented in
[polaris-windowing-model.md](../architecture/polaris-windowing-model.md).

## Guidance for contributors (skills, Nexus apps, panels)

Nexus skills can ship template web components that render their results.
Some contributors have already pushed these well beyond simple views into
full panels — that is welcome; the system is open. The ask is only that what
you build *speaks the same language*:

- **No chrome of your own.** Don't add persistent toolbars, status bars, or
  button clusters to your component. If an action is needed, prefer making it
  conversational (the skill itself), or the smallest soft affordance possible.
- **Soft shapes, soft motion.** Rounded corners, translucent backgrounds,
  eased transitions. Match the existing surfaces rather than introducing a
  competing visual style.
- **Readable, copyable content.** Text should be selectable text, not
  screenshots or canvas renders. Generous font sizes are the norm, not a
  nicety.
- **Respect dissolution.** Your component appears when its content is
  relevant and yields when the exchange ends. It should never require manual
  closing to restore the ambient state.
- **Assume the user may be listening, not looking.** Summarize state verbally
  where it matters; don't encode critical outcomes only in visuals.
- **Every action, every medium.** Whatever your component offers must be
  reachable by voice, by keyboard, and by pointer. Exposing the action
  through the skill itself (as a conversational turn) gives voice
  reachability for free; a pointer-only or keyboard-only affordance is a
  gap, not a choice.

## Sovereignty: the home PC against the mainframe

The interface philosophy rests on a sovereignty stance that the project
applies system-wide (see also "Local-first, user-authoritative" in
`AGENTS.md`): everything runs locally, the user is the authority on their own
machine, and there are no accounts gating features.

For the conversational stack specifically this means: **every service that
can run locally, does.** The price of that choice is paid knowingly — local
TTS (Kokoro via ONNX) and STT (Faster Whisper) do not yet match the raw
precision and speed of cloud providers running racks of GPUs in parallel,
though the gap keeps narrowing and "good enough" is the honest bar, not
perfection.

STT deserves special emphasis, because the entire interaction model hangs on
it: **voice is only the primary interface while it works.** If speech input
fails or frustrates often enough, users don't complain — they quietly revert
to typing, and with it the whole absent-interface paradigm collapses back
into a conventional chat window. This happens even to people who believe in
the paradigm (and it happens fast in noisy environments). The real metric for
STT work is therefore not word-error-rate but something harder: *does the
user still reach for their voice tomorrow?*

What is bought in exchange is not negotiable: the knowledge that your voice —
your most intimate input channel — is never stored in some third-party
infrastructure for unknown purposes. And when local models are in place, the
entire system is a **fully conversational, completely offline-capable AI
companion** running on a home PC. That combination — natural conversation,
zero cloud dependency — is a major achievement of this architecture, and the
direct descendant of the original personal-computing idea: the home computer
standing against the mainframes of the 1970s.

The UI follows from this the same way the architecture does: no sign-in
surfaces, no upsell prompts, no cloud-status chrome. An absent interface
backed by local services has nothing to extract and nowhere to phone home.

## Known tensions (tracked as GitHub issues)

The canonical discussion and decision record is the GitHub issue tracker —
this section only mirrors it so readers of the design doc know these are
open, not settled.

- **UI state-visibility & lifecycle issues** — blur vs. document view, exit
  signals, in-flight user turns, stuck push-to-talk, live documents vs. the
  open record: tracked in #19. The TTS abort limbo and in-flight
  concurrency are resolved (mute/silence reproduction model + turn
  queueing, `dev012-streamui`); exit signals and the document-arrival
  policy (item 10) remain open.
- **STT experience / capture & transport rework** — the conversational loop
  is only as good as its weakest half; phased plan in
  `docs/proposals/stt-pipeline-rework.md`, tracked in #20.
