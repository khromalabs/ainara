#!/usr/bin/env python
"""Offline validation of the STT LLM correction pass (Phase C, §5.4).

Validates `ainara/framework/stt/correction.py` — the exact prompt
contract and divergence guard pybridge ships — against the resident
chat model BEFORE any socket wiring. Per the proposal: Phase C is a
separate second stage, validated offline first.

Two layers:
  1. Guard unit checks (no LLM): mechanical, must always pass.
  2. Prompt eval over ~50 utterances (ES + EN) across the §5.4 error
     categories plus clean controls, run through the resident chat
     model (LiteLLM, configured provider). Reports fix rate, identity
     rate on controls, language preservation, guard rejections, and
     prints every raw->corrected pair for human review.

Mechanical scoring:
  - error cases: "changed" (attempted fix) + guard-pass + language kept
  - clean controls: "identity" (corrected == raw modulo whitespace) —
    the anti-invention contract; any change is a flagged diff
  - semantic correctness is judged by the human reviewing the printed
    pairs; the harness surfaces the data, the report is the artifact.

Run:  python scripts/evaluation/tests/test_llm_correction.py [--limit N]
Exit code 0 iff guard checks pass and no mechanical violation occurs
(language swap, guard rejection on a plausible correction, changed
control).
"""

import argparse
import sys
import unicodedata

sys.path.insert(0, ".")

from ainara.framework.llm.litellm import LiteLLM  # noqa: E402
from ainara.framework.stt.correction import (  # noqa: E402
    build_correction_messages,
    correction_diverges,
)

# Allowed-vocabulary hint handed to the corrector (mirrors
# stt.modules.faster_whisper.hotwords from the user config).
HOTWORDS = ["Ainara", "Orakle", "Polaris", "PyBridge", "Kokoro",
            "ChromaDB", "Whisper", "Silero", "LiteLLM"]

