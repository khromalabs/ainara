// Ainara AI Companion Framework Project
// Copyright (C) 2025 Rubén Gómez - khromalabs.org
//
// This file is dual-licensed under:
// 1. GNU Lesser General Public License v3.0 (LGPL-3.0)
// 2. Commercial license
// (see the repo LICENSE files; this notice is preserved in all copies)

/**
 * VoiceSession — renderer-side owner of the voice transport
 * (stt-pipeline-rework §5.6, scope: voice input ONLY).
 *
 * Owns:
 * - AudioWorklet PCM capture (float32, native rate; no client-side
 *   resampling — the server resamples with soxr)
 * - The unified /audio WebSocket (framing, reconnect with backoff)
 * - Mode switching (wakeword | dictation | off) and turn lifecycle
 *
 * Emits events:
 * - 'wakeword'      — server detection {detected, model, score}
 * - 'transcription' — dictation turn result {text, confidence, language, turn}
 * - 'phrase'        — live per-phrase append while talking {text, confidence}
 * - 'corrected'     — Phase C LLM correction swap {text, turn} (fail-open:
 *                     arrives after the raw turn; may never arrive)
 * - 'error'         — {message} (server error frame or transport failure)
 * - 'state'         — {socket: 'connecting'|'open'|'down'|'off', mode}
 * - 'turn_overflow' — the 10-minute turn cap stopped the capture
 *
 * Com-ring is a subscriber, nothing more. This is the contract future
 * assistant interfaces would subscribe to; keep it small enough to
 * actually hold.
 *
 * Electron constraint: AudioWorklet needs a window context, so this runs
 * inside the com-ring window's renderer (module import, not an extra
 * window). The worklet source is loaded via Blob URL — robust under
 * file:// pages where fetch() of local resources may be restricted.
 */

const fs = require('fs');
const path = require('path');

const WORKLET_FILE = path.join(__dirname, 'worklets', 'pcm-capture-processor.js');

// Turn duration cap (mirrors the server-side AUDIO_TURN_MAX_SECONDS and
// the legacy-path caps; resource guard class)
const TURN_MAX_MS = 10 * 60 * 1000;

// Reconnect backoff
const RECONNECT_MIN_MS = 1000;
const RECONNECT_MAX_MS = 30000;

class VoiceSession {
    /**
     * @param {object} opts
     * @param {string} opts.pybridgeEndpoint  e.g. 'http://127.0.0.1:8101'
     * @param {object} [opts.config]  config manager with .get() (debugWatch)
     * @param {number} [opts.chunkMs] worklet buffer size in milliseconds
     */
    constructor(opts) {
        this.wsUrl = opts.pybridgeEndpoint.replace('http', 'ws') + '/audio';
        this.config = opts.config || null;
        this.chunkMs = opts.chunkMs || 100;

        this.node = null;
        this.ws = null;
        this.socketState = 'off';   // 'connecting'|'open'|'down'|'off'
        this.mode = null;           // null|'wakeword'|'dictation'|'off'
        this.turnActive = false;
        this.turnStartedAt = 0;
        this.destroyed = false;
        this.reconnectTimer = null;
        this.reconnectDelay = RECONNECT_MIN_MS;
        this.helloSent = false;

        this.listeners = new Map();

        // [WakeWordWatch] diagnostics (ported from the ScriptProcessor
        // path): health of every link in the capture chain. The periodic
        // sampler is noisy (one line per 10s) — gated behind
        // `wakeword.debugWatch`; the event markers always run.
        this._framesSent = 0;
        this._watchLastFrames = 0;
        this._sumSq = 0;
        this._nSamples = 0;
        this._zeroCount = 0;
        this._maxAbs = 0;
        this._watchTimer = null;
        this._lastSettingsSig = null;
    }

    on(event, fn) {
        if (!this.listeners.has(event)) this.listeners.set(event, []);
        this.listeners.get(event).push(fn);
        return this;
    }

    removeListener(event, fn) {
        const fns = this.listeners.get(event);
        if (!fns) return;
        const i = fns.indexOf(fn);
        if (i !== -1) fns.splice(i, 1);
    }

    off(event, fn) {
        this.removeListener(event, fn);
    }

