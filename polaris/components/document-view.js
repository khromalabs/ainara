/* global BaseComponent */
/* eslint no-undef: "error" */

const fs = require('fs');
const Pikaday = require('pikaday');
const electronModule = require('electron');
const joinDictation = require('../framework/dictation-join');
const EscGuard = require('../framework/esc-guard');
const pikadayCSS = fs.readFileSync(
    require.resolve('pikaday/css/pikaday.css'), 'utf8'
);

// LRU cap for view-mode panel instances (#30, proposal §9.1 — a config
// key will replace this constant when surface settings land). Panel-mode
// singletons are never evicted.
const MAX_NEXUS_VIEW_PANELS = 5;

class DocumentView extends BaseComponent {

    constructor() {
        super();
        this.isVisible = false;
        this.selectedText = null;
        // Document view pin (#19 follow-up): renderer mirror of the
        // main-process state (main is authoritative — blur decisions
        // happen there). Every document item's pin button reflects it;
        // unpinned, the surface auto-hides on blur like the ring.
        this.documentPinned = false;
        // In-surface karaoke stream (document-view composer proposal,
        // stage 2): ephemeral floating lines over the document surface,
        // replacing the external ChatDisplay float as the answer's visual
        // trace in document view. Serialized reveals (#19 item 3 pattern
        // from chat-display): chunks arriving while playback is muted skip
        // the com-ring TTS queue, so reveals are chained here to keep
        // phrases appearing one after another instead of all at once.
        this.streamChain = Promise.resolve();
        this.streamGeneration = 0;
        this.streamLayer = null;
        // Embedded composer (document-view composer proposal, stage 3):
        // the input surface lives at the bottom of the document surface;
        // ChatDisplayWindow becomes ring-mode-only. State mirrors the
        // floating bar's semantics (input history, draft stash, staged
        // reference) so both surfaces stay interchangeable.
        this.composerArea = null;
        this.composerInput = null;
        this.composerTyping = false;
        // Draft migrated from the floating bar, adopted visibly on the
        // next composerOpen (composer-state seam, ring → document).
        this.migratedDraft = null;
        this.messageHistory = [];
        this.historyIndex = 0;
        this.stashedDraft = null;
        this.stagedSpan = null;
        this.stagedRef = null;
        this.composerKeydownHandler = null;
    }

    async connectedCallback() {
        try {
            const template = this.requireTemplate('document-view-template');
            await this.loadStyles('./document-view.css');
            this.shadowRoot.appendChild(template.content.cloneNode(true));
            this.container = this.shadowRoot.querySelector('.document-container');

            // File browser filter accelerators (bound once): Ctrl+D
            // focuses the directory filter, Ctrl+F the file filter —
            // only while a browser surface is open, and only from the
            // ComRing window (this document), so typing in the composer
            // is never interrupted. The summons handler already skips
            // Ctrl-combos, so there is no interference.
            document.addEventListener('keydown', (e) => {
                if (!e.ctrlKey || e.altKey || e.shiftKey || e.metaKey) {
                    return;
                }
                const key = e.key.toLowerCase();
                if (key !== 'd' && key !== 'f') {
                    return;
                }
                const browserItem = this.container?.querySelector(
                    '.document-item[data-format="filebrowser"]'
                );
                if (!browserItem) {
                    return;
                }
                const target = browserItem.querySelector(
                    key === 'd'
                        ? '.filebrowser-filter'
                        : '.filebrowser-file-filter'
                );
                if (!target || target.disabled) {
                    return;
                }
                e.preventDefault();
                e.stopPropagation();
                target.focus();
                console.log('[FBAccel] Ctrl+' + key + ' -> focus',
                    key === 'd' ? 'directory filter' : 'file filter');
            });

            // Chat-history navigation shortcuts (Ctrl+F search focus,
            // Ctrl+Left/Right day hop, Ctrl+Up/Down content scroll).
            // Registered ONCE here, not per addDocument: every history
            // re-open used to stack a duplicate document-level listener.
            // The embedded composer and the search input live across
            // shadow roots, so keys typed into an in-surface editable are
            // TEXT EDITING, not surface navigation: Ctrl+Left/Right keep
            // their caret semantics (word jump) instead of also flipping
            // the history day underneath the user's hands.
            document.addEventListener('keydown', (e) => {
                const inner = e.composedPath ? e.composedPath()[0] : e.target;
                if (
                    inner &&
                    ((inner.tagName &&
                        /^(INPUT|TEXTAREA)$/i.test(inner.tagName)) ||
                        inner.isContentEditable)
                ) {
                    return;
                }
                const historyItem = this.container?.querySelector(
                    '.document-item[data-format="chat-history"]'
                );
                if (!historyItem) {
                    return;
                }
                if (e.key === 'f' && e.ctrlKey) {
                    // The file browser owns Ctrl+F while its surface is
                    // open (its accelerator is bound at startup) — the
                    // history search must not steal the focus back.
                    if (
                        this.container.querySelector(
                            '.document-item[data-format="filebrowser"]'
                        )
                    ) {
                        return;
                    }
                    const searchInput = this.shadowRoot.querySelector(
                        '.search-input'
                    );
                    if (searchInput) {
                        searchInput.focus();
                    }
                    return;
                }
                if (e.key === 'ArrowLeft' && e.ctrlKey) {
                    this.emitEvent('history-prev-clicked');
                    return;
                }
                if (e.key === 'ArrowRight' && e.ctrlKey) {
                    const nextButton = this.shadowRoot.querySelector(
                        '.nav-button.next'
                    );
                    if (nextButton && !nextButton.disabled) {
                        this.emitEvent('history-next-clicked');
                    }
                    return;
                }
                if (e.key === 'ArrowUp' && e.ctrlKey) {
                    const contentArea = historyItem.querySelector(
                        '.document-content'
                    );
                    contentArea?.scrollTo({ top: 0, behavior: 'auto' });
                    return;
                }
                if (e.key === 'ArrowDown' && e.ctrlKey) {
                    const contentArea = historyItem.querySelector(
                        '.document-content'
                    );
                    contentArea?.scrollTo({
                        top: contentArea.scrollHeight,
                        behavior: 'auto',
                    });
                }
            });

            // Inject styles for search popup
            const style = document.createElement('style');
            style.textContent = `
                ${pikadayCSS}
                .search-container {
                    position: relative;
                    display: flex;
                    align-items: center;
                    margin-right: 10px;
                }
                .search-input {
                    background: rgba(0, 0, 0, 0.3);
                    border: 1px solid rgba(255, 255, 255, 0.2);
                    color: white;
                    padding: 4px 8px;
                    border-radius: 4px;
                    outline: none;
                    font-family: inherit;
                    width: 190px;
                    transition: width 0.2s, background 0.2s;
                }
                .search-input:focus {
                    width: 240px;
                    border-color: rgba(255, 255, 255, 0.5);
                    background: rgba(0, 0, 0, 0.6);
                }
                .search-results-popup {
                    position: absolute;
                    top: 100%;
                    right: 0;
                    width: 300px;
                    max-height: 400px;
                    overflow-y: auto;
                    background: #1a1a1a;
                    border: 1px solid #444;
                    border-radius: 4px;
                    box-shadow: 0 4px 12px rgba(0,0,0,0.5);
                    z-index: 1000;
                    display: none;
                    margin-top: 5px;
                }
                .search-results-popup.visible {
                    display: block;
                }
                .search-result-item {
                    padding: 8px 12px;
                    border-bottom: 1px solid #333;
                    cursor: pointer;
                    display: flex;
                    flex-direction: column;
                    gap: 2px;
                }
                .search-result-item:last-child {
                    border-bottom: none;
                }
                .search-result-item:hover {
                    background: #333;
                }
                .search-result-date {
                    font-size: 0.75em;
                    color: #888;
                }
                .search-result-text {
                    font-size: 0.9em;
                    color: #eee;
                    white-space: nowrap;
                    overflow: hidden;
                    text-overflow: ellipsis;
                }
                .highlight-flash {
                    animation: flash-highlight 2s ease-out;
                }
                @keyframes flash-highlight {
                    0% { background-color: rgba(255, 255, 0, 0.3); }
                    100% { background-color: transparent; }
                }
                /* Pikaday container */
                .pika-container-wrapper {
                    position: absolute;
                    top: 100%;
                    left: 0;
                    z-index: 1001;
                    display: none;
                    margin-top: 5px;
                }
                .pika-container-wrapper.visible {
                    display: block;
                }
                /* Pikaday dark theme */
                .pika-single {
                    background: #1a1a1a;
                    border: 1px solid #444;
                    border-radius: 4px;
                    box-shadow: 0 4px 12px rgba(0,0,0,0.5);
                    color: #eee;
                    font-family: inherit;
                }
                .pika-single.is-bound {
                    box-shadow: 0 4px 12px rgba(0,0,0,0.5);
                }
                .pika-title {
                    background: #252526;
                    border-bottom: 1px solid #333;
                    padding: 4px 0;
                }
                .pika-label {
                    color: #eee;
                    background: transparent;
                    font-size: 14px;
                }
                .pika-prev, .pika-next {
                    filter: invert(1);
                    opacity: 0.7;
                }
                .pika-prev:hover, .pika-next:hover {
                    opacity: 1;
                }
                .pika-table th {
                    color: #888;
                    font-size: 12px;
                }
                .pika-table td {
                    border: none;
                }
                .pika-button {
                    background: transparent;
                    color: #ddd;
                    border-radius: 3px;
                    text-align: center;
                }
                .pika-button:hover {
                    background: #333 !important;
                    color: #fff;
                    border-radius: 3px;
                }
                .is-today .pika-button {
                    color: #f0f000;
                }
                .is-selected .pika-button {
                    background: rgba(80, 214, 219, 0.4) !important;
                    color: #fff;
                    box-shadow: none;
                    border-radius: 3px;
                }
                .is-disabled .pika-button,
                .is-outside-current-month .pika-button {
                    color: #555;
                    opacity: 0.5;
                    pointer-events: none;
                }
                .pika-select {
                    background: #333;
                    color: #eee;
                    border: 1px solid #555;
                }
                .is-today .pika-button {
                    color: #f0f000;
                }
                .is-selected .pika-button {
                    background: #4a4a4a !important;
                }
                .pika-label:hover {
                    color: #f0f000;
                    cursor: pointer;
                }
                .is-disabled .pika-button {
                    background: #1a1a1a;
                    color: #888;
                }
            `;
            this.shadowRoot.appendChild(style);

            this.container = this.shadowRoot.querySelector('.document-container');

            this.initComposer();

            this.hide(); // Initially hidden

            // Capture the last text selection made anywhere in the component.
            // CLIPBOARD is NOT touched here (explicit actions only). We mirror
            // to PRIMARY (Linux) so middle-click paste always matches the
            // visible selection, even under Wayland/XWayland.
            this.shadowRoot.addEventListener('mouseup', (e) => {
                // Ignore mouseups on controls so clicking buttons doesn't
                // clobber the captured selection
                if (e.composedPath().some(
                    n => n.closest && n.closest('button, a, input, .date-picker-trigger')
                )) {
                    return;
                }
                const text = this.getSelectedText();
                this.selectedText = text;
                if (text && process.platform === 'linux') {
                    electronModule.clipboard.writeText(text, 'selection');
                }
            });
        } catch (error) {
            this.showError(error);
        }
    }

