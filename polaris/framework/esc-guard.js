// Ainara AI Companion Framework Project
// Copyright (C) 2025 Rubén Gómez - khromalabs.org
//
// This file is dual-licensed under:
// 1. GNU Lesser General Public License v3.0 (LGPL-3.0)
// 2. Commercial license
// (see the repo LICENSE files; this notice is preserved in all copies)

/**
 * EscGuard: the layered-Esc contract for composer surfaces (A3b
 * follow-up, agreed with Rubén 2026-12-27). Esc peels one layer at a
 * time and never destroys work by accident:
 *
 *   - trivial draft (<= minChars)  -> Esc tap discards instantly
 *     (the old muscle-memory "Esc closes, text is gone" for text that
 *     is not worth protecting)
 *   - real draft, Esc TAP          -> onHide(): surface hides and the
 *     draft is PRESERVED (accumulator contract: it reappears on
 *     reopen; dictation appends into it)
 *   - real draft, Esc HELD holdMs  -> onDiscard(): the deliberate
 *     destroy. The surface arms a visual during the hold (the input
 *     glow fades white -> red over exactly holdMs — keep the CSS
 *     transition duration in sync with holdMs) and releasing mid-fade
 *     snaps back harmlessly. (Rubén's tuning, 2026-12-27: 1s — 2s
 *     read as sluggish for a daily gesture.)
 *
 * Escape keydown auto-repeats while held (~30/s): down() is
 * repeat-safe by construction (the arming timer doubles as the
 * repeat guard), so callers may wire every keydown through it.
 *
 * Pure logic — no DOM, no IPC: the surface owns the visuals and the
 * close semantics through the callbacks. Both composer surfaces (the
 * floating bar, the document composer) consume this so Esc reads the
 * same everywhere; view switching and app hiding stay OUTSIDE the
 * guard (they are the layers above and only fire when the composer
 * is already closed).
 */
class EscGuard {
    /**
     * @param {number} opts.holdMs   hold duration that arms the discard
     *                               (default 2000; keep the CSS arming
     *                               transition in sync)
     * @param {number} opts.minChars drafts longer than this arm the
     *                               guard; shorter ones discard on tap
     * @param {Function} opts.onArm     start the arming visual
     * @param {Function} opts.onDisarm  stop the arming visual (tap
     *                               release, cancel, or completion)
     * @param {Function} opts.onDiscard destroy the draft and close
     * @param {Function} opts.onHide    close the surface preserving the
     *                               draft (Esc tap on a real draft)
     */
    constructor(opts = {}) {
        this.holdMs = typeof opts.holdMs === 'number' ? opts.holdMs : 1000;
        this.minChars = typeof opts.minChars === 'number' ? opts.minChars : 3;
        this.onArm = opts.onArm || (() => {});
        this.onDisarm = opts.onDisarm || (() => {});
        this.onDiscard = opts.onDiscard || (() => {});
        this.onHide = opts.onHide || (() => {});
        this._timer = null;
    }

    /**
     * Escape keydown. Consumes auto-repeats; decides instantly between
     * trivial-discard and arming.
     */
    down(text) {
        if (this._timer) return; // held key auto-repeat: already armed
        const trimmed = (text || '').trim();
        if (trimmed.length <= this.minChars) {
            // Trivial draft: the old simple contract, nothing to protect.
            this.onDiscard();
            return;
        }
        this.onArm();
        this._timer = setTimeout(() => {
            this._timer = null;
            this.onDisarm();
            this.onDiscard();
        }, this.holdMs);
    }

    /**
     * Escape keyup. A tap on an armed guard = put away, never destroy.
     */
    up() {
        if (!this._timer) return; // hold already completed: no-op
        clearTimeout(this._timer);
        this._timer = null;
        this.onDisarm();
        this.onHide();
    }

    /**
     * Surface is closing/tearing down for other reasons (send, ✕,
     * window hide): abort any pending arm WITHOUT hiding again.
     */
    cancel() {
        if (!this._timer) return;
        clearTimeout(this._timer);
        this._timer = null;
        this.onDisarm();
    }
}

module.exports = EscGuard;