    emit(event, data) {
        const fns = this.listeners.get(event);
        if (!fns) return;
        for (const fn of fns) {
            try {
                fn(data);
            } catch (err) {
                console.error(`[VoiceSession] listener error (${event}):`, err);
            }
        }
    }

    /**
     * Attach the capture worklet to an existing audio graph. com-ring
     * owns the AudioContext and media stream (analyser/visualization
     * keep working); this adds a tap on top.
     */
    async attach(audioContext, sourceNode) {
        const workletCode = fs.readFileSync(WORKLET_FILE, 'utf8');
        const blobUrl = URL.createObjectURL(
            new Blob([workletCode], { type: 'application/javascript' })
        );
        try {
            await audioContext.audioWorklet.addModule(blobUrl);
        } finally {
            URL.revokeObjectURL(blobUrl);
        }

        this.node = new AudioWorkletNode(audioContext, 'pcm-capture-processor', {
            numberOfOutputs: 1,
            processorOptions: { chunkMs: this.chunkMs }
        });
        this.node.port.onmessage = (e) => this._onPcm(e.data);

        sourceNode.connect(this.node);
        // A pure capture node is not pulled reliably unless something
        // consumes its output (the ScriptProcessor path had the same
        // requirement); sink it through a muted gain so nothing is heard.
        this._silentGain = audioContext.createGain();
        this._silentGain.gain.value = 0;
        this.node.connect(this._silentGain);
        this._silentGain.connect(audioContext.destination);

        this._installWatch(audioContext);
        return this;
    }

    /**
     * Open the unified /audio socket and keep it open (reconnect with
     * backoff). Wake word is always-on, so the session reconnects
     * regardless of mode — PTT is always ready to start a turn.
     */
    connect() {
        if (this.destroyed) return;
        if (this.ws && (this.ws.readyState === WebSocket.OPEN ||
                        this.ws.readyState === WebSocket.CONNECTING)) {
            return;
        }
        this._setSocketState('connecting');
        try {
            this.ws = new WebSocket(this.wsUrl);
        } catch (err) {
            console.error('[VoiceSession] WebSocket creation failed:', err);
            this._scheduleReconnect();
            return;
        }

        this.ws.onopen = () => {
            console.log('[VoiceSession] /audio socket open');
            this.reconnectDelay = RECONNECT_MIN_MS;
            this.helloSent = false;
            this._setSocketState('open');
            this._sendHello();
            this._sendMode();
            if (this.turnActive) {
                // Reconnect mid-turn: the new server connection lost the
                // turn buffer; a fresh turn_start lets the remaining
                // speech land (partial-audio degradation, never a stuck
                // turn)
                this._sendControl({ type: 'turn_start' });
                this.turnStartedAt = Date.now();
            }
        };
        this.ws.onmessage = (event) => {
            if (typeof event.data !== 'string') return; // server sends JSON only
            let msg;
            try {
                msg = JSON.parse(event.data);
            } catch {
                console.warn('[VoiceSession] bad server frame:', event.data);
                return;
            }
            if (msg.type === 'wakeword') {
                this.emit('wakeword', msg);
            } else if (msg.type === 'phrase') {
                this.emit('phrase', msg);
            } else if (msg.type === 'corrected') {
                this.emit('corrected', msg);
            } else if (msg.type === 'transcription') {
                this.emit('transcription', msg);
            } else if (msg.type === 'error') {
                console.error('[VoiceSession] server error:', msg.message);
                this.emit('error', { message: msg.message });
            } else {
                console.warn('[VoiceSession] unknown server frame type:', msg.type);
            }
        };
        this.ws.onclose = () => {
            console.log('[VoiceSession] /audio socket closed');
            this._setSocketState('down');
            this._scheduleReconnect();
        };
        this.ws.onerror = () => {
            // onclose follows; nothing to do here beyond logging
            console.log('[VoiceSession] /audio socket error');
        };
    }

    _setSocketState(state) {
        this.socketState = state;
        this.emit('state', { socket: state, mode: this.mode });
    }

    _scheduleReconnect() {
        if (this.destroyed) return;
        if (this.reconnectTimer) return;
        console.log(
            `[VoiceSession] reconnecting in ${this.reconnectDelay}ms`
        );
        this.reconnectTimer = setTimeout(() => {
            this.reconnectTimer = null;
            this.reconnectDelay = Math.min(
                this.reconnectDelay * 2, RECONNECT_MAX_MS
            );
            this.connect();
        }, this.reconnectDelay);
    }