    /**
     * Build the consent card DOM (issue #26 P2).
     *
     * Generic decision surface (#18 primitive shape): the backend
     * composes EVERYTHING the card shows — title, quote (the mechanical
     * estimate line, #37)
     * already spoken/persisted in the conversation), button labels and
     * the session/expiry note, all localized to the session language.
     * This component is strictly presentational and renders any future
     * consent client unchanged.
     *
     * The quote is the model explaining (subordinate); the title and
     * buttons are the framework deciding (dominant) — the consent
     * invariant made visible. TextContent only throughout.
     */
    renderConsentCard(documentElement, content) {
        documentElement.dataset.decisionId = content.decision_id;
        // The one-shot token lives in the render closure; keep it on the
        // item so Escape-dismissal can hand it to com-ring for the
        // server-side consume (#26).
        documentElement.consentToken = content.token;
        const card = document.createElement('div');
        card.className = 'consent-card';

        const headline = document.createElement('div');
        headline.className = 'consent-headline';
        headline.textContent = content.title || 'Accept?';
        card.appendChild(headline);

        if (content.quote) {
            const quote = document.createElement('div');
            quote.className = 'consent-quote';
            quote.textContent = content.quote;
            card.appendChild(quote);
        }

        const buttons = document.createElement('div');
        buttons.className = 'consent-buttons';
        const decisions = content.buttons || [
            { id: 'approve', label: 'Yes', style: 'primary' },
            { id: 'deny', label: 'No', style: 'secondary' },
            { id: 'always_allow', label: 'Always', style: 'ghost' },
        ];
        const keyBindings = {};
        const decisionEls = {};
        for (const b of decisions) {
            const el = document.createElement('button');
            el.className = 'consent-button ' + (b.style || 'secondary');

            // Keyboard accelerator (#26), mechanically derived so this
            // stays a generic renderer: Alt + first letter of the
            // (localized) label. Labels without a latin letter (e.g. CJK
            // localizations) simply get no binding — the buttons remain
            // the authority. First button wins a letter collision.
            const match =
                typeof b.label === 'string' ? b.label.match(/[a-zA-Z]/) : null;
            if (match && !(match[0].toLowerCase() in keyBindings)) {
                const letter = match[0].toLowerCase();
                keyBindings[letter] = b.id;
                const label = document.createElement('span');
                label.className = 'consent-button-label';
                label.textContent = b.label;
                el.appendChild(label);
                const hint = document.createElement('span');
                hint.className = 'consent-button-hint';
                hint.textContent = 'Alt+' + match[0].toUpperCase();
                el.appendChild(hint);
            } else {
                el.textContent = b.label;
            }

            el.addEventListener('click', () => {
                this.resolveConsent(documentElement, content, b.id, el);
            });
            buttons.appendChild(el);
            decisionEls[b.id] = el;
        }
        card.appendChild(buttons);

        // The keyboard's twin of the tap (capture phase, so it precedes
        // com-ring's document-level handlers; com-ring itself ignores
        // Alt-combos — accelerators, never typing prefixes). The handler
        // self-guards: disabled buttons mean the card is resolved or
        // expired; a detached card unregisters itself. One decision per
        // press — auto-repeat must never re-post.
        const onKeyDown = (event) => {
            if (!documentElement.isConnected) {
                document.removeEventListener('keydown', onKeyDown, true);
                return;
            }
            const first = documentElement.querySelector('.consent-button');
            if (!event.altKey || event.ctrlKey || event.metaKey) return;
            if (event.repeat || !first || first.disabled) return;
            const decision = keyBindings[event.key.toLowerCase()];
            if (!decision) return;
            event.preventDefault();
            event.stopPropagation();
            this.resolveConsent(
                documentElement, content, decision, decisionEls[decision]
            );
        };
        document.addEventListener('keydown', onKeyDown, true);
        documentElement.consentKeyHandler = onKeyDown;

        if (content.note) {
            const note = document.createElement('div');
            note.className = 'consent-note';
            note.textContent = content.note;
            card.appendChild(note);
        }

        const status = document.createElement('div');
        status.className = 'consent-status';
        card.appendChild(status);

        const contentArea = document.createElement('div');
        contentArea.className = 'document-content consent-content';
        contentArea.appendChild(card);
        documentElement.appendChild(contentArea);

        // The offer is never silently auto-closed (#26 P2): on expiry it
        // stays visible but visibly dead. The assistant can still close
        // it conversationally (consent_closed) after this.
        const ttlMs = (content.ttl || 600) * 1000;
        documentElement.dataset.expiryTimer = String(setTimeout(() => {
            this.updateConsentCard(content.decision_id, 'expired');
        }, ttlMs));
    }

    /**
     * Resolve a pending consent card (#26 P2). One decision, one
     * emission: freeze the card synchronously (set-state-before-click —
     * a fast complementary event must never land in the gap), stop the
     * expiry timer, and emit to com-ring, which owns the POST. Shared
     * by the button click and the Alt+<letter> accelerator; the keyboard
     * listener stays registered but self-guards on the frozen buttons.
     */
    resolveConsent(documentElement, content, decision, buttonEl) {
        this.setConsentButtonsEnabled(documentElement, false);
        // The chosen answer stays legible under the freeze: a yellow ring
        // marks what the user's hand decided (tap or Alt-key) while the
        // unchosen options fade further. The buttons row keeps no other
        // record — the conversation's record is the exchange.
        const buttonsRow = documentElement.querySelector('.consent-buttons');
        if (buttonsRow) {
            buttonsRow.classList.add('resolved');
        }
        if (buttonEl) {
            buttonEl.classList.add('consent-chosen');
        }
        if (documentElement.dataset.expiryTimer) {
            clearTimeout(Number(documentElement.dataset.expiryTimer));
            delete documentElement.dataset.expiryTimer;
        }
        this.emitEvent('consent-decision', {
            decisionId: content.decision_id,
            token: content.token,
            decision,
        });
    }

    /**
     * Dissolve a consent card (#26 P2 conversational close): the model
     * proposed closing it and the framework agreed. Soft fade, then
     * gone — no residue; the conversation's record is the exchange.
     */
    removeConsentCard(decisionId) {
        const el = this.container.querySelector(
            `.document-item[data-decision-id="${decisionId}"]`
        );
        if (!el) return;
        if (el.dataset.expiryTimer) {
            clearTimeout(Number(el.dataset.expiryTimer));
            delete el.dataset.expiryTimer;
        }
        if (el.consentKeyHandler) {
            document.removeEventListener(
                'keydown', el.consentKeyHandler, true
            );
            delete el.consentKeyHandler;
        }
        el.classList.add('consent-closing');
        setTimeout(() => {
            el.remove();
            if (!this.container.firstElementChild) {
                this.emitEvent('empty');
            }
        }, 400);
    }

    /**
     * Escape-dismissal of a pending consent offer (#26): the user's
     * hand, like the tap — the card dissolves and the offer is handed
     * to com-ring for the server-side consume (a dismissed offer is a
     * dead offer; it can never be honored afterwards). Only a still-
     * pending card (live buttons) qualifies — resolved ones have
     * nothing to dismiss. Returns true when a card was dismissed.
     */
    /**
     * Sweep resolved consent-card remnants (#26 P2): after the user
     * sends a follow-up message, any card that is no longer a live
     * offer (answered, Esc-dismissed or TTL-dead — buttons disabled)
     * dissolves with the same soft fade as the conversational close.
     * A pending card is NEVER swept: the never-silently-auto-closed
     * rule protects live offers, not receipts.
     */
    sweepResolvedConsentCards() {
        if (!this.container) return;
        const items = this.container.querySelectorAll(
            '.document-item[data-decision-id]'
        );
        items.forEach((el) => {
            const first = el.querySelector('.consent-button');
            // Disabled buttons = the card is resolved or visibly dead.
            // A missing buttons row (never rendered) also sweeps.
            if (first && !first.disabled) return;
            this.removeConsentCard(el.dataset.decisionId);
        });
    }

    dismissPendingConsent() {
        const items = this.container.querySelectorAll(
            '.document-item[data-decision-id]'
        );
        // Newest was appended last and is drawn on top (the stacking
        // grid) — dismiss that one.
        for (let i = items.length - 1; i >= 0; i--) {
            const el = items[i];
            const first = el.querySelector('.consent-button');
            if (!first || first.disabled) continue;
            this.removeConsentCard(el.dataset.decisionId);
            this.emitEvent('consent-dismissed', {
                decisionId: el.dataset.decisionId,
                token: el.consentToken,
            });
            return true;
        }
        return false;
    }

    setConsentButtonsEnabled(documentElement, enabled) {
        documentElement.querySelectorAll('.consent-button').forEach((b) => {
            b.disabled = !enabled;
        });
    }

    /**
     * Update a pending consent card's status line (#26 P2). Unknown or
     * already-resolved decision ids are ignored: only the pending card
     * reacts.
     */
    updateConsentCard(decisionId, status) {
        const el = this.container.querySelector(
            `.document-item[data-decision-id="${decisionId}"]`
        );
        if (!el) return;
        const statusEl = el.querySelector('.consent-status');
        if (!statusEl) return;
        const messages = {
            started: 'Working on it — I\'ll report back here when it\'s done.',
            done: 'Done.',
            denied: 'Skipped — nothing ran.',
            expired: 'This offer expired — just ask me again.',
        };
        if (!messages[status]) {
            // Unknown/pending status: leave the status line untouched but
            // re-arm the buttons so the decision can be re-taken — which
            // also means unmarking the previous choice, if any.
            const buttonsRow = el.querySelector('.consent-buttons');
            if (buttonsRow) {
                buttonsRow.classList.remove('resolved');
                buttonsRow.querySelectorAll('.consent-chosen').forEach(
                    (b) => b.classList.remove('consent-chosen')
                );
            }
            this.setConsentButtonsEnabled(el, true);
            return;
        }
        statusEl.textContent = messages[status];
        statusEl.classList.add('visible');
        if (status === 'expired' || status === 'denied') {
            this.setConsentButtonsEnabled(el, false);
        }
    }