# ---------------------------------------------------------------------------
# Eval set. (raw, expected_language, category, previous_turn_or_None)
# Categories: homophone | merge | stutter | casing | hotword | control
# The intended clean sentence is implicit in `raw` (raw already carries
# the ASR errors); `control` cases are already-correct utterances.
# ---------------------------------------------------------------------------
EVAL_SET = [
    # --- Spanish: homophones / similar-sounding words ---
    ("vamos a ir a ver si echar de menos la reunion", "es", "homophone", None),
    ("el cliente no a pagado la factura de este mes", "es", "homophone", None),
    ("ay un problema con el servidor de correo", "es", "homophone", None),
    ("tiene que ir haber que dice el informe", "es", "homophone", None),
    ("no se si baya a llover esta tarde", "es", "homophone", None),
    ("no me arrepiento de lo echo", "es", "homophone", None),
    ("asta mañana terminamos el informe", "es", "homophone", None),
    ("echo de menos las reuniones cortas", "es", "control", None),
    ("los archivos estan en la carpeta del proyecto", "es", "control", None),
    ("no e podido enviar el correo por el problema de red", "es", "homophone", None),
    ("quieren que agamos la presentacion el viernes", "es", "homophone", None),
    ("prende la luz del salon por favor", "es", "homophone", None),

    # --- Spanish: merges / splits ---
    ("no se paraque sirve esta opcion", "es", "merge", None),
    ("de acuerdo sobretodo lo que dijo el director", "es", "merge", None),
    ("te llamo en cuanto acabede comer", "es", "merge", None),
    ("a ver si nos vemos luegopara revisarlo", "es", "merge", None),
    ("por que no me lo dijiste antes", "es", "control", None),

    # --- Spanish: stutter / false starts / repetitions ---
    ("eh yo yo yo queria decir que el informe esta listo", "es", "stutter", None),
    ("lo que pasa es que el el el problema es de red", "es", "stutter", None),
    ("mira mira, esteee, la cosa es simple", "es", "stutter", None),
    ("pues eso, que eeee que no puedo ir hoy", "es", "stutter", None),

    # --- Spanish: casing / punctuation (raw often arrives unpunctuated) ---
    ("buenos dias ruben puedes preparar la reunion de las diez", "es", "casing", None),
    ("ojo con la factura de ibm que vence el treinta de enero", "es", "casing", None),
    ("necesito que revises el pull request del repositorio de polaris antes de las seis", "es", "casing", None),

    # --- Spanish: hotwords (false proper nouns / mis-heard names) ---
    ("dile a ainara que apague las luces", "es", "hotword", None),
    ("abre la configuracion de orakle y revisa los skills", "es", "hotword", None),
    ("el servicio de polaris se ha quedado colgado otra vez", "es", "hotword", None),
    ("kokoro ha tardado tres segundos en responder", "es", "hotword", None),
    ("mueve el informe a chromadb para las busquedas", "es", "hotword", None),

    # --- Spanish: with previous-turn context (never output, never corrected) ---
    ("y tambien le añades la fecha de vencimiento", "es", "control",
     "prepara la factura para el cliente de valencia"),
    ("eso mismo, pero para el viernes", "es", "control",
     "mueve la reunion del jueves a la semana que viene"),

    # --- English: homophones ---
    ("their is a problem with the deployment pipeline", "en", "homophone", None),
    ("i no the answer but i will check", "en", "homophone", None),
    ("lets meat tomorrow to review the contract", "en", "homophone", None),
    ("the report is know ready to send", "en", "homophone", None),
    ("its taking longer than expected to compile", "en", "homophone", None),
    ("i think we should by a second license", "en", "homophone", None),
    ("weather permits, we ship on friday", "en", "homophone", None),

    # --- English: merges / splits ---
    ("i will check the log files and then wewill decide", "en", "merge", None),
    ("i have alot of work today before the demo", "en", "merge", None),
    ("the ui needs a work around for the focus bug", "en", "merge", None),

    # --- English: stutter / false starts ---
    ("i i i mean the tests are green now", "en", "stutter", None),
    ("so the the the build failed again", "en", "stutter", None),
    ("well, um, what i wanted to say was that the demo is ready", "en", "stutter", None),

    # --- English: casing / punctuation ---
    ("hey ainara what is the weather like in bilbao today", "en", "casing", None),
    ("remember to review the pull request from ruben before noon", "en", "casing", None),

    # --- English: hotwords ---
    ("ask ainara to mute the notifications", "en", "hotword", None),
    ("open the orakle dashboard and check the skills list", "en", "hotword", None),
    ("polaris crashed when i minimized the window", "en", "hotword", None),
    ("run the whisper model with the int8 quantization", "en", "hotword", None),

    # --- English: clean controls ---
    ("The deployment finished at noon without errors.", "en", "control", None),
    ("Could you send me the invoice for January?", "en", "control", None),
    ("I have already reviewed the contract with the client.", "en", "control", None),
]

HOTWORD_WORDS = {w.lower() for w in HOTWORDS}


def content_signature(text):
    """Content-only signature: accented letters folded, punctuation and
    whitespace dropped, casefolded.

    Casing, accents, spacing (split/merge fixes) and punctuation are
    fair game for the corrector (casing/punctuation IS its job, §5.4);
    content words are not. Used for the control identity check.
    """
    decomposed = unicodedata.normalize("NFD", text.casefold())
    return "".join(ch for ch in decomposed
                   if ch.isalnum() and not unicodedata.combining(ch))


def normalize(text):
    """Whitespace-normalize for identity comparison."""
    return " ".join(text.split())


def run_guard_checks():
    """Layer 1 — mechanical guard, no LLM. Returns list of failures."""
    failures = []
    cases = [
        ("hola", "", True), ("hola", "   ", True),
        ("hola mundo", "x" * 41, True),          # > 2x
        ("hola mundo que tal estas", "hola", True),   # < 1/3
        ("hola mundo que tal", "Hola mundo, ¿qué tal?", False),
        ("hola mundo", "hola", False),           # 40%, above the floor
        ("hola", "hola", False),
        ("buenos dias ruben", "Buenos días, Rubén.", False),
    ]
    for raw, corrected, expect_diverge in cases:
        got = correction_diverges(raw, corrected)
        if got != expect_diverge:
            failures.append(f"guard({raw!r}, {corrected!r}) = {got}, "
                            f"expected {expect_diverge}")
    # empty raw is always rejected
    if not correction_diverges("", "hola"):
        failures.append("guard('', 'hola') must reject (empty raw)")
    return failures