    _sendHello() {
        if (this.socketState !== 'open' || this.helloSent) return;
        // The AudioContext rate is the truth about what the worklet posts
        const rate = this.node
            ? this.node.context.sampleRate
            : 48000;
        this._sendControl({ type: 'hello', sample_rate: rate });
        this.helloSent = true;
    }

    _sendMode() {
        if (this.socketState !== 'open' || !this.mode) return;
        this._sendControl({ type: 'mode', value: this.mode });
    }

    _sendControl(obj) {
        if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
        try {
            this.ws.send(JSON.stringify(obj));
        } catch (err) {
            console.error('[VoiceSession] control send failed:', err);
        }
    }

    /**
     * Switch the server-side routing for this connection.
     * 'wakeword' streams continuously; 'dictation' streams during turns;
     * 'off' discards everything (nothing is sent client-side either).
     */
    setMode(mode) {
        if (this.mode === mode) return;
        this.mode = mode;
        console.log(`[VoiceSession] mode -> ${mode}`);
        this._sendMode();
        // NOTE: no 'state' event here — 'state' reports SOCKET transitions
        // only; subscribers must not re-fire on mode changes
    }

    turnStart() {
        this.turnActive = true;
        this.turnStartedAt = Date.now();
        this._sendControl({ type: 'turn_start' });
    }

    turnEnd() {
        this.turnActive = false;
        this._sendControl({ type: 'turn_end' });
    }

    isReady() {
        return !!this.node && this.socketState === 'open';
    }

    /**
     * Resolve once the socket is open (or the timeout elapses). Used by
     * PTT start to bridge the first-press race without falling back
     * prematurely (set-state-before-await is the caller's duty).
     * Never rejects: false means "not ready in time" — the caller falls
     * back to the frozen MediaRecorder path.
     */
    waitReady(timeoutMs = 700) {
        if (this.isReady()) return Promise.resolve(true);
        return new Promise((resolve) => {
            let settled = false;
            const finish = (value) => {
                if (settled) return;
                settled = true;
                clearTimeout(timer);
                this.removeListener('state', check);
                resolve(value);
            };
            const timer = setTimeout(() => finish(false), timeoutMs);
            const check = (s) => {
                if (s.socket === 'open') finish(true);
            };
            this.on('state', check);
        });
    }

    _onPcm(chunk) {
        this._framesSent++;
        // [WakeWordWatch] stats (RMS / zero fraction / peak) feed the
        // opt-in sampler below
        let sumSq = 0, zeros = 0, maxAbs = 0;
        for (let i = 0; i < chunk.length; i++) {
            const v = chunk[i];
            sumSq += v * v;
            if (v === 0) zeros++;
            const av = v < 0 ? -v : v;
            if (av > maxAbs) maxAbs = av;
        }
        this._sumSq += sumSq;
        this._nSamples += chunk.length;
        this._zeroCount += zeros;
        if (maxAbs > this._maxAbs) this._maxAbs = maxAbs;

        if (this.socketState !== 'open') return;
        if (!this.mode || this.mode === 'off') return;
        if (this.mode === 'dictation') {
            if (!this.turnActive) return;
            if (Date.now() - this.turnStartedAt > TURN_MAX_MS) {
                this.turnActive = false;
                console.warn('[VoiceSession] turn overflow - capture capped');
                this.emit('turn_overflow', {
                    durationMs: Date.now() - this.turnStartedAt
                });
                return;
            }
        }
        try {
            this.ws.send(chunk);
        } catch (err) {
            console.error('[VoiceSession] PCM send failed:', err);
        }
    }

    // ------------------------------------------------------------------
    // [WakeWordWatch] diagnostics (stt-pipeline-rework investigation)
    // ------------------------------------------------------------------

