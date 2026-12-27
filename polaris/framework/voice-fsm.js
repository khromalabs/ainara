// Ainara AI Companion Framework Project
// Copyright (C) 2025 Rubén Gómez - khromalabs.org
//
// This file is dual-licensed under:
// 1. GNU Lesser General Public License v3.0 (LGPL-3.0)
// 2. Commercial license
// (see the repo LICENSE files; this notice is preserved in all copies)

/**
 * VoiceFSM — single state authority for the voice input loop
 * (stt-pipeline-rework §5.3/§5.6, A3a).
 *
 * Replaces the soup of boolean flags (isRecording / keyPressed /
 * isAwaitingResponse / isProcessingLLM / isTypingMode mirror...) that
 * gated the voice interactions in com-ring — the "not showing 2nd time"
 * and stuck-flag failure classes all trace back to those flags diverging
 * from reality. Components CONSUME this module instead of owning private
 * state; no private booleans shadow it.
 *
 * States:
 *   IDLE         waiting for input (wake word armed when enabled)
 *   LISTENING    capture in progress (PTT hold or wake-word trigger)
 *   ENDPOINTING  trailing-silence wait: speech happened, the turn closes
 *                when the endpoint fires (today: energy-VAD timeout;
 *                Phase B moves this server-side with Silero)
 *   PROCESSING   turn closed: transcription flight / LLM exchange
 *   SPEAKING     TTS playback of the response
 *
 * Authority contract (voice-input scope, §5.6):
 *   - LISTENING/ENDPOINTING are AUTHORITATIVE: the FSM decides whether a
 *     capture can start; com-ring's old isRecording becomes a derived
 *     mirror kept only for the not-yet-refactored orchestration code.
 *   - PROCESSING/SPEAKING are INFORMED mirrors: com-ring reports its
 *     conversation phases so wake-word gating reads ONE state
 *     (`fsm.state === 'idle'`) instead of four booleans.
 *   - typingMode is the renderer's synchronized copy of the
 *     main-process flag (broadcast re-sync keeps it honest); it is part
 *     of the FSM context so key routing ("who owns Space/F1") reads a
 *     single place.
 *
 * Valid transitions:
 *   idle        -> listening           capture starts (source attached)
 *   listening   -> endpointing         silence wait begins (VAD)
 *   listening   -> processing          turn closed (release/endpoint)
 *   listening   -> idle                abort with nothing to process
 *   endpointing -> listening           speech resumed before endpoint
 *   endpointing -> processing          endpoint fired, turn closed
 *   processing  -> idle                exchange done / empty / aborted
 *   processing  -> speaking            TTS playback starts
 *   speaking    -> processing          playback ends, stream continues
 *   speaking    -> idle                playback ends, nothing pending
 *   any         -> idle                reset() (force, logged loudly)
 */

const { EventEmitter } = require('events');

const IDLE = 'idle';
const LISTENING = 'listening';
const ENDPOINTING = 'endpointing';
const PROCESSING = 'processing';
const SPEAKING = 'speaking';

const STATES = { IDLE, LISTENING, ENDPOINTING, PROCESSING, SPEAKING };

const TRANSITIONS = {
    [IDLE]: [LISTENING, SPEAKING],
    [LISTENING]: [ENDPOINTING, PROCESSING, IDLE],
    [ENDPOINTING]: [LISTENING, PROCESSING],
    [PROCESSING]: [IDLE, SPEAKING, LISTENING],
    // LISTENING: barge-in — the user starts talking over playback
    [SPEAKING]: [PROCESSING, IDLE, LISTENING],
};

class VoiceFSM extends EventEmitter {
    constructor() {
        super();
        this._state = IDLE;
        // Context (not states — orthogonal facts about the current turn)
        this.source = null;      // 'ptt' | 'wakeword' | null
        this.triggerKey = null;  // key held during listening, for the OS watch
        this.typingMode = false; // renderer mirror of the main-process flag
    }

    get state() {
        return this._state;
    }

    is(state) {
        return this._state === state;
    }

    /** Wake-word gate reads this: only a fully settled loop may trigger. */
    isIdle() {
        return this._state === IDLE;
    }

    /** Capture admission: the FSM decides, callers no longer guess. */
    canListen() {
        return this._state === IDLE;
    }

    can(to) {
        return (TRANSITIONS[this._state] || []).includes(to);
    }

    setTypingMode(v) {
        this.typingMode = !!v;
    }

    /**
     * Transition with validation. Returns true on success; an invalid
     * transition is REJECTED and logged (never silently applied) —
     * callers decide whether that is an error or a stale event racing a
     * legitimate state change.
     */
    transition(to, meta = {}) {
        if (!Object.values(STATES).includes(to)) {
            console.error(`[VoiceFSM] unknown state ${to}`);
            return false;
        }
        if (to === this._state) {
            return true; // idempotent re-entry is not an error
        }
        if (!this.can(to)) {
            console.warn(
                `[VoiceFSM] rejected transition ${this._state} -> ${to}`
                + (meta && meta.source ? ` (source=${meta.source})` : '')
                + ' - stale event or missing hook, investigate'
            );
            return false;
        }
        const from = this._state;
        this._state = to;
        if (to === LISTENING) {
            this.source = meta.source || null;
            this.triggerKey = meta.triggerKey || null;
        } else if (to === IDLE) {
            this.source = null;
            this.triggerKey = null;
        }
        console.log(`[VoiceFSM] ${from} -> ${to}` +
            (this.source ? ` (source=${this.source})` : ''));
        this.emit('change', { from, to, meta });
        return true;
    }

    toListening(meta) { return this.transition(LISTENING, meta); }
    toEndpointing(meta) { return this.transition(ENDPOINTING, meta); }
    toProcessing(meta) { return this.transition(PROCESSING, meta); }
    toSpeaking(meta) { return this.transition(SPEAKING, meta); }
    toIdle(meta) { return this.transition(IDLE, meta); }

    /**
     * Force the machine back to idle. For teardown paths and recovery
     * from states the transition table cannot legally leave (window
     * destruction, socket death mid-turn). Always logged loudly.
     */
    reset(reason) {
        if (this._state === IDLE) return;
        const from = this._state;
        this._state = IDLE;
        this.source = null;
        this.triggerKey = null;
        console.warn(`[VoiceFSM] RESET ${from} -> idle (${reason || 'forced'})`);
        this.emit('change', { from, to: IDLE, meta: { reset: true, reason } });
    }
}

VoiceFSM.STATES = STATES;

module.exports = VoiceFSM;