    /**
     * File browser listing (docs/architecture/polaris-windowing-model.md).
     * Framework-rendered mechanical surface — the consent-card pattern
     * applied to browsing: the payload is backend-composed, names,
     * sizes, dates and counts are facts the skill computed and this
     * renderer never recomputes. Row activation emits 'file-pick';
     * com-ring owns the action (mechanical navigation; terminal picks
     * stage into the composer). TextContent only throughout,
     * consent-card visual grammar.
     */
    renderFileBrowser(documentElement, data) {
        const card = document.createElement('div');
        card.className = 'filebrowser-card';

        // Static header (filter, pick chip, facts line) + scrollable
        // listing body — website sticky-header approach: the controls
        // never scroll away, only the listing does.
        const header = document.createElement('div');
        header.className = 'filebrowser-header';
        card.appendChild(header);

        const body = document.createElement('div');
        body.className = 'filebrowser-body';
        card.appendChild(body);

        // Fuzzy filter (slice 2) first — the surface's keyboard anchor:
        // typing narrows, arrows pick, Enter activates, Escape clears.
        this._fbRows = [];
        this._fbSelected = -1;

        // Native search input: Chromium renders a built-in clear (×)
        // whenever the field holds text — no custom button needed. The
        // top filter owns the DIRECTORY tier (entry dirs + the deep
        // index) — without subdirectories it has nothing to narrow
        // (files belong to the bottom-right file filter), so it
        // disables itself.
        const filter = document.createElement('input');
        filter.type = 'search';
        filter.className = 'filebrowser-filter';
        filter.placeholder = 'Directory Filter (fuzzy) · Ctrl+D';
        filter.spellcheck = false;
        filter.autocomplete = 'off';
        header.appendChild(filter);
        const hasSubdirs = Array.isArray(data.subdirs)
            && data.subdirs.length > 0;
        if (!hasSubdirs) {
            filter.disabled = true;
            filter.placeholder = 'No subdirectories';
        }

        // Current-directory pick chip, right below the filter: the
        // explicit "select where I am" action (click, or Shift+Enter
        // from the filter). Browsing never touches the composer — only
        // a terminal action (this chip or a file row) does; Escape
        // simply cancels: nothing was ever staged there.
        const cwdChip = document.createElement('button');
        cwdChip.type = 'button';
        cwdChip.className = 'filebrowser-cwd';
        cwdChip.tabIndex = -1;
        cwdChip.title = 'Select this directory';
        const cwdPath = document.createElement('span');
        cwdPath.className = 'filebrowser-cwd-path';
        cwdPath.textContent = data.cwd || '/';
        cwdChip.appendChild(cwdPath);
        const cwdHint = document.createElement('span');
        cwdHint.className = 'filebrowser-cwd-hint';
        cwdHint.textContent = 'Pick this directory: Click · Shift+Enter';
        cwdChip.appendChild(cwdHint);
        cwdChip.addEventListener('click', () => {
            this.emitEvent('cwd-pick', { path: data.cwd });
        });
        header.appendChild(cwdChip);

        // Mechanical facts line (framework-computed in the payload):
        // never silent about truncation, never a guess. The home hop
        // sits beside the count: quiet, like the '..' parent row — the
        // payload's framework-computed 'home' fact decides visibility
        // (no hop when already there); navigation reuses the directory
        // pick path (expanduser-resolved mechanically by the skill).
        const meta = document.createElement('div');
        meta.className = 'filebrowser-meta';
        const shown = data.entries ? data.entries.length : 0;
        const total = (typeof data.total_entries === 'number')
            ? data.total_entries : shown;
        const metaText = document.createElement('span');
        metaText.className = 'filebrowser-meta-count';
        metaText.textContent = (data.truncated && total > shown)
            ? `${shown} of ${total} items`
            : `${total} item${total === 1 ? '' : 's'}`;
        meta.appendChild(metaText);
        if (data.home && data.cwd && data.cwd !== data.home) {
            // Dot separator — the same mechanical composition the
            // shortcut hints use ('Click · Shift+Enter').
            const sep = document.createElement('span');
            sep.className = 'filebrowser-meta-sep';
            sep.textContent = '·';
            meta.appendChild(sep);
            const homeBtn = document.createElement('button');
            homeBtn.type = 'button';
            homeBtn.className = 'filebrowser-home';
            homeBtn.tabIndex = -1;
            homeBtn.title = 'Go to home directory';
            homeBtn.textContent = '⌂ home';
            homeBtn.addEventListener('click', () => {
                this.emitEvent('file-pick', {
                    path: data.home,
                    is_dir: true,
                });
            });
            meta.appendChild(homeBtn);
        }
        header.appendChild(meta);

        const list = document.createElement('div');
        list.className = 'filebrowser-list';

        const emptyEl = document.createElement('div');
        emptyEl.className = 'filebrowser-empty';
        emptyEl.textContent = 'No matches';
        emptyEl.style.display = 'none';

        const addRow = (label, path, isDir, metaText, isParent, opts) => {
            const row = document.createElement('button');
            row.type = 'button';
            row.className = 'filebrowser-row'
                + (isDir ? ' is-dir' : '')
                + (opts && opts.deep ? ' is-deep' : '');
            if (isParent) {
                row.classList.add('filebrowser-parent');
            }
            // Tab keeps its structural meaning (surface switching);
            // rows are reached through the filter's arrow navigation.
            row.tabIndex = -1;
            const nameEl = document.createElement('span');
            nameEl.className = 'filebrowser-name';
            nameEl.textContent = label;
            row.appendChild(nameEl);
            if (metaText) {
                const metaEl = document.createElement('span');
                metaEl.className = 'filebrowser-row-meta';
                metaEl.textContent = metaText;
                row.appendChild(metaEl);
            }
            const detail = { path, is_dir: isDir };
            if (isParent) {
                detail.is_parent = true;
            }
            row.addEventListener('click', () => {
                this.emitEvent('file-pick', detail);
            });
            list.appendChild(row);
            // The parent hop participates in keyboard navigation too;
            // fuzzy filtering matches on its label ('..'). Deep-match
            // rows (directory index) match on their relative path.
            this._fbRows.push({
                row,
                detail,
                name: (opts && opts.matchText) || (isParent ? '..' : label),
                deep: !!(opts && opts.deep),
                kind: (opts && opts.deep)
                    ? 'deep'
                    : (isParent ? 'parent' : (isDir ? 'dir' : 'file')),
            });
        };

        if (data.parent) {
            addRow('↑ ..', data.parent, true, '', true);
        }
        for (const entry of data.entries || []) {
            addRow(
                entry.name + (entry.is_dir ? '/' : ''),
                entry.path,
                entry.is_dir,
                this.formatFileBrowserMeta(entry),
                false
            );
        }

        // Deep-match section (directory index shipped in the payload):
        // hidden until the filter query matches beyond the current
        // listing — the quick way to descend whole branches without
        // walking them level by level.
        this._fbDeepHeader = null;
        if (Array.isArray(data.subdirs) && data.subdirs.length) {
            const deepHeader = document.createElement('div');
            deepHeader.className = 'filebrowser-deep-header';
            deepHeader.textContent = 'Deeper matches';
            deepHeader.style.display = 'none';
            list.appendChild(deepHeader);
            this._fbDeepHeader = deepHeader;
            for (const rel of data.subdirs) {
                addRow(
                    rel + '/',
                    `${data.cwd}/${rel}`,
                    true,
                    '',
                    false,
                    { deep: true, matchText: rel }
                );
            }
        }

        body.appendChild(list);
        body.appendChild(emptyEl);

        // Bottom-right file filter (collapsed until focused or used): a
        // small utility affordance that owns the FILE tier — when it
        // holds text the listing collapses to the matching files.
        const fileFilter = document.createElement('input');
        fileFilter.type = 'search';
        fileFilter.className = 'filebrowser-file-filter collapsed';
        fileFilter.placeholder = 'Files Filter · Ctrl+F';
        fileFilter.spellcheck = false;
        fileFilter.autocomplete = 'off';
        fileFilter.title = 'Fuzzy-filter Files';
        const updateFileCollapsed = () => {
            // Shadow-DOM gotcha (the AGENTS.md renderer rules): document
            // .activeElement is the HOST, not the focused input — ask
            // this shadow root for the real one, or expand-on-focus
            // never fires.
            const focused = this.shadowRoot.activeElement === fileFilter;
            fileFilter.classList.toggle(
                'collapsed',
                !fileFilter.value && !focused
            );
        };
        fileFilter.addEventListener('focus', updateFileCollapsed);
        fileFilter.addEventListener('blur', updateFileCollapsed);
        fileFilter.addEventListener('input', () => {
            updateFileCollapsed();
            refilter();
        });
        fileFilter.addEventListener('keydown', (e) => {
            if (e.key === 'ArrowDown') {
                e.preventDefault();
                this.moveFileBrowserSelection(1);
            } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                this.moveFileBrowserSelection(-1);
            } else if (e.key === 'Enter') {
                e.preventDefault();
                this.activateFileBrowserRow();
            }
            // Escape: surface-wide handling (clearBrowserFilters).
        });
        card.appendChild(fileFilter);

