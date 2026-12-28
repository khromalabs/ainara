"""Stateful streaming Silero VAD (stt-pipeline-rework Phase B).

The batch VAD inside faster-whisper (`faster_whisper.vad.SileroVADModel`)
is stateless per call: it re-runs the whole recording each time and resets
its recurrent state, which is right for filtering a finished array and
wrong for endpointing a live stream. This module wraps the same Silero v5
ONNX sessions that ship inside the faster-whisper package (no new
dependency — the assets and onnxruntime are already installed) into a
frame-by-frame streaming interface:

    vad = SileroStreamVAD()
    for probs in [vad.feed(chunk) for chunk in pcm_chunks]:
        ...  # one probability per complete 512-sample frame @16k

The recurring context (64 samples) and the decoder LSTM state are carried
across `feed()` calls, so probabilities are continuous over the stream;
`reset()` clears both (call on turn boundaries — stale speech dynamics
must never leak into a new dictation turn).

Frames are 512 samples (32 ms @16k), the model's native unit. `feed()`
buffers sub-frame remainders internally and returns probabilities only for
complete frames; buffered remainders survive across calls, so any chunk
size works.
"""

import logging
import os

import numpy as np

logger = logging.getLogger(__name__)

# Silero v5 native frame geometry @16kHz
FRAME_SAMPLES = 512
FRAME_MS = 32.0
CONTEXT_SAMPLES = 64


class SileroStreamVAD:
    """Frame-by-frame Silero v5 speech probability over a live stream."""

    def __init__(self):
        import onnxruntime

        from faster_whisper.vad import get_assets_path

        opts = onnxruntime.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        opts.enable_cpu_mem_arena = False
        opts.log_severity_level = 4
        assets = get_assets_path()
        self._encoder = onnxruntime.InferenceSession(
            os.path.join(assets, "silero_encoder_v5.onnx"),
            providers=["CPUExecutionProvider"],
            sess_options=opts,
        )
        self._decoder = onnxruntime.InferenceSession(
            os.path.join(assets, "silero_decoder_v5.onnx"),
            providers=["CPUExecutionProvider"],
            sess_options=opts,
        )
        self._state = np.zeros((2, 1, 128), dtype="float32")
        self._context = np.zeros((1, CONTEXT_SAMPLES), dtype="float32")
        self._leftover = np.zeros(0, dtype=np.float32)

    @classmethod
    def from_shared(cls, shared: "SileroStreamVAD") -> "SileroStreamVAD":
        """New independent stream state sharing `shared`'s ONNX sessions
        (the sessions are the expensive part and are stateless, so a
        process keeps one loader and clones per-connection streams)."""
        clone = cls.__new__(cls)
        clone._encoder = shared._encoder
        clone._decoder = shared._decoder
        clone._state = np.zeros((2, 1, 128), dtype="float32")
        clone._context = np.zeros((1, CONTEXT_SAMPLES), dtype="float32")
        clone._leftover = np.zeros(0, dtype=np.float32)
        return clone

    def reset(self) -> None:
        """Clear the recurrent state and any buffered audio.

        Call at turn boundaries: stale speech dynamics from a previous
        turn must never bleed into a new one.
        """
        self._state[:] = 0
        self._context[:] = 0
        self._leftover = np.zeros(0, dtype=np.float32)

    def feed(self, pcm: np.ndarray) -> list:
        """Feed 16kHz float32 mono PCM; return one (frame, prob) pair per
        complete 512-sample frame — `frame` is the 512-sample np.ndarray
        the probability refers to (endpointing needs the audio too, to
        transcribe the closed phrase). Sub-frame remainders are buffered
        and carried over to the next call (any chunk size works)."""
        pcm = np.asarray(pcm, dtype=np.float32).ravel()
        if self._leftover.size:
            pcm = np.concatenate([self._leftover, pcm])
        n_frames = pcm.size // FRAME_SAMPLES
        if n_frames == 0:
            self._leftover = pcm
            return []

        # Each model step wants [64 previous samples | 512 frame] = 576.
        # Lay context + frames flat and take 576-wide windows strided by
        # 512: window i = context_i + frame_i (context_i is the tail of
        # frame i-1) — one batched encoder call for the whole chunk.
        frames = pcm[: n_frames * FRAME_SAMPLES]
        raw = np.concatenate([self._context.ravel(), frames.ravel()])
        windows = np.lib.stride_tricks.sliding_window_view(raw, FRAME_SAMPLES + CONTEXT_SAMPLES)[::FRAME_SAMPLES][:n_frames]
        self._context = raw[-CONTEXT_SAMPLES:].reshape(1, CONTEXT_SAMPLES).copy()

        encoder_out = self._encoder.run(None, {"input": windows})[0]
        encoder_out = encoder_out.reshape(n_frames, 128)

        pairs = []
        state = self._state
        for idx, step in enumerate(encoder_out):
            out, state = self._decoder.run(
                None, {"input": step.reshape(1, 128), "state": state}
            )
            pairs.append((frames[idx * FRAME_SAMPLES:(idx + 1) * FRAME_SAMPLES],
                          float(out.flatten()[0])))
        self._state = state

        self._leftover = pcm[n_frames * FRAME_SAMPLES:].copy()
        return pairs
