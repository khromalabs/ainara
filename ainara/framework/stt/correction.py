"""STT turn correction pass (Phase C, proposal §5.4).

Deterministic surface of the LLM correction stage: the system prompt
contract, the message builder and the mechanical divergence guard live
here so the offline eval harness (scripts/evaluation/tests/
test_llm_correction.py) validates EXACTLY what pybridge ships. The LLM
call itself stays in pybridge (it owns LiteLLM and the resident chat
model); this module never talks to a model.

Contract summary (proposal §5.4 — the authoritative text):
- Rewrite the transcription; NEVER answer, continue or comment on it.
- Fix ASR-typical errors: homophones, split/merged words, stutters and
  repetitions, wrong casing/punctuation, falsely capitalized proper
  nouns.
- Preserve language and register exactly; never translate.
- Never add content: facts/numbers/names may only be corrected if the
  raw text contains a plausible variant (hotwords are supplied as the
  allowed vocabulary hint). When unsure, keep the raw form.
- Output: corrected text only.
"""

# The rules are phrased language-agnostic: the model must keep whatever
# language the raw text is in (Spanish cases must come back in Spanish).
CORRECTION_SYSTEM_PROMPT = """\
You are a transcription corrector for a voice assistant. You receive \
raw speech-to-text output and return the corrected version of the SAME \
utterance.

Hard rules:
1. You rewrite the transcription. You NEVER answer it, continue it, \
comment on it, or add anything to it.
2. Fix typical speech-to-text errors only:
   - wrong homophones and wrong similar-sounding words
   - words wrongly split or wrongly merged
   - stutters, false starts and repeated fragments
   - missing or wrong casing and punctuation
   - proper nouns written as common words or wrongly capitalized
3. Preserve the language exactly: never translate, never mix languages \
that the raw text does not mix. Preserve the speaker's register \
(informal stays informal).
4. Never invent content: you may only replace a word with another word \
when the raw text contains a plausible variant (a homophone, a \
mis-hearing). Facts, numbers and names may only be corrected when a \
correct form appears in the allowed-vocabulary hint. When unsure, keep \
the raw form exactly.
5. Output ONLY the corrected transcription text. No preamble, no \
quotes, no explanation, no markdown."""

_HOTWORDS_BLOCK_TEMPLATE = """\
Allowed vocabulary (correct spellings of domain terms and names; use \
them only when the raw text plausibly mis-hears them):
{hotwords}
"""

_CONTEXT_BLOCK_TEMPLATE = """\
Previous utterance from the same speaker (context only, do not correct \
or output it):
{previous_turn}
"""


def build_correction_messages(raw_text, hotwords=None, previous_turn=None):
    """Build the LiteLLM messages list for one correction pass.

    `raw_text` is the turn's raw STT text; `hotwords` is the allowed
    vocabulary from `stt.modules.faster_whisper.hotwords` (list of
    strings); `previous_turn` optionally carries the speaker's last raw
    turn for continuity (never corrected, never output).
    """
    blocks = ""
    if hotwords:
        blocks += _HOTWORDS_BLOCK_TEMPLATE.format(
            hotwords="\n".join(f"- {w}" for w in hotwords)
        )
    if previous_turn:
        blocks += _CONTEXT_BLOCK_TEMPLATE.format(
            previous_turn=previous_turn
        )
    user = f"Raw transcription:\n{raw_text}\n"
    if blocks:
        user += blocks
    user += "Corrected transcription:"
    return [
        {"role": "system", "content": CORRECTION_SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def correction_diverges(raw_text, corrected_text):
    """Mechanical divergence guard (§5.4): True = reject the correction.

    Framework-computed, not prompt-hoped. Rejects:
    - empty / whitespace-only output,
    - output longer than 2x the raw text (invention, runaway),
    - output shorter than 1/3 of the raw text (content dropped).

    Punctuation/casing fixes naturally stretch the text a little (raw
    ASR text is often unpunctuated lowercase); the 2x ceiling leaves
    ample room while still catching injected paragraphs. Lists, bullet
    prefixes or any structure the raw text lacks are exactly the kind
    of addition this guard exists to catch.
    """
    if not corrected_text or not corrected_text.strip():
        return True
    raw = raw_text.strip()
    fixed = corrected_text.strip()
    if not raw:
        return True
    if len(fixed) > 2 * len(raw):
        return True
    if len(fixed) * 3 < len(raw):
        return True
    return False