    _installWatch(audioContext) {
        audioContext.onstatechange = () => {
            console.log(
                `[WakeWordWatch] audioContext state -> ${audioContext.state}`
            );
        };
        const track = this._getTrack();
        if (track) {
            track.onended = () => console.log('[WakeWordWatch] mic track ENDED');
            track.onmute = () => console.log('[WakeWordWatch] mic track MUTED');
            track.onunmute = () => console.log('[WakeWordWatch] mic track unmuted');
            // Chromium fires configurationchange when the browser renegotiates
            // the track (processing flags, channel layout, rate). If the duck
            // coincides with this event, the capture pipeline changed under us.
            if (typeof track.onconfigurationchange !== 'undefined') {
                track.onconfigurationchange = () => {
                    console.log('[VoiceSession][WakeWordWatch] track CONFIGURATION CHANGED: ' +
                        JSON.stringify(track.getSettings()));
                };
            }
        }
        if (navigator.mediaDevices && navigator.mediaDevices.addEventListener) {
            navigator.mediaDevices.addEventListener('devicechange', () => {
                console.log('[VoiceSession][WakeWordWatch] media device change');
            });
        }
        // Immediate in-band markers so RMS anomalies correlate with the
        // exact pipeline event (recording / TTS playback) in the log.
        this.logWatchMarker = (label) => {
            const t = this._getTrack();
            console.log(`[WakeWordWatch] marker=${label} ` +
                `track=${t ? t.readyState : 'null'} mode=${this.mode} ` +
                `turn=${this.turnActive} socket=${this.socketState}`);
        };
        this._watchTimer = setInterval(() => {
            const enabled = this.config
                && this.config.get('wakeword.debugWatch', false);
            if (!enabled) return;
            const track = this._getTrack();
            const sent = this._framesSent - this._watchLastFrames;
            this._watchLastFrames = this._framesSent;
            const inRms = (this._nSamples > 0)
                ? Math.sqrt(this._sumSq / this._nSamples) * 32767 : 0;
            const zeroPct = (this._nSamples > 0)
                ? (100 * this._zeroCount / this._nSamples).toFixed(1) : '0.0';
            const maxAbs = ((this._maxAbs || 0) * 32767).toFixed(0);
            this._sumSq = 0; this._nSamples = 0; this._zeroCount = 0;
            this._maxAbs = 0;
            // Track settings: log only when they change (renegotiation detector)
            let settingsInfo = '';
            if (track && typeof track.getSettings === 'function') {
                const s = track.getSettings();
                const sig = JSON.stringify({
                    ch: s.channelCount, sr: s.sampleRate,
                    ec: s.echoCancellation, ns: s.noiseSuppression,
                    agc: s.autoGainControl, vi: s.voiceIsolation
                });
                if (sig !== this._lastSettingsSig) {
                    this._lastSettingsSig = sig;
                    settingsInfo = ` settings=${sig}`;
                }
            }
            console.log('[WakeWordWatch] ' +
                `ctx=${audioContext.state} ` +
                `ws=${this.ws ? this.ws.readyState : 'null'} ` +
                `mode=${this.mode} framesSent(10s)=${sent} ` +
                `inputRMS(10s)=${inRms.toFixed(0)} z%=${zeroPct} max=${maxAbs}` +
                `${settingsInfo} ` +
                `track=${track ? `${track.readyState} muted=${track.muted} enabled=${track.enabled}` : 'null'}`);
        }, 10000);
    }

    _getTrack() {
        if (this._mediaStream) {
            return this._mediaStream.getAudioTracks()[0] || null;
        }
        return null;
    }

    /**
     * Optional: give the session a reference to the media stream so the
     * watch diagnostics can see track health (com-ring owns the stream).
     */
    setMediaStream(stream) {
        this._mediaStream = stream;
    }

    destroy() {
        this.destroyed = true;
        if (this.reconnectTimer) {
            clearTimeout(this.reconnectTimer);
            this.reconnectTimer = null;
        }
        if (this._watchTimer) {
            clearInterval(this._watchTimer);
            this._watchTimer = null;
        }
        if (this.ws) {
            try { this.ws.close(); } catch { /* already closed */ }
            this.ws = null;
        }
        if (this.node) {
            try { this.node.disconnect(); } catch { /* context closing */ }
            this.node = null;
        }
        if (this._silentGain) {
            try { this._silentGain.disconnect(); } catch { /* context closing */ }
            this._silentGain = null;
        }
        this._setSocketState('off');
    }
}

module.exports = VoiceSession;