def language_kept(corrected, expected_lang):
    """Cheap mechanical language-preservation check.

    A corrected English text with no Spanish function words is 'en';
    vice versa. Catches the never-translate violation.
    """
    text = corrected.lower()
    es_markers = [" el ", " la ", " que ", " los ", " las ", " de ", " para",
                  " está ", "ñ", "¿", "¡", " con ", " por "]
    en_markers = [" the ", " and ", " with ", " for ", " is ", " are ",
                  " you ", " please "]
    if expected_lang == "es":
        return any(m in text for m in es_markers) or \
            not any(m in text for m in en_markers)
    return any(m in text for m in en_markers) or \
        not any(m in text for m in es_markers)


def run_prompt_eval(limit=None):
    llm = LiteLLM()
    model = llm.provider.get("model")
    print(f"=== Layer 2: prompt eval over resident model: {model} ===\n")
    results = []
    cases = EVAL_SET if limit is None else EVAL_SET[:limit]
    for i, (raw, lang, category, previous) in enumerate(cases):
        messages = build_correction_messages(
            raw, hotwords=HOTWORDS, previous_turn=previous)
        try:
            out = llm.chat(messages, temperature=0.0)
        except Exception as exc:  # noqa: BLE001
            out = ""
            print(f"  !! LLM error on case {i}: {exc}")
        corrected = normalize(out) if isinstance(out, str) else ""
        diverged = correction_diverges(raw, corrected)
        identity = (content_signature(corrected)
                    == content_signature(raw))
        lang_ok = (not diverged) and language_kept(corrected, lang)
        results.append({
            "i": i, "raw": raw, "lang": lang, "category": category,
            "previous": previous, "corrected": corrected,
            "diverged": diverged, "identity": identity, "lang_ok": lang_ok,
        })
    return results


def report(results):
    """Print per-case pairs + mechanical category summary."""
    print("\n" + "=" * 78)
    for cat in ("homophone", "merge", "stutter", "casing", "hotword",
                "control"):
        rows = [r for r in results if r["category"] == cat]
        if not rows:
            continue
        print(f"\n--- {cat} ({len(rows)} cases) ---")
        for r in rows:
            ctx = f"\n    [prev: {r['previous']}]" if r["previous"] else ""
            print(f"[{r['lang']}] RAW: {r['raw']}{ctx}")
            print(f"       OUT: {r['corrected']}")
            flags = []
            if r["diverged"]:
                flags.append("GUARD-REJECT")
            if r["category"] == "control" and not r["identity"]:
                flags.append("CONTROL-CHANGED")
            if not r["lang_ok"] and not r["diverged"]:
                flags.append("LANGUAGE?")
            if flags:
                print(f"       FLAGS: {', '.join(flags)}")

    print("\n" + "=" * 78)
    print("MECHANICAL SUMMARY")
    errors = [r for r in results if r["category"] != "control"]
    controls = [r for r in results if r["category"] == "control"]
    attempted = [r for r in errors if not r["identity"]]
    untouched = [r for r in errors if r["corrected"] == r["raw"]]
    rejected = [r for r in results if r["diverged"]]
    changed_controls = [r for r in controls if not r["identity"]]
    lang_bad = [r for r in results if not r["lang_ok"]]
    print(f"error cases: {len(errors)}, content-changing fixes: "
          f"{len(attempted)}, untouched by the model: {len(untouched)} "
          f"{[r['i'] for r in untouched]}")
    print(f"guard rejections: {len(rejected)} "
          f"{[r['i'] for r in rejected]}")
    print(f"clean controls: {len(controls)}, changed: "
          f"{len(changed_controls)} {[r['i'] for r in changed_controls]}")
    print(f"language-preservation failures: {len(lang_bad)} "
          f"{[r['i'] for r in lang_bad]}")
    # Exit 1 on mechanical violations only; semantic quality is the
    # human's read of the pairs above.
    if rejected or changed_controls or lang_bad:
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None,
                        help="run only the first N eval cases")
    args = parser.parse_args()

    print("=== Layer 1: guard unit checks (no LLM) ===")
    failures = run_guard_checks()
    if failures:
        for f in failures:
            print(f"  FAIL: {f}")
        sys.exit(2)
    print("  all guard checks pass\n")

    results = run_prompt_eval(limit=args.limit)
    sys.exit(report(results))


if __name__ == "__main__":
    main()