        const refilter = () => {
            this.applyFileBrowserFilter(filter.value, fileFilter.value, emptyEl);
        };
        // Surface-level Escape (com-ring → clearBrowserFilters) needs to
        // re-run the two-tier filter after clearing.
        this._fbRefilter = refilter;
        filter.addEventListener('input', refilter);
        filter.addEventListener('keydown', (e) => {
            if (e.key === 'ArrowDown') {
                e.preventDefault();
                this.moveFileBrowserSelection(1);
            } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                this.moveFileBrowserSelection(-1);
            } else if (e.key === 'Enter' && e.shiftKey) {
                // Pick where I am: the chip's keyboard twin (an
                // in-surface accelerator — never a typing prefix).
                e.preventDefault();
                this.emitEvent('cwd-pick', { path: data.cwd });
            } else if (e.key === 'Enter') {
                e.preventDefault();
                this.activateFileBrowserRow();
            }
            // Escape is handled surface-wide (see clearBrowserFilters):
            // with either filter holding text, the first Esc clears them
            // (the cancel (×) equivalence) and the view stays open; with
            // both empty, Esc falls through and the view closes.
        });

        if (data.notes && data.notes.length) {
            const note = document.createElement('div');
            note.className = 'filebrowser-note';
            note.textContent = data.notes.join(' ');
            body.appendChild(note);
        }

        const contentArea = document.createElement('div');
        contentArea.className = 'document-content filebrowser-content';
        contentArea.appendChild(card);
        documentElement.appendChild(contentArea);

        // Initial selection (first visible row) + focus, after the
        // surface is attached. Re-invocations refocus too, so a
        // browse→type→Enter→browse flow never drops the keyboard.
        refilter();
        requestAnimationFrame(() => {
            filter.focus();
            // [FilterTrace] debugging the focus handoff (AINARA_LOG_ELECTRON=1):
            // if the composer hijacks keystrokes, this line tells whether
            // DOM focus actually reached the filter.
            console.log('[FilterTrace] focus requested; document.activeElement=',
                document.activeElement?.tagName,
                'inner=', document.activeElement?.shadowRoot?.activeElement?.tagName);
        });
    }

    applyFileBrowserFilter(dirQuery, fileQuery, emptyEl) {
        const dq = (dirQuery || '').trim().toLowerCase();
        const fq = (fileQuery || '').trim().toLowerCase();
        // Tier ownership: the top filter owns DIRECTORY rows (entry dirs
        // + the deep index); the bottom-right filter owns FILES — when
        // it holds text the listing collapses to the matching files.
        // '..' stays visible unless a file query is active.
        const fileMode = fq.length > 0;
        const scored = this._fbRows.map((r, idx) => {
            let score = -1;
            const name = r.name.toLowerCase();
            if (r.kind === 'deep') {
                if (dq) {
                    score = this._fuzzyScore(dq, name);
                    if (score >= 0) {
                        // Rank sharpening: a basename that matches the
                        // query is what the user is looking for (typing
                        // 'ainara' means the folder 'ainara', wherever
                        // it lives) — full-path matches rank below it.
                        const base = name.split('/').pop();
                        if (base === dq) {
                            score += 6;
                        } else if (base.startsWith(dq)) {
                            score += 4;
                        } else if (base.includes(dq)) {
                            score += 2;
                        }
                    }
                }
            } else if (r.kind === 'parent') {
                score = fileMode ? -1 : 0;
            } else if (r.kind === 'dir') {
                // File mode collapses the listing to matching files:
                // directories (potentially many, all irrelevant to the
                // file search) only add noise.
                score = fileMode ? -1 : (dq ? this._fuzzyScore(dq, name) : 0);
            } else { // file
                if (fileMode) {
                    score = this._fuzzyScore(fq, name);
                    if (score >= 0 && dq) {
                        score = this._fuzzyScore(dq, name) >= 0
                            ? score : -1;
                    }
                } else {
                    score = dq ? this._fuzzyScore(dq, name) : 0;
                }
            }
            return { idx, kind: r.kind, score };
        });
        const deep = scored
            .filter((s) => s.kind === 'deep' && s.score >= 0)
            .sort((a, b) => b.score - a.score);
        // Branch dedup: a directory and ALL its descendants match a
        // query that matches the ancestor (they contain the path), so
        // unpruned, one branch floods the capped section and crowds out
        // other locations. Keep the best representative per branch —
        // descendants stay reachable by descending into it (one Enter).
        const keptPaths = [];
        const deepRanked = [];
        for (const s of deep) {
            const path = this._fbRows[s.idx].name;
            if (keptPaths.some((p) => path.startsWith(p + '/'))) {
                continue;
            }
            deepRanked.push(s);
            keptPaths.push(path);
            if (deepRanked.length >= 8) {
                break;
            }
        }
        const deepKeep = new Set(deepRanked.map((s) => s.idx));
        let visible = 0;
        let firstVisible = -1;
        scored.forEach((s) => {
            const match = s.kind === 'deep'
                ? deepKeep.has(s.idx)
                : s.score >= 0;
            this._fbRows[s.idx].row.style.display = match ? '' : 'none';
            if (match) {
                visible++;
                if (firstVisible < 0) {
                    firstVisible = s.idx;
                }
            }
        });
        if (this._fbDeepHeader) {
            this._fbDeepHeader.style.display =
                deepRanked.length && !fileMode ? '' : 'none';
            // Display deep rows in rank order, not walk order: the best
            // match (typically the basename hit) leads.
            for (const s of deepRanked) {
                this._fbDeepHeader.parentNode.appendChild(
                    this._fbRows[s.idx].row
                );
            }
        }
        emptyEl.style.display = visible ? 'none' : 'block';
        // The selection lands on the first row in DISPLAY order: the
        // first matching entry, or the top-ranked deep match.
        this.selectFileBrowserRow(firstVisible);
    }

    /**
     * Two-staged Escape, surface-level (file browser): while either
     * filter holds text, the first Esc clears them — the cancel (×)
     * equivalence, so the view never closes while a search is active;
     * with both empty, Esc falls through and the view closes as usual.
     * Works regardless of which element holds focus. Returns true when
     * text was cleared (com-ring keeps the view up).
     */
    clearBrowserFilters() {
        const browserItem = this.container?.querySelector(
            '.document-item[data-format="filebrowser"]'
        );
        if (!browserItem) {
            return false;
        }
        let cleared = false;
        const filter = browserItem.querySelector('.filebrowser-filter');
        if (filter && !filter.disabled && filter.value) {
            filter.value = '';
            cleared = true;
        }
        const fileFilter = browserItem.querySelector(
            '.filebrowser-file-filter'
        );
        if (fileFilter && fileFilter.value) {
            fileFilter.value = '';
            cleared = true;
        }
        if (cleared) {
            this._fbRefilter?.();
        }
        return cleared;
    }

    // fzf-lite subsequence scorer: consecutive and word-boundary
    // bonuses, capped gap penalty, brevity bonus. Presentational only —
    // it ranks names the user already received, nothing more.
    //
    // Anchored pass: a single leftmost-greedy alignment lets an
    // incidental early character wreck the score (the 'a' in 'lab'
    // consumes the query's 'a' before the real 'ainara' segment of
    // 'lab/src/ainara'). Anchoring at each boundary occurrence of the
    // first character and keeping the best fixes the alignment; the
    // anchor budget keeps the cost bounded.
    _fuzzyScore(query, text) {
        if (!query) {
            return 0;
        }
        let best = -1;
        let idx = text.indexOf(query[0]);
        let anchors = 0;
        while (idx >= 0 && anchors < 8) {
            const s = this._scoreAnchored(query, text, idx);
            if (s > best) {
                best = s;
            }
            idx = text.indexOf(query[0], idx + 1);
            anchors++;
        }
        if (best < 0) {
            return -1;
        }
        // Any non-negative value is a match; only the -1 sentinel means
        // no match. Sparse matches can legitimately score negative, so
        // clamp — ranking among true matches still holds.
        return Math.max(best, 0);
    }

    _scoreAnchored(query, text, start) {
        let score = 0;
        let ti = start;
        let prev = start - 1;
        for (const qc of query) {
            const idx = text.indexOf(qc, ti);
            if (idx < 0) {
                return -1;
            }
            // Consecutive runs dominate: a match scattered across a
            // long multi-segment path (cheap boundary hits + capped
            // gaps) must never outrank a tight, run-based match.
            if (prev === idx - 1) {
                score += 10;
            } else if (
                idx === 0 || /[^a-z0-9]/.test(text.charAt(idx - 1))
            ) {
                score += 4;
            } else {
                score += 1;
            }
            score -= Math.min(idx - ti, 30);
            prev = idx;
            ti = idx + 1;
        }
        score -= Math.floor((text.length - query.length) / 8);
        return score;
    }

    selectFileBrowserRow(idx) {
        if (this._fbSelected >= 0 && this._fbRows[this._fbSelected]) {
            this._fbRows[this._fbSelected].row.classList.remove(
                'filebrowser-selected'
            );
        }
        this._fbSelected = idx;
        if (idx >= 0 && this._fbRows[idx]) {
            const row = this._fbRows[idx].row;
            row.classList.add('filebrowser-selected');
            row.scrollIntoView({ block: 'nearest' });
        }
    }

    moveFileBrowserSelection(delta) {
        const visible = this._fbRows
            .map((r, i) => (r.row.style.display !== 'none' ? i : -1))
            .filter((i) => i >= 0);
        if (!visible.length) {
            return;
        }
        // Follow DISPLAY order: deep rows are shown ranked, not in
        // registration (walk) order.
        visible.sort((a, b) => {
            const pos = this._fbRows[a].row.compareDocumentPosition(
                this._fbRows[b].row
            );
            return pos & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1;
        });
        const pos = visible.indexOf(this._fbSelected);
        const next = pos < 0
            ? 0
            : Math.min(Math.max(pos + delta, 0), visible.length - 1);
        this.selectFileBrowserRow(visible[next]);
    }

    activateFileBrowserRow() {
        let idx = this._fbSelected;
        if (idx < 0 || !this._fbRows[idx]
            || this._fbRows[idx].row.style.display === 'none') {
            // Fall back to the first visible row.
            idx = this._fbRows.findIndex(
                (r) => r.row.style.display !== 'none'
            );
        }
        const r = this._fbRows[idx];
        if (r) {
            this.emitEvent('file-pick', r.detail);
        }
    }

    /**
     * Mirror the main-process pin state (#19 follow-up). Window-level
     * property: every document item's pin button reflects it.
     */
    setPinned(pinned) {
        this.documentPinned = !!pinned;
        this.container?.querySelectorAll('.pin-button').forEach((b) => {
            b.classList.toggle('pinned', this.documentPinned);
        });
    }

    formatFileBrowserMeta(entry) {
        const parts = [];
        if (entry.is_dir) {
            if (typeof entry.n_children === 'number') {
                parts.push(entry.n_children
                    + (entry.n_children === 1 ? ' item' : ' items'));
            }
        } else if (typeof entry.size === 'number') {
            parts.push(this.formatBytes(entry.size));
        }
        if (entry.mtime) {
            const d = new Date(entry.mtime);
            if (!isNaN(d.getTime())) {
                parts.push(d.toLocaleDateString(undefined, {
                    year: 'numeric', month: 'short', day: 'numeric',
                }));
            }
        }
        return parts.join(' · ');
    }

    formatBytes(bytes) {
        if (!Number.isFinite(bytes) || bytes < 0) {
            return '';
        }
        if (bytes < 1024) {
            return `${bytes} B`;
        }
        const units = ['KB', 'MB', 'GB', 'TB', 'PB'];
        let value = bytes / 1024;
        let i = 0;
        while (value >= 1024 && i < units.length - 1) {
            value /= 1024;
            i++;
        }
        return `${value.toFixed(value >= 10 || i === 0 ? 0 : 1)} ${units[i]}`;
    }

    addDocument(content, format = 'text', title, scrollBottom = true) {
        // File browser re-invocations (instance_key 'filebrowser')
        // update the single live listing in place instead of stacking a
        // new item — the surface is a view of one location, not a log.
        let reuseElement = null;
        if (format === 'filebrowser') {
            reuseElement = this.container.querySelector(
                '.document-item[data-format="filebrowser"]'
            );
            if (reuseElement) {
                reuseElement.querySelectorAll(
                    '.document-header, .document-content'
                ).forEach((el) => el.remove());
            }
        }
        const documentElement = reuseElement || document.createElement('div');
        documentElement.className = 'document-item';
        documentElement.dataset.format = format;
        if (format === 'nexus' && content.panelId) {
            // Panel identity computed backend-side (#30) — the frontend
            // never re-derives it from the component path
            documentElement.dataset.panelId = content.panelId;
        }

        // Create header for all items
        const header = document.createElement('div');
        header.className = 'document-header';

        const docInfo = document.createElement('div');
        docInfo.className = 'doc-info';

        const titleElement = document.createElement('span');
        titleElement.className = 'doc-title';
        titleElement.textContent = title || (format.charAt(0).toUpperCase() + format.slice(1));
        titleElement.title = titleElement.textContent
        docInfo.appendChild(titleElement);

        const controls = document.createElement('div');
        controls.className = 'doc-controls';

        if (format === 'chat-history') {

            // Add Search Control
            const searchContainer = document.createElement('div');
            searchContainer.className = 'search-container';

            const searchInput = document.createElement('input');
            const tipInfo = document.createElement('div');
            tipInfo.className = 'tipInfo';
            tipInfo.title = "Use ~ as prefix for vectorial (concepts based) search.\nMore keyboard shortcuts:\n- Control+Left: Go to the previous day.\n- Control+Right: Go to the next day.\n- Control+Up: Go to text top.\n- Control+Down: Go to text bottom.";
            searchInput.className = 'search-input';
            searchInput.placeholder = 'Search history (Ctrl+f)';
            searchInput.addEventListener('keydown', (e) => {
                if (e.key === 'Enter') {
                    this.emitEvent('search-requested', { query: e.target.value });
                }
                if (e.key === 'Escape') {
                    this.blur();
                }
            });
            // Prevent keydown propagation to avoid triggering global shortcuts
            searchInput.addEventListener('keydown', (e) => e.stopPropagation());

            const searchPopup = document.createElement('div');
            searchPopup.className = 'search-results-popup';
            this.searchPopup = searchPopup;

            searchContainer.appendChild(searchInput);
            searchContainer.appendChild(tipInfo);
            searchContainer.appendChild(searchPopup);
            controls.appendChild(searchContainer);
            // prevent automatic focus on input element
            document.activeElement.blur();

            // Close popup when clicking outside
            document.addEventListener('click', (e) => {
                const path = e.composedPath();
                if (!path.includes(searchContainer)) {
                    searchPopup.classList.remove('visible');
                }
            });

            // History navigation shortcuts (Ctrl+F, Ctrl+Left/Right,
            // Ctrl+Up/Down) are registered ONCE in connectedCallback —
            // never per item: the document-level listener used to be
            // stacked on every history re-open and fired once per
            // duplicate. That singleton registration also owns the
            // in-surface-editable guard (typing in the embedded composer
            // must keep the caret semantics of Ctrl+Left/Right).


            // // Add scroll to top button
            // const scrollTopButton = document.createElement('button');
            // scrollTopButton.className = 'nav-button scroll-top';
            // scrollTopButton.innerHTML = '▲';
            // scrollTopButton.title = 'Scroll to Top';
            // scrollTopButton.addEventListener('click', () => {
            //     const contentArea = documentElement.querySelector('.document-content');
            //     contentArea?.scrollTo({ top: 0, behavior: 'auto' });
            // });
            // controls.appendChild(scrollTopButton);

            // // Add scroll to bottom button
            // const scrollBottomButton = document.createElement('button');
            // scrollBottomButton.className = 'nav-button scroll-bottom';
            // scrollBottomButton.innerHTML = '▼';
            // scrollBottomButton.title = 'Scroll to Bottom';
            // scrollBottomButton.addEventListener('click', () => {
            //     const contentArea = documentElement.querySelector('.document-content');
            //     contentArea.scrollTo({ top: contentArea.scrollHeight, behavior: 'auto' });
            // });
            // controls.appendChild(scrollBottomButton);
        }

        if (format !== 'nexus' && format !== 'consent') {
            const formatBadge = document.createElement('span');
            formatBadge.className = 'format-badge';
            formatBadge.textContent = format;
            docInfo.appendChild(formatBadge);

            if (format === 'chat-history') {
                const datePicker = document.createElement('span');
                datePicker.className = 'date-picker-trigger';

                const dateIcon = document.createElement('span');
                dateIcon.textContent = '📅 ';

                const dateText = document.createElement('span');
                dateText.className = 'date-picker-text';

                const pikaContainer = document.createElement('div');
                pikaContainer.className = 'pika-container-wrapper';

                const pikaField = document.createElement('input');
                pikaField.type = 'hidden';

                datePicker.appendChild(dateIcon);
                datePicker.appendChild(dateText);
                datePicker.appendChild(pikaContainer);
                datePicker.appendChild(pikaField);

                // Prev button (left of date picker)
                const prevButton = document.createElement('button');
                prevButton.className = 'nav-button prev';
                prevButton.innerHTML = `
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                    <polyline points="15 18 9 12 15 6"></polyline>
                  </svg>
                `;
                prevButton.title = 'Previous Day';
                prevButton.addEventListener('click', (e) => {
                    e.stopPropagation();
                    this.emitEvent('history-prev-clicked');
                });
                docInfo.appendChild(prevButton);

                docInfo.appendChild(datePicker);

                // Next button (right of date picker)
                const nextButton = document.createElement('button');
                nextButton.className = 'nav-button next';
                nextButton.innerHTML = `
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                    <polyline points="9 18 15 12 9 6"></polyline>
                  </svg>
                `;
                nextButton.title = 'Next Day';
                nextButton.addEventListener('click', (e) => {
                    e.stopPropagation();
                    this.emitEvent('history-next-clicked');
                });
                docInfo.appendChild(nextButton);

                // Add "Return to Today" button (hidden by default, next to nav cluster)
                const todayButton = document.createElement('button');
                todayButton.className = 'nav-button today-button';
                todayButton.textContent = 'Today';
                todayButton.title = 'Return to Current Day';
                todayButton.style.display = 'none';
                todayButton.addEventListener('click', () => this.emitEvent('history-today-clicked'));
                docInfo.appendChild(todayButton);

                // Destroy previous Pikaday instance if any
                if (this.pikadayInstance) {
                    this.pikadayInstance.destroy();
                    this.pikadayInstance = null;
                }

                // Initialize Pikaday date picker
                console.log('Pikaday: Initializing instance, container:', pikaContainer);
                this.pikadayInstance = new Pikaday({
                    field: pikaField,
                    container: pikaContainer,
                    bound: false,
                    maxDate: new Date(),
                    defaultDate: new Date(),
                    keyboardInput: false,
                    setDefaultDate: true,
                    onSelect: (date) => {
                        const year = date.getFullYear();
                        const month = String(date.getMonth() + 1).padStart(2, '0');
                        const day = String(date.getDate()).padStart(2, '0');
                        const dateStr = `${year}-${month}-${day}`;
                        this.emitEvent('history-date-picked', { date: dateStr });
                        pikaContainer.classList.remove('visible');
                    }
                });
                console.log('Pikaday: Instance created:', this.pikadayInstance);
                console.log('Pikaday: Container children after init:', pikaContainer.children.length, pikaContainer.innerHTML.substring(0, 200));

                // Toggle calendar on trigger click
                datePicker.addEventListener('click', (e) => {
                    e.stopPropagation();
                    const wasVisible = pikaContainer.classList.contains('visible');
                    pikaContainer.classList.toggle('visible');
                    console.log('Pikaday: Toggle clicked, was visible:', wasVisible, 'now visible:', pikaContainer.classList.contains('visible'));
                    console.log('Pikaday: Container display:', window.getComputedStyle(pikaContainer).display);
                    console.log('Pikaday: Container dimensions:', pikaContainer.offsetWidth, 'x', pikaContainer.offsetHeight);
                    console.log('Pikaday: .pika-single element:', pikaContainer.querySelector('.pika-single'));
                });

                // Close calendar when clicking outside
                document.addEventListener('click', (e) => {
                    const path = e.composedPath();
                    if (!path.includes(datePicker)) {
                        pikaContainer.classList.remove('visible');
                    }
                });
            }

            const copyButton = document.createElement('button');
            copyButton.className = 'copy-button';
            copyButton.textContent = 'Copy';
            let text = content;
            copyButton.addEventListener('click', () => {
                this.copyToClipboard(text);
                copyButton.textContent = 'Done!';
                setTimeout(() => (copyButton.textContent = 'Copy'), 1200);
            });
            controls.appendChild(copyButton);
        }

        const helpElement = document.createElement('span');
        helpElement.textContent = " | Press Escape to exit document view — Pin button to make it persistent";
        helpElement.title = helpElement.textContent;
        helpElement.className = 'help-element';
        docInfo.appendChild(helpElement);


        // Pin button (#19 follow-up): a window/mode-level property
        // surfaced next to the close button on every document item —
        // all instances mirror the same main-process state. Pinned, the
        // surface keeps the old yield-on-blur persistence (stays up on
        // focus loss, e.g. comparing against another app); unpinned, it
        // hides on blur like the ring and the view reverts to ring
        // mode. Tab/Escape back to ring always drops the pin.
        const pinButton = document.createElement('button');
        pinButton.className = 'pin-button'
            + (this.documentPinned ? ' pinned' : '');
        pinButton.innerHTML = `
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M12 17v5"></path>
            <path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16h14v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V6h1a2 2 0 0 0 0-4H8a2 2 0 0 0 0 4h1z"></path>
          </svg>
        `;
        pinButton.title = 'Pin — keep this view up when focus moves away';
        pinButton.addEventListener('click', () => {
            this.setPinned(!this.documentPinned);
            this.emitEvent('pin-toggled', { pinned: this.documentPinned });
        });
        controls.appendChild(pinButton);

        const closeButton = document.createElement('button');
        closeButton.className = 'close-button';
        closeButton.innerHTML = '&times;';
        closeButton.title = 'Close';
        closeButton.addEventListener('click', () => {
            const iframe = documentElement.querySelector('iframe');
            if (iframe) {
                iframe.src = 'about:blank';
            }
            documentElement.remove();

            // If container is now empty, notify parent to switch back to ring view
            if (!this.container.firstElementChild) {
                this.emitEvent('empty');
            }
        });
        controls.appendChild(closeButton);

        header.appendChild(docInfo);
        header.appendChild(controls);
        documentElement.appendChild(header);

        if (format === 'filebrowser') {
            this.renderFileBrowser(documentElement, content);
            this.container.appendChild(documentElement);
            return;
        }

        if (format === 'consent') {
            // Consent card (#26 P2): the framework-rendered decision
            // surface for the offload spend axis. Strictly presentational:
            // the numbers come framework-computed in the signal payload
            // (never model-stated) and the click decision is delegated to
            // com-ring via 'consent-decision' — this component never
            // performs the POST itself. textContent only throughout: the
            // provider identifier derives from configuration, but the
            // card is rendered inside a document stream.
            this.renderConsentCard(documentElement, content);
            this.container.appendChild(documentElement);
            return;
        }

        if (format === 'nexus') {
            // Create iframe for nexus content
            const iframe = document.createElement('iframe');
            iframe.className = 'nexus-frame';
            iframe.sandbox = 'allow-scripts allow-same-origin allow-forms';

            // Post data on load
            iframe.onload = () => {
                if (iframe.contentWindow) {
                    const dataToSend = content.data.result || content.data;
                    iframe.contentWindow.postMessage(dataToSend, '*');
                }
            };

            iframe.src = content.url;
            documentElement.appendChild(iframe);
        } else {
            // Create content area
            const contentArea = document.createElement('div');
            contentArea.className = 'document-content';
            contentArea.tabIndex = 0;

            if (format === "chat-history" || format === "help") {
                contentArea.innerHTML = this.parseMarkdown(content, true);
                // Add this line to hydrate frames
                this.hydrateNexusFrames(contentArea);
            } else {
                contentArea.innerHTML = "<pre>" + content + "</pre>";
                contentArea.className += ` language-${format}`;
                // if (window.hljs) {
                //     window.hljs.highlightElement(contentArea);
                // }
            }
            documentElement.appendChild(contentArea);
            if (format === "chat-history") {
                this.initAllSortableTables();
            }
            contentArea.focus();
        }

        this.container.appendChild(documentElement);
        if (scrollBottom && format === 'chat-history') {
            const contentArea = documentElement.querySelector('.document-content');
            contentArea.scrollTo({ top: contentArea.scrollHeight, behavior: 'auto' });
        }

        if (format === 'chat-history') {
            const contentArea = documentElement.querySelector('.document-content');
            contentArea.focus();
        }
    }

    /**
     * Blocks workspace (accumulating surface): every framework-generated
     * block from the stream parser (code, shell, plaintext, ...) becomes
     * a labeled SECTION of ONE workspace document per document session.
     * Blocks pile up across answers for as long as the session lives —
     * leaving document view (Esc/Tab) or closing the item starts a fresh
     * one on the next setView (the 'clear on enter from ring' rule in
     * com-ring's setView handler owns that reset). The container z-stack
     * stays exclusive to Nexus panels and view surfaces (chat-history,
     * filebrowser, consent).
     */
    appendWorkspaceBlock(content, format = 'text') {
        let workspaceItem = this.container.querySelector(
            '.document-item[data-format="workspace"]'
        );
        let contentArea;
        if (!workspaceItem) {
            workspaceItem = document.createElement('div');
            workspaceItem.className = 'document-item';
            workspaceItem.dataset.format = 'workspace';

            const header = document.createElement('div');
            header.className = 'document-header';

            const docInfo = document.createElement('div');
            docInfo.className = 'doc-info';
            const titleElement = document.createElement('span');
            titleElement.className = 'doc-title';
            titleElement.textContent = 'Workspace';
            titleElement.title =
                'Generated blocks accumulate here until you exit document view';
            docInfo.appendChild(titleElement);
            header.appendChild(docInfo);

            const controls = document.createElement('div');
            controls.className = 'doc-controls';

            // Pin button: same mode-level property as every document
            // item — all instances mirror the main-process state. Pinned,
            // the surface stays visible on focus loss; unpinned, it hides
            // (the session itself survives either way).
            const pinButton = document.createElement('button');
            pinButton.className = 'pin-button'
                + (this.documentPinned ? ' pinned' : '');
            pinButton.innerHTML = `
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <path d="M12 17v5"></path>
                <path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16h14v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V6h1a2 2 0 0 0 0-4H8a2 2 0 0 0 0 4h1z"></path>
              </svg>
            `;
            pinButton.title = 'Pin — keep this view up when focus moves away';
            pinButton.addEventListener('click', () => {
                this.setPinned(!this.documentPinned);
                this.emitEvent('pin-toggled', { pinned: this.documentPinned });
            });
            controls.appendChild(pinButton);

            const closeButton = document.createElement('button');
            closeButton.className = 'close-button';
            closeButton.innerHTML = '&times;';
            closeButton.title = 'Close';
            closeButton.addEventListener('click', () => {
                workspaceItem.remove();
                if (!this.container.firstElementChild) {
                    this.emitEvent('empty');
                }
            });
            controls.appendChild(closeButton);

            header.appendChild(controls);
            workspaceItem.appendChild(header);

            contentArea = document.createElement('div');
            contentArea.className = 'document-content workspace-content';
            contentArea.tabIndex = 0;
            workspaceItem.appendChild(contentArea);
            this.container.appendChild(workspaceItem);
        } else {
            contentArea = workspaceItem.querySelector('.workspace-content');
        }

        const section = document.createElement('div');
        section.className = 'code-section';

        const sectionHeader = document.createElement('div');
        sectionHeader.className = 'code-section-header';
        const langLabel = document.createElement('span');
        langLabel.className = 'code-section-lang';
        langLabel.textContent = format;
        sectionHeader.appendChild(langLabel);

        const copyButton = document.createElement('button');
        copyButton.className = 'copy-button';
        copyButton.textContent = 'Copy';
        copyButton.addEventListener('click', () => {
            this.copyToClipboard(content);
            copyButton.textContent = 'Done!';
            setTimeout(() => (copyButton.textContent = 'Copy'), 1200);
        });
        sectionHeader.appendChild(copyButton);
        section.appendChild(sectionHeader);

        // textContent, never innerHTML: block content is model output and
        // must render literally, not as markup (the legacy addDocument
        // pre path predates this rule — do not copy it here).
        const pre = document.createElement('pre');
        pre.className = 'language-' + format;
        pre.textContent = content;
        section.appendChild(pre);

        // Stick-to-bottom unless the user scrolled away: reviewing an
        // earlier section must not be hijacked by new arrivals.
        const nearBottom =
            contentArea.scrollHeight - contentArea.scrollTop
                - contentArea.clientHeight < 48;
        contentArea.appendChild(section);
        if (nearBottom) {
            contentArea.scrollTop = contentArea.scrollHeight;
        }
    }

    appendDocumentContent(content, format = 'text') {
        console.log(`[DocTrace] appendDocumentContent: ${content ? content.length : 0} chars (${format})`);
        if (format !== 'chat-history') {
            return;
        }

        const chatHistoryItem = this.shadowRoot.querySelector(
            '.document-item[data-format="chat-history"]'
        );
        if (!chatHistoryItem) {
            return;
        }

        const contentArea = chatHistoryItem.querySelector('.document-content');
        if (!contentArea) {
            return;
        }

        const newContentHtml = this.parseMarkdown(content, true);
        const newHtml = "<BR>" + newContentHtml;
        // The transient user-turn echo of the in-flight exchange, if still
        // present, is superseded by this formatted content — drop it so the
        // same words don't appear twice.
        contentArea.querySelector('.live-user-turn')?.remove();
        contentArea.insertAdjacentHTML('beforeend', newHtml);
        // Add this line to hydrate frames
        this.hydrateNexusFrames(contentArea);
        this.initAllSortableTables();
        contentArea.scrollTo({ top: contentArea.scrollHeight, behavior: 'smooth' });
    }

    /**
     * "Answering" badge in the chat-history view while an answer streams
     * (#19 item 3): the in-flight process is made visible at the end of
     * the log; the floating karaoke lines carry the answer text itself.
     */
    setStreamingActive(active) {
        const chatItem = this.container?.querySelector(
            '.document-item[data-format="chat-history"]'
        );
        const contentArea = chatItem?.querySelector('.document-content');
        if (!contentArea) return;

        if (active) {
            if (contentArea.querySelector('.streaming-indicator')) return;

            const indicator = document.createElement('div');
            indicator.className = 'streaming-indicator';
            indicator.textContent = 'Answering';
            contentArea.appendChild(indicator);
            contentArea.scrollTo({ top: contentArea.scrollHeight, behavior: 'auto' });
        } else {
            contentArea.querySelector('.streaming-indicator')?.remove();
        }
    }

    /**
     * Ephemeral karaoke stream layer (document-view composer proposal,
     * stage 2). Same reveal semantics as the ChatDisplay float — words
     * split into character spans, speed derived from flags.duration,
     * lines dissolving as spoken — only the HOSTING changes: in-window,
     * never interacting with focus, never leaving the document surface.
     * Returns a promise that resolves when the reveal completes; com-ring
     * uses it as backpressure (TTS sequencing and the muted fast-karaoke
     * queue) instead of the cross-window animation-completed round trip.
     */
    async showStreamReveal(text, duration, messageId) {
        if (!text) {
            return Promise.resolve();
        }
        const generation = this.streamGeneration;
        const run = this.streamChain.then(async () => {
            // A generation bump since this was queued supersedes it
            if (generation !== this.streamGeneration) return;
            // Chunks without a TTS duration (non-audio paths) fall back to
            // reading-rate pacing instead of an immediately-fading NaN timer.
            // Same constants as com-ring's fastStreamDuration() and
            // chat-display's queueAIAnimation(): ~30 chars/s, 0.25s floor.
            const safeDuration = (typeof duration === 'number' && duration > 0)
                ? duration
                : Math.min(5, Math.max(0.25, text.length / 30));
            const layer = await this.ensureStreamLayer();
            const line = this.buildStreamLine(text, messageId);
            console.log(`[StreamTrace] reveal queued: len=${text.length} duration=${safeDuration}`);
            layer.appendChild(line);
            // Fade timer armed at append time — the exact rhythm of the
            // floating bar's addMessage (duration from add, +1s grace):
            // the line starts dissolving ~1s after its own reveal ends,
            // which is the moment the next phrase lands. That is what
            // makes the float's "previous scrolls up and fades" cadence;
            // arming the timer after the reveal loop (the old behavior)
            // delayed every fade by a full extra duration.
            setTimeout(() => {
                line.classList.add('fading');
                setTimeout(() => {
                    if (line.parentNode) {
                        line.remove();
                    }
                }, 500);
            }, safeDuration * 1000 + 1000);
            return this.runStreamReveal(line, safeDuration);
        });
        this.streamChain = run.catch(() => {});
        return run;
    }

    async ensureStreamLayer() {
        if (this.streamLayer && this.streamLayer.isConnected) {
            return this.streamLayer;
        }
        // Window-hosted layer (see document-view-stream.css): the overlay
        // lives in the main document so position:fixed anchors to the app
        // window — the phrases occupy the bottom band where the ring sits.
        // A shadow-rooted overlay would be both contained and clipped by
        // the transformed :host. The stylesheet is injected once per page.
        if (!document.getElementById('document-view-stream-styles')) {
            try {
                const response = await this.requireFetch(
                    './document-view-stream.css'
                );
                const style = document.createElement('style');
                style.id = 'document-view-stream-styles';
                style.textContent = await response.text();
                document.head.appendChild(style);
            } catch (err) {
                console.warn(
                    'DocumentView: stream stylesheet injection failed', err
                );
            }
        }
        this.streamLayer = document.createElement('div');
        this.streamLayer.className = 'stream-overlay';
        document.body.appendChild(this.streamLayer);
        return this.streamLayer;
    }

    // The window-hosted stream layer outlives the component's visibility
    // (it is not inside the shadow root): drop it whenever the document
    // surface goes away or is reset, so phrases never linger over the
    // ring after a view switch.
    teardownStreamLayer() {
        if (this.streamLayer && this.streamLayer.parentNode) {
            this.streamLayer.remove();
        }
        this.streamLayer = null;
    }

    // Port of chat-display's animated-message builder: markdown parsed,
    // split into words, each word into character spans the reveal loop can
    // light up one by one. HTML-bearing words (markdown formatting) keep
    // their element structure so bold/italic reveal with their text.
    buildStreamLine(text, messageId) {
        const line = document.createElement('div');
        line.className = 'stream-line';
        if (messageId) {
            line.dataset.messageId = messageId;
        }
        const parsedText = this.parseMarkdown(text);
        const parts = parsedText.split(/(\s+)/);
        parts.forEach(part => {
            if (part.length === 0) return;
            if (part.match(/\s+/)) {
                line.appendChild(document.createTextNode(part));
                return;
            }
            const wordSpan = document.createElement('span');
            wordSpan.className = 'word';
            if (/<[^>]*>/g.test(part)) {
                const tempContainer = document.createElement('div');
                tempContainer.innerHTML = part;
                this.processNodesForAnimation(tempContainer, wordSpan);
            } else {
                [...part].forEach(char => {
                    const span = document.createElement('span');
                    span.className = 'character';
                    span.textContent = char;
                    wordSpan.appendChild(span);
                });
            }
            line.appendChild(wordSpan);
        });
        return line;
    }

    // Port of chat-display's processNodesForAnimation: flatten parsed
    // markdown nodes into the word span, preserving inline formatting
    // elements while exposing every character for the karaoke reveal.
    processNodesForAnimation(container, targetElement) {
        Array.from(container.childNodes).forEach(node => {
            if (node.nodeType === Node.TEXT_NODE) {
                [...node.textContent].forEach(char => {
                    const span = document.createElement('span');
                    span.className = 'character';
                    span.textContent = char;
                    targetElement.appendChild(span);
                });
            } else if (node.nodeType === Node.ELEMENT_NODE) {
                const wrapper = document.createElement(node.tagName);
                Array.from(node.attributes).forEach(attr => {
                    wrapper.setAttribute(attr.name, attr.value);
                });
                this.processNodesForAnimation(node, wrapper);
                targetElement.appendChild(wrapper);
            }
        });
    }

    async runStreamReveal(line, duration) {
        const characters = line.querySelectorAll('.character');
        const charDelay = duration / Math.max(characters.length, 1);
        for (const char of characters) {
            const timeout = setTimeout(() => {
                char.classList.add('visible');
            }, charDelay * 1000);
            await new Promise(resolve => setTimeout(resolve, charDelay * 1000));
            clearTimeout(timeout);
        }
        // The reveal is complete (all characters visible) — this is where
        // the floating bar's animation-completed used to fire. The fade
        // itself is armed at append time (see showStreamReveal) so the
        // line dissolves on the float's exact rhythm.
    }

    /**
     * Embedded composer (document-view composer proposal, stage 3):
     * soft, translucent, constrained-width bar at the bottom of the
     * document surface — the classic chatbot placement, aligned with the
     * document column. Behavior is a port of the floating bar's typing
     * FSM (chat-display.js): Enter sends via the same process-typed-
     * message path, Escape abandons the draft, ArrowUp/Down walk the
     * input history with a draft stash, and a staged file-browser
     * reference lives in ONE replaceable span. The typing-mode STATE
     * stays with ChatDisplayWindow (main-side focus logic reads it);
     * only the input UI is embedded here.
     */
    initComposer() {
        this.composerArea = this.shadowRoot.querySelector('.composer');
        this.composerInput = this.shadowRoot.querySelector('.composer-input');
        if (!this.composerArea || !this.composerInput) {
            console.error('DocumentView: composer elements not found');
            return;
        }
        // Keyboard focus recovery (same pattern as chat-display): a click
        // on the surface blurs the textarea while the window keeps OS
        // focus — keep the textarea focused unless the user is selecting
        // rendered content.
        this.shadowRoot.addEventListener('mousedown', (e) => {
            if (!this.composerTyping) return;
            if (e.target.closest && e.target.closest('.document-item')) return;
            if (e.target !== this.composerInput) {
                e.preventDefault();
            }
        });
        // A3b accumulator: quick way to clean up the draft (same contract
        // as the float's ✕ — clears box and stash, never closes the
        // composer). Click keeps the caret: the surface-level mousedown
        // recovery preventDefaults everything outside the textarea, and
        // that is exactly what we want here too.
        const clearButton = this.shadowRoot.querySelector('.composer-clear');
        if (clearButton) {
            clearButton.addEventListener('click', () => {
                this.composerInput.value = '';
                this.stashedDraft = null;
                this.invalidateStagedReference();
                this.autoResizeComposer();
                this.composerInput.focus();
            });
        }
        // Layered Esc (hold-to-discard): same contract as the floating
        // bar (framework/esc-guard.js) — input control behavior is
        // identical across both surfaces. The arming visual fades a red
        // glow in over the composer bar (document-view.css, 2s).
        this.escGuard = new EscGuard({
            onArm: () => this.composerInput.classList.add('esc-arming'),
            onDisarm: () => this.composerInput.classList.remove('esc-arming'),
            onDiscard: () => {
                this.composerInput.classList.remove('esc-arming');
                this.composerClose();
            },
            onHide: () => {
                this.composerInput.classList.remove('esc-arming');
                this.composerClose({ preserveDraft: true });
            },
        });
        // Always-on staged-span validation: the moment the user edits over
        // the staged reference, staging yields (chat-display semantics).
        this.composerInput.addEventListener('input', () => {
            this.validateStagedSpan();
            this.autoResizeComposer();
        });
        this.composerInput.addEventListener('paste', () => {
            setTimeout(() => this.autoResizeComposer(), 1);
        });
    }

    async composerOpen() {
        if (this.composerTyping) return;
        this.composerTyping = true;
        // A draft migrated from the floating bar (ring → document seam)
        // becomes the LIVE text on open, not a stash to hunt with ArrowDown
        // — continuity between modes is the point of the seam. A draft
        // preserved HERE from an earlier layered-Esc close joins with the
        // migrant under the shared dictation rules (both are text the
        // user composed; neither may silently overwrite the other).
        if (this.migratedDraft) {
            const existing = this.composerInput.value;
            this.composerInput.value = existing
                ? joinDictation(existing, this.migratedDraft)
                : this.migratedDraft;
            this.migratedDraft = null;
            this.invalidateStagedReference();
        }
        // The ring yields its strip while the composer owns it (the bar
        // grows downward into the space under the frame).
        this.emitEvent('composer-toggled', { active: true });
        this.composerArea.classList.add('active');
        this.composerInput.style.display = 'block';
        this.autoResizeComposer();
        this.composerInput.focus();
        this.composerKeydownHandler = (e) => this.composerOnKeydown(e);
        this.composerInput.addEventListener('keydown', this.composerKeydownHandler);
    }

    /**
     * Close the composer. Explicit send or Escape abandons the draft
     * (floating-bar semantics): the box and its stash clear here, so no
     * discarded text resurfaces on the next summon. Exit gestures own the
     * discard — there is no draft migration OUT of the document surface;
     * the composer-state seam is one-directional (float → document on
     * entry).
     */
    /**
     * Close the composer. Layered Esc semantics (framework/esc-guard.js):
     * a draft longer than the guard's threshold survives a plain close
     * (preserveDraft) — the composer reopens with it live — while an
     * explicit send, ✕, trivial-draft Esc or a completed hold discards.
     * Exit gestures own the discard only when they say so.
     */
    async composerClose(opts = {}) {
        if (!this.composerTyping) return;
        this.composerTyping = false;
        this.emitEvent('composer-toggled', { active: false });
        if (this.composerKeydownHandler) {
            this.composerInput.removeEventListener('keydown', this.composerKeydownHandler);
            this.composerKeydownHandler = null;
        }
        await electronModule.ipcRenderer.invoke('set-typing-mode-state', false);
        this.composerArea.classList.remove('active');
        this.composerInput.style.display = 'none';
        if (!opts.preserveDraft) {
            this.composerInput.value = '';
            this.stashedDraft = null;
            this.invalidateStagedReference();
        }
        this.autoResizeComposer();
    }

    composerOnKeydown(e) {
        if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault();
            const text = this.composerInput.value.trim();
            if (text) {
                this.messageHistory.push(text);
                this.historyIndex = this.messageHistory.length;
                this.stashedDraft = null; // draft became a history entry
                // The staged reference is now part of the message — the
                // framework's span ends with the send.
                this.invalidateStagedReference();
                // Same path the floating bar uses: the main process relays
                // it to the com-ring renderer, which owns the conversation
                // pipeline (commands, queueing, the user-turn echo).
                electronModule.ipcRenderer.send('process-typed-message', text);
                this.composerClose();
            } else {
                this.composerClose();
            }
        } else if (e.key === 'ArrowUp') {
            e.preventDefault();
            if (this.historyIndex > 0) {
                // Leaving the draft position (end of history): stash the
                // message being edited so ArrowDown can restore it.
                // Never overwrite the stash with the draft currently
                // restored from it.
                if (this.historyIndex === this.messageHistory.length &&
                    this.composerInput.value &&
                    this.composerInput.value !== this.stashedDraft) {
                    this.stashedDraft = this.composerInput.value;
                }
                this.historyIndex--;
                this.composerInput.value = this.messageHistory[this.historyIndex];
                // History recall replaces the draft wholesale.
                this.invalidateStagedReference();
                this.composerInput.selectionStart = this.composerInput.selectionEnd = this.composerInput.value.length;
                this.autoResizeComposer();
            }
        } else if (e.key === 'ArrowDown') {
            e.preventDefault();
            if (this.historyIndex < this.messageHistory.length) {
                this.historyIndex++;
                if (this.historyIndex < this.messageHistory.length) {
                    this.composerInput.value = this.messageHistory[this.historyIndex];
                } else {
                    // Back at the draft position: restore the message that
                    // was being edited when ArrowUp was pressed.
                    this.composerInput.value = this.stashedDraft !== null ? this.stashedDraft : '';
                }
                this.invalidateStagedReference();
                this.composerInput.selectionStart = this.composerInput.selectionEnd = this.composerInput.value.length;
                this.autoResizeComposer();
            } else if (this.stashedDraft !== null && !this.composerInput.value) {
                // Already at the draft position with an emptied box:
                // ArrowDown brings the draft back.
                this.composerInput.value = this.stashedDraft;
                this.invalidateStagedReference();
                this.composerInput.selectionStart = this.composerInput.selectionEnd = this.composerInput.value.length;
                this.autoResizeComposer();
            }
        }
        // Escape is deliberately NOT handled here: the com-ring document-
        // Escape branch owns it (composer close outranks the view switch,
        // but an exchange-in-flight Escape must still reach the mute
        // gesture — com-ring knows which state is live).
    }

    /**
     * Receive injected text (first keystroke of the any-letter summons,
     * a transcription under review, ...) — port of the floating bar's
     * typing-key-pressed handler.
     */
    composerReceiveText(keyOrText) {
        if (!this.composerTyping) {
            this.composerOpen();
            if (keyOrText === 'ArrowUp' || keyOrText === 'ArrowDown') {
                this.composerOnKeydown({
                    key: keyOrText,
                    preventDefault: () => {},
                });
            } else {
                this.composerInput.value = keyOrText;
                // Injected text (transcription or first keystroke) is a
                // fresh draft at the end of the history.
                this.historyIndex = this.messageHistory.length;
            }
        } else {
            this.composerInput.value += keyOrText;
            this.historyIndex = this.messageHistory.length;
        }
        this.autoResizeComposer();
        this.composerInput.focus();
    }

    /**
     * A3b accumulator: dictation APPENDS into the embedded composer with
     * the shared join rules — it never replaces. Keystrokes keep flowing
     * through composerReceiveText; dictation has its own entry point,
     * same as the floating bar's stt-phrase channel.
     */
    composerAppendDictation(text) {
        if (!this.composerTyping) {
            this.composerOpen();
        }
        const input = this.composerInput;
        input.value = joinDictation(input.value, text);
        this.historyIndex = this.messageHistory.length;
        input.selectionStart = input.selectionEnd = input.value.length;
        this.autoResizeComposer();
        input.focus();
    }

    /**
     * Stage a file-browser reference into the draft (terminal pick),
     * summoning typing mode with focus — port of the floating bar's
     * stageReference + enter-typing-mode pair. ONE span holds the
     * reference: re-picking replaces it if the user left it intact;
     * user-edited text is never touched.
     */
    composerStageReference(text) {
        if (!text) {
            return;
        }
        if (!this.composerTyping) {
            this.composerOpen();
        }
        this.validateStagedSpan();
        const value = this.composerInput.value;
        let start;
        let end;
        if (this.stagedSpan) {
            start = this.stagedSpan.start;
            end = this.stagedSpan.end;
        } else {
            start = value.length;
            end = value.length;
        }
        const before = value.slice(0, start);
        const after = value.slice(end);
        const lead = before && !/\s$/.test(before) ? ' ' : '';
        this.composerInput.value = before + lead + text + after;
        this.stagedSpan = {
            start: before.length + lead.length,
            end: before.length + lead.length + text.length,
        };
        this.stagedRef = text;
        this.autoResizeComposer();
        this.composerInput.focus();
    }

    /**
     * The staged span is the framework's, but the draft is the user's:
     * the moment the span no longer holds the staged reference
     * (hand-edited around or over it, history recall), staging yields.
     */
    validateStagedSpan() {
        if (!this.stagedSpan || this.stagedRef === null) {
            return;
        }
        const current = this.composerInput.value.slice(
            this.stagedSpan.start,
            this.stagedSpan.end
        );
        if (current !== this.stagedRef) {
            this.invalidateStagedReference();
        }
    }

    invalidateStagedReference() {
        this.stagedSpan = null;
        this.stagedRef = null;
    }

    autoResizeComposer() {
        // The bar grows DOWNWARD from just below the frame, into the ring
        // strip (~165px tall): this cap keeps it from reaching the window
        // bottom edge; longer input scrolls inside the textarea.
        const maxHeight = 130; // px
        this.composerInput.style.height = 'auto';
        const finalScrollHeight = this.composerInput.scrollHeight;
        if (finalScrollHeight > maxHeight) {
            this.composerInput.style.height = `${maxHeight}px`;
            this.composerInput.style.overflowY = 'auto';
        } else {
            this.composerInput.style.height = `${finalScrollHeight}px`;
            this.composerInput.style.overflowY = 'hidden';
        }
    }

    composerFocus() {
        if (!this.composerTyping) {
            this.composerOpen();
        }
        this.composerInput.focus();
    }

    /**
     * Composer state migration across view switches (stage 3): the
     * embedded composer adopts the floating bar's FULL history mirror —
     * both surfaces are the same conversational input, so ArrowUp recall
     * and the draft stash follow the user INTO document view. The box
     * content sits in the stash (recoverable with ArrowDown) rather than
     * claiming the box, which stays empty until the next summons. There
     * is no reverse migration: leaving document view abandons the draft.
     */
    composerImportState(state) {
        if (!state || typeof state !== 'object') return;
        if (Array.isArray(state.messageHistory)) {
            this.messageHistory = state.messageHistory;
        }
        this.historyIndex = typeof state.historyIndex === 'number'
            ? state.historyIndex
            : this.messageHistory.length;
        if (state.draft && state.typing) {
            // Live draft from a typing float: adopt visibly on the next
            // composerOpen (value here is useless — the input is still
            // display:none and composerOpen runs after the switch).
            this.migratedDraft = state.draft;
            this.stashedDraft = null;
        } else if (state.draft) {
            this.stashedDraft = state.draft;
            this.historyIndex = this.messageHistory.length;
        } else if (state.stashedDraft !== null && state.stashedDraft !== undefined) {
            this.stashedDraft = state.stashedDraft;
        }
    }

    /**
     * Document → ring half of the composer-state seam (A3b follow-up):
     * leaving the document surface with a live draft exports it so the
     * floating bar can adopt it — Tab/Esc become migrations, not
     * discards. Mirrors chat-display's 'composer-state:export' payload.
     */
    composerExportState() {
        return {
            messageHistory: this.messageHistory,
            historyIndex: this.historyIndex,
            stashedDraft: this.stashedDraft,
            draft: this.composerInput.value,
        };
    }

    /**
     * Layered Esc, composer layer (framework/esc-guard.js): com-ring's
     * document-Escape branch delegates here while the composer holds
     * the surface. down() on every keydown (repeat-safe), up() on the
     * document-level keyup — a tap puts the draft away, a 2s hold
     * destroys it after the red glow completes its fade.
     */
    composerEscDown() {
        this.escGuard.down(this.composerInput.value);
    }

    composerEscUp() {
        this.escGuard.up();
    }

    clearTransientEchoes() {
        const chatItem = this.container?.querySelector(
            '.document-item[data-format="chat-history"]'
        );
        chatItem?.querySelectorAll('.live-user-turn').forEach(el => el.remove());
    }

    /**
     * Transient in-document echo of the current exchange's user turn
     * (#19 item 3): the formatted, persisted pair only lands on
     * 'completed' — without this the user's message is invisible for the
     * whole streaming period. Re-invocations update in place.
     *
     * The stamp is a literal "now" label styled like the log's timestamp
     * code blocks (same <code> styling), NOT a clock reading: it marks the
     * message just dropped without ever claiming a time that could differ
     * from the persisted entry's own stamp on refresh.
     */
    appendUserTurn(text) {
        console.log(`[DocTrace] appendUserTurn: ${text.length} chars`);
        const chatItem = this.container?.querySelector(
            '.document-item[data-format="chat-history"]'
        );
        const contentArea = chatItem?.querySelector('.document-content');
        if (!contentArea || !text) return;

        let turn = contentArea.querySelector('.live-user-turn');
        if (!turn) {
            turn = document.createElement('div');
            turn.className = 'live-user-turn';
            const stamp = document.createElement('code');
            stamp.className = 'live-turn-stamp';
            stamp.textContent = 'now';
            const prefix = document.createElement('strong');
            prefix.textContent = 'U: ';
            const body = document.createElement('span');
            body.className = 'live-turn-text';
            turn.appendChild(stamp);
            turn.appendChild(document.createTextNode(' '));
            turn.appendChild(prefix);
            turn.appendChild(body);
            contentArea.appendChild(turn);
        }
        turn.querySelector('.live-turn-text').textContent = text;

        const nearBottom =
            contentArea.scrollHeight - contentArea.scrollTop - contentArea.clientHeight < 80;
        if (nearBottom) {
            contentArea.scrollTo({ top: contentArea.scrollHeight, behavior: 'auto' });
        }
    }

    getSelectedText() {
        // window.getSelection() is unreliable inside shadow roots; prefer
        // ShadowRoot.getSelection() when available (Chromium >= 111)
        const sel = typeof this.shadowRoot.getSelection === 'function'
            ? this.shadowRoot.getSelection()
            : window.getSelection();
        return sel ? sel.toString().trim() : '';
    }

    copyToClipboard(content) {
        // Selection captured at mouseup wins; otherwise copy the whole document.
        // Uses Electron's synchronous clipboard API: unlike navigator.clipboard,
        // it cannot silently fail with NotAllowedError when focus is lost.
        const text = this.selectedText || content;
        if (text) {
            electronModule.clipboard.writeText(text);
        }
        this.selectedText = '';
        // Clear both the shadow-root and document selections
        if (typeof this.shadowRoot.getSelection === 'function') {
            const sel = this.shadowRoot.getSelection();
            if (sel) sel.removeAllRanges();
        }
        window.getSelection().removeAllRanges();
    }

    show() {
        this.classList.add('visible');
        this.isVisible = true;
    }

    hide() {
        this.classList.remove('visible');
        this.isVisible = false;
        this.blur();
        // Window-hosted stream layer: phrases must not linger over the
        // ring once the document surface goes away.
        this.teardownStreamLayer();
    }

    formatRelativeDate(dateStr) {
        if (!dateStr) return '';
        const today = new Date();
        // const todayStr = today.toISOString().split('T')[0];
        //
        // const yesterday = new Date(today);
        // yesterday.setDate(yesterday.getDate() - 1);
        // const yesterdayStr = yesterday.toISOString().split('T')[0];
        //
        // if (dateStr === todayStr) return 'Today';
        // if (dateStr === yesterdayStr) return 'Yesterday';

        // Use locale-aware format: "Jun 15" or "Jun 15, 2024" if different year
        const date = new Date(dateStr + 'T12:00:00');
        const options = { month: 'short', day: 'numeric' };
        if (date.getFullYear() !== today.getFullYear()) {
            options.year = 'numeric';
        }
        return date.toLocaleDateString(undefined, options);
    }

    updateNavControls(state) {
        // state = { prev: boolean, next: boolean, date: string }
        const prevButton = this.shadowRoot.querySelector('.nav-button.prev');
        const nextButton = this.shadowRoot.querySelector('.nav-button.next');
        const todayButton = this.shadowRoot.querySelector('.today-button');
        const dateText = this.shadowRoot.querySelector('.date-picker-text');

        if (prevButton) {
            prevButton.disabled = !state.prev;
        }
        if (nextButton) {
            nextButton.disabled = !state.next;
        }
        if (todayButton) {
            todayButton.style.display = state.next ? 'inline-flex' : 'none';
        }
        if (dateText) {
            dateText.textContent = this.formatRelativeDate(state.date) || '';
        }
        if (this.pikadayInstance && state.date) {
            this.pikadayInstance.setDate(new Date(state.date + 'T12:00:00'), true);
        }
    }

    showSearchResults(results) {
        if (!this.searchPopup) return;

        this.searchPopup.innerHTML = '';

        if (!results || results.length === 0) {
            const noResults = document.createElement('div');
            noResults.className = 'search-result-item';
            noResults.textContent = 'No results found';
            this.searchPopup.appendChild(noResults);
        } else {
            results.forEach(result => {
                const item = document.createElement('div');
                item.className = 'search-result-item';

                const dateDiv = document.createElement('div');
                dateDiv.className = 'search-result-date';
                // Format timestamp: YYYY-MM-DD HH:MM
                const dateObj = new Date(result.timestamp);
                dateDiv.textContent = dateObj.toLocaleString();

                const textDiv = document.createElement('div');
                textDiv.className = 'search-result-text';
                textDiv.textContent = result.content;

                item.appendChild(dateDiv);
                item.appendChild(textDiv);

                item.addEventListener('click', () => {
                    this.searchPopup.classList.remove('visible');
                    // Extract date part for history loading (YYYY-MM-DD)
                    const dateStr = result.timestamp.split('T')[0];
                    this.emitEvent('search-result-selected', {
                        date: dateStr,
                        timestamp: result.timestamp
                    });
                });

                this.searchPopup.appendChild(item);
            });
        }

        this.searchPopup.classList.add('visible');
    }

    scrollToTimestamp(timestamp) {
        // Extract time part HH:MM:SS from ISO string
        // The markdown parser typically renders timestamps in code blocks like `12:00:00`
        const dateObj = new Date(timestamp);
        const timeStr = String(dateObj.getHours()).padStart(2, '0') + ":" +
            String(dateObj.getMinutes()).padStart(2, '0') + ":" +
            String(dateObj.getSeconds()).padStart(2, '0');

        const contentArea = this.shadowRoot.querySelector('.document-content');
        if (!contentArea) return;

        // Find all code (timestamps) elements
        const codeElements = contentArea.getElementsByTagName('code');
        let targetElement = null;

        for (const el of codeElements) {
            // console.log("Searching '" + timeStr + "' in '" + el.textContent + "'");
            if (el.textContent.includes(timeStr)) {
                targetElement = el;
                break;
            }
        }

        if (targetElement) {
            targetElement.scrollIntoView({ behavior: 'smooth', block: 'center' });
            // Add a visual flash effect
            const parentBlock = targetElement.closest('div');
            if (parentBlock) {
                parentBlock.classList.add('highlight-flash');
                setTimeout(() => parentBlock.classList.remove('highlight-flash'), 20000);
            }
        }
    }

    hydrateNexusFrames(container) {
        const frames = container.querySelectorAll('iframe.nexus-frame');
        frames.forEach(iframe => {
            // Render-blob frames (#26 P2, §6.8): hydrate by id through
            // the injected attachment resolver (transport lives in
            // com-ring; this component stays presentational). The frame
            // renders once the payload arrives.
            if (iframe.dataset.nexusRef && !iframe.dataset.hydrated) {
                if (typeof this.attachmentFetcher !== 'function') {
                    console.warn(
                        'No attachment resolver; cannot hydrate render blob',
                        iframe.dataset.nexusRef
                    );
                    return;
                }
                iframe.dataset.hydrated = 'true';
                // Race-free handoff: postMessage fires once BOTH the
                // frame has loaded and the payload has arrived, in
                // either order. Listeners register synchronously so a
                // frame that loads during the fetch is never missed.
                let loaded = false;
                let payload = null;
                const flush = () => {
                    if (loaded && payload !== null && iframe.contentWindow) {
                        iframe.contentWindow.postMessage(payload, '*');
                    }
                };
                iframe.addEventListener('load', () => {
                    loaded = true;
                    flush();
                });
                this.attachmentFetcher(iframe.dataset.nexusRef)
                    .then((data) => {
                        payload = data?.result || data;
                        flush();
                    })
                    .catch((e) => {
                        console.error('Failed to hydrate render blob:', e);
                        iframe.dataset.hydrated = '';
                    });
                return;
            }
            // Only process frames that have data and haven't been hydrated yet
            if (iframe.dataset.nexusData && !iframe.dataset.hydrated) {
                try {
                    const rawData = decodeURIComponent(iframe.dataset.nexusData);
                    const data = JSON.parse(rawData);
                    // Match the logic from the live view: use result or raw data
                    const dataToSend = data.result || data;

                    const sendData = () => {
                        if (iframe.contentWindow) {
                            iframe.contentWindow.postMessage(dataToSend, '*');
                            iframe.dataset.hydrated = 'true';
                        }
                    };

                    // Send immediately if loaded, otherwise wait for load
                    // Note: Since these are injected via innerHTML, they usually trigger 'load' shortly after
                    iframe.addEventListener('load', sendData);
                } catch (e) {
                    console.error('Failed to hydrate Nexus frame:', e);
                }
            }
        });
    }

    closeChatHistory() {
        const chatHistoryItem = this.container.querySelector('.document-item[data-format="chat-history"]');
        if (chatHistoryItem) {
            const iframe = chatHistoryItem.querySelector('iframe');
            if (iframe) {
                iframe.src = 'about:blank';
            }
            chatHistoryItem.remove();

            if (!this.container.firstElementChild) {
                this.hide();
            }
        }
    }

    /**
     * Open-or-update a nexus panel keyed by its backend-computed
     * panel_id (#30). An existing item for the same panel receives the
     * fresh payload via postMessage and is brought to front (last in DOM
     * order = top of the #28 stacking); otherwise a new panel is added.
     * View instances (panel_id contains '#') are LRU-capped so repeated
     * distinct queries cannot grow the surface unboundedly; panel-mode
     * singletons are bounded by the number of panel skills and are
     * never evicted.
     */
    upsertNexusDocument(content, title) {
        if (content.panelId && this.container) {
            const existing = this.container.querySelector(
                `.document-item[data-panel-id="${CSS.escape(content.panelId)}"]`
            );
            if (existing) {
                const iframe = existing.querySelector('iframe.nexus-frame');
                if (iframe) {
                    const dataToSend = content.data?.result || content.data;
                    iframe.contentWindow?.postMessage(dataToSend, '*');
                }
                // Bring to front of the stacking order
                this.container.appendChild(existing);
                return;
            }
        }
        this.addDocument(content, 'nexus', title);
        this.enforceNexusViewCap();
    }

    /**
     * Evict the oldest view instances beyond MAX_NEXUS_VIEW_PANELS
     * (#30, proposal §9.1 — config key pending). Singletons untouched.
     */
    enforceNexusViewCap() {
        if (!this.container) return;
        const viewItems = [
            ...this.container.querySelectorAll(
                '.document-item[data-format="nexus"][data-panel-id]'
            )
        ].filter(item => item.dataset.panelId.includes('#'));
        while (viewItems.length > MAX_NEXUS_VIEW_PANELS) {
            const oldest = viewItems.shift();
            const iframe = oldest.querySelector('iframe');
            if (iframe) {
                iframe.src = 'about:blank';
            }
            oldest.remove();
        }
    }

    /**
     * Close a nexus panel by its backend-computed panel_id (#30): the
     * renderer-side counterpart of the 'closeNexus' stream verb (skill-
     * initiated close). Same teardown contract as the close button.
     */
    closeDocumentByPanelId(panelId) {
        if (!panelId || !this.container) return;
        const item = this.container.querySelector(
            `.document-item[data-panel-id="${CSS.escape(panelId)}"]`
        );
        if (!item) return;
        const iframe = item.querySelector('iframe');
        if (iframe) {
            iframe.src = 'about:blank';
        }
        item.remove();

        if (!this.container.firstElementChild) {
            this.emitEvent('empty');
        }
    }

    /**
     * Close the document (panel) whose iframe asked to be dismissed (#28):
     * a skill panel can post `{type: 'ainara:close-documents'}` to its
     * parent; we identify the sender by its contentWindow and close only
     * that item — never the other open documents. If the container is left
     * empty, 'empty' is emitted so the parent returns to the ring view
     * (same contract as the per-item close button).
     */
    closeDocumentBySource(sourceWindow) {
        if (!sourceWindow || !this.container) return;
        const frames = this.container.querySelectorAll('iframe.nexus-frame');
        for (const frame of frames) {
            if (frame.contentWindow !== sourceWindow) continue;
            const item = frame.closest('.document-item');
            if (item) {
                const iframe = item.querySelector('iframe');
                if (iframe) {
                    iframe.src = 'about:blank';
                }
                item.remove();

                if (!this.container.firstElementChild) {
                    this.emitEvent('empty');
                }
            }
            return;
        }
    }

    clear() {
        // Destroy Pikaday instance if present
        if (this.pikadayInstance) {
            this.pikadayInstance.destroy();
            this.pikadayInstance = null;
        }
        // Remove all document items from the container
        while (this.container.firstChild) {
            const child = this.container.firstChild;
            // Clean up iframes
            if (child.querySelector && child.querySelector('iframe')) {
                const iframe = child.querySelector('iframe');
                iframe.src = 'about:blank';
            }
            this.container.removeChild(child);
        }
        // Window-hosted stream layer: a surface reset must not leave
        // phrases from the previous session floating over the new one.
        this.teardownStreamLayer();
    }
}

customElements.define('document-view', DocumentView);
