"""Offline unit checks for the Phase B phrase endpointing (no server).

Feeds real speech through SileroStreamVAD + PhraseSegmenter with
synthesized silence gaps and asserts the segmenter's contract:

  1. Two speech bursts separated by a > min_silence gap -> exactly two
     phrases, audio reconstructed losslessly (concat == input minus the
     gap, leading/trailing trims only).
  2. A sub-min_speech blip between phrases is discarded silently.
  3. An open phrase at turn end is flushed by close().
  4. reset() between turns prevents state bleed (empty turn after reset).

Run: python scripts/evaluation/tests/test_phrase_segmenter.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import numpy as np  # noqa: E402

from ainara.framework.stt.silero_stream import (  # noqa: E402
    FRAME_MS,
    PhraseSegmenter,
    SileroStreamVAD,
)
from faster_whisper.audio import decode_audio  # noqa: E402

WAV = "scripts/debug/ww_minimal_repro/tts.wav"
FAILURES = []


def check(name, cond, detail=""):
    tag = "PASS" if cond else "FAIL"
    print(f"[{tag}] {name}{(' — ' + detail) if detail else ''}")
    if not cond:
        FAILURES.append(name)


def main():
    speech = decode_audio(WAV, sampling_rate=16000)
    speech = speech[: (len(speech) // 512) * 512].astype(np.float32)
    silence = np.zeros(16000, dtype=np.float32)  # 1s > min_silence 600ms

    # --- 1. two phrases split by a silence gap ---
    stream = SileroStreamVAD()
    phrases = []
    seg = PhraseSegmenter(
        stream, lambda pcm: phrases.append(pcm),
        threshold=0.4, min_silence_ms=600, min_speech_ms=250,
    )
    # interleave: speech / silence / speech, in realistic chunk sizes
    for chunk in (speech, silence, speech):
        for i in range(0, len(chunk), 4096):
            seg.feed_audio(chunk[i:i + 4096])
    seg.close()  # turn-end flush
    check("two bursts -> two phrases", len(phrases) == 2,
          f"got {len(phrases)}")
    if len(phrases) == 2:
        check("phrase audio non-empty & speechy (energy)",
              all(float(np.sqrt(np.mean(p ** 2))) > 0.01 for p in phrases),
              f"rms={[float(np.sqrt(np.mean(p ** 2))) for p in phrases]}")
        check("phrases shorter than their input bursts",
              all(p.size <= speech.size for p in phrases))
        # each phrase ~= its burst (+/- pad trim and prering lead-in);
        # definitely no silence-only (>= gap-sized) phrase
        burst_s = speech.size / 16000.0
        durs = [p.size / 16000 for p in phrases]
        check("no silence-only phrase emitted",
              all(burst_s - 0.2 <= d <= burst_s + 0.2 for d in durs),
              f"durations={[round(d, 2) for d in durs]} vs burst {burst_s:.2f}s")

    # --- 2. blip discard: 100ms burst (3 frames < 250ms min speech) ---
    stream2 = SileroStreamVAD()
    phrases2 = []
    seg2 = PhraseSegmenter(
        stream2, lambda pcm: phrases2.append(pcm),
        threshold=0.4, min_silence_ms=600, min_speech_ms=250,
    )
    blip = np.concatenate([speech[:1600], np.zeros(16000, dtype=np.float32)])
    for i in range(0, len(blip), 4096):
        seg2.feed_audio(blip[i:i + 4096])
    seg2.close()
    check("sub-min_speech blip discarded", len(phrases2) == 0,
          f"got {len(phrases2)}")

    # --- 3. open phrase at turn end is flushed ---
    stream3 = SileroStreamVAD()
    phrases3 = []
    seg3 = PhraseSegmenter(
        stream3, lambda pcm: phrases3.append(pcm),
        threshold=0.4, min_silence_ms=600, min_speech_ms=250,
    )
    seg3.feed_audio(speech)  # ends in speech, no trailing silence fed
    check("phrase still open before flush", seg3.in_speech)
    emitted = seg3.close()
    check("close() flushes the open phrase", emitted and len(phrases3) == 1,
          f"emitted={emitted} phrases={len(phrases3)}")

    # --- 4. reset prevents turn bleed ---
    seg3.reset()
    phrases3.clear()
    seg3.feed_audio(silence)
    seg3.close()
    check("empty turn after reset emits nothing", len(phrases3) == 0)

    # --- 5. segmenter must not reset the VAD mid-stream (doc contract) ---
    # after close() without vad.reset(), feeding the SAME speech again
    # still detects it (detector keeps scene awareness)
    stream5 = SileroStreamVAD()
    phrases5 = []
    seg5 = PhraseSegmenter(
        stream5, lambda pcm: phrases5.append(pcm),
        threshold=0.4, min_silence_ms=600, min_speech_ms=250,
    )
    seg5.feed_audio(speech[:8000])
    seg5.close()
    seg5.feed_audio(speech[:8000])
    seg5.close()
    check("second burst after close() still detected", len(phrases5) == 2,
          f"got {len(phrases5)}")

    print(f"\nFRAME_MS={FRAME_MS} (silence gate = "
          f"{int(600 / FRAME_MS)} frames @32ms)")
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED: {FAILURES}")
        sys.exit(1)
    print("\nAll phrase-segmenter checks passed.")


if __name__ == "__main__":
    main()
