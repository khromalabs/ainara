// Ainara AI Companion Framework Project
// Copyright (C) 2025 Rubén Gómez - khromalabs.org
//
// This file is dual-licensed under:
// 1. GNU Lesser General Public License v3.0 (LGPL-3.0)
// 2. Commercial license
// (see the repo LICENSE files; this notice is preserved in all copies)

/**
 * PCM capture AudioWorklet processor (stt-pipeline-rework A2).
 *
 * Replaces the deprecated ScriptProcessorNode + JS downsampleBuffer wake
 * word path and the MediaRecorder webm capture: posts raw float32 mono
 * chunks at the AudioContext's native rate to the main thread, which
 * streams them over the unified /audio WebSocket. No client-side
 * resampling (decimation without low-pass) — the server resamples with
 * soxr, killing the aliasing bug.
 *
 * Runs in the AudioWorkletGlobalScope: `sampleRate` is a global provided
 * by the engine. Messages are transferred zero-copy (the input buffer is
 * engine-owned and reused, hence the copy before transfer).
 */
class PCMCaptureProcessor extends AudioWorkletProcessor {
    constructor(options) {
        super();
        const opts = (options && options.processorOptions) || {};
        // ~100ms of audio per message by default: small enough for wake
        // word latency (openWakeWord buffers internally), large enough to
        // keep WebSocket message overhead negligible
        this.chunkSamples = opts.chunkMs
            ? Math.round(sampleRate * opts.chunkMs / 1000)
            : Math.round(sampleRate / 10);
        this.buffer = new Float32Array(this.chunkSamples);
        this.filled = 0;
    }

    process(inputs) {
        const input = inputs[0];
        if (!input || !input[0] || input[0].length === 0) {
            return true;
        }
        const channel = input[0];
        let i = 0;
        while (i < channel.length) {
            const n = Math.min(
                channel.length - i,
                this.chunkSamples - this.filled
            );
            this.buffer.set(channel.subarray(i, i + n), this.filled);
            this.filled += n;
            i += n;
            if (this.filled === this.chunkSamples) {
                const chunk = this.buffer.slice(0);
                this.port.postMessage(chunk, [chunk.buffer]);
                this.filled = 0;
            }
        }
        return true;
    }
}

registerProcessor('pcm-capture-processor', PCMCaptureProcessor);
