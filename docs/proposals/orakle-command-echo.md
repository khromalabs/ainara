# Orakle command echo: countering long-context Orakle amnesia on instruction-weak models

**Status:** Draft — stage 1 implemented behind `orakle.context.command_echo`
(default `false`), under field evaluation
**Author:** Rubén Gómez
**Date:** 2026-12-30
**Related:** `docs/architecture/orakle-skills.md`, `docs/architecture/orakle-routing.md`,
`framework/utils.py` (command-trace doctrine), `ainara/framework/chat_manager.py`
(system_hint PHASE 1), `ainara/framework/orakle_middleware.py` (trace record builder).

---

## 1. Symptom and diagnosis

On glm-5.3-flashx (only model observed so far), Orakle usage degrades as the
conversation window grows: the model narrates the intent in prose and never
emits a tag, or claims having executed. Executing `/compact` (which flattens
the window) restores correct behavior instantly.

The instructions are NOT missing — the system prompt teaches the full tag
format (top of window) and the per-turn `ORAKLE REMINDER` restates it
(bottom of window). The failure is therefore not a knowledge defect but a
salience contest between two signals:

1. **Behavioral precedent in the window beats instructions.** Executed
   commands are stripped from history at prompt-build time (the imitable-token
   doctrine, `framework/utils.py`), so every assistant turn the model sees is
   plain prose. The strongest pattern in a grown window is "responses in this
   conversation look like prose" — in-context pattern completion outweighs
   thin instruction text at both ends. Stripping the records trains the wrong
   behavior all session long.
2. **The window grows to the full advertised limit.** `trim_context` targets
   the model's advertised context window with no effective cap; the
   middleware-side `orakle.context.effective_window_cap` (issue #37) only
   governs middleware budgets, not chat-history trimming. The conversation
   enters the lost-in-the-middle degradation zone and stays there until a
   manual `/compact`.

`/compact` works because it attacks both mechanisms at once: it destroys the
prose-precedent pattern and shrinks the window below the degradation zone.

## 2. Design principles shared by all stages

- **The imitable-token doctrine is never relaxed.** `_orakle_command_trace_` /
  `_orakle_loading_signal_` markers stay strictly non-model-visible. What
  becomes model-visible (when enabled) is the *original XML command form* —
  the format we want imitated.
- **Persistence stays untouched.** The chat record keeps the mechanical pills;
  Polaris renders from the stored records; GREEN corpora and summaries keep
  stripping. Any model-visible reference is compiled per turn, never written
  into history.
- **Trim-immune placement.** Exemplars ride the `system_hint` block (injected
  post-trim with a reserved budget), so they survive at any window size —
  inline restoration into historical turns would evaporate exactly when the
  amnesia bites.
- **Facts stay mechanical.** Sizes/counts (elided body length) are
  framework-computed annotations, never model-computed claims.
- **Fail to silence.** Any decode/parse failure drops the exemplar rather
  than surfacing a malformed command.

## 3. Stage 1 — trace `src=` extension + RECENT ORAKLE COMMANDS block (implemented)

**Config:** `orakle.context.command_echo` (boolean, default `false`).

- **Record builder** (`orakle_middleware._command_trace_chunk`): when enabled,
  the trace record gains a trailing `|src=<base64>` field carrying the
  reconstructed command `<orakle query="{intent}">{body}</orakle>`. Base64 is
  newline-free and pipe-free, so the single-line record and every line-based
  parser survive intact. Bodies above 100 chars are elided in the payload with
  a mechanical annotation (`…[body elided: was N chars]…`). Records for
  failed/guardrailed attempts never carry `src`.
- **Parser** (`framework/utils.parse_command_trace_sources`): decodes `src`
  fields from trace record lines; validation requires the decoded payload to
  start with `<orakle` and end with `</orakle>` — anything else (including a
  facts field that happens to collide with the `src=` key) is skipped.
- **Hint block compiler** (`chat_manager` PHASE 1): scans the persisted
  history for trace records, takes the last 3 decoded commands (oldest to
  newest) and appends:

  ```
  RECENT ORAKLE COMMANDS — executed by you this session (oldest to newest),
  shown as a usage reference. Oversized bodies appear with an elision
  marker: never emit that marker, always pass the full actual data.
  <orakle query="search web">latest local AI advancements</orakle>
  ```

  The elision convention is taught in the block itself (one line, only when
  the block is present) — the ambiguity the model could otherwise infer from
  a placeholder is named, per the "teach, don't make it guess" principle.

**Evaluation plan:** run glm-5.3-flashx with the flag on for a few days. If
the amnesia is gone, stage 1 stands as the fix. If not, escalate through the
stages below.

## 4. Future stages (NOT implemented — deliberately, one at a time)

### Stage 2 — `requires_orakle_command` classifier, telemetry mode
A parallel classifier analyzes the user request (+ recent window — follow-ups
like "yes, do it" need history) and returns a boolean. Post-stream, a regex
over the pre-persistence answer mechanically detects a miss (flag=true, no
tag emitted). Telemetry only at first: counters per model/session. This
converts the auto-compact trigger from a proxy (execution count) into a
direct measurement of the disease (detected misses). Candidate backbone:
reuse the existing matcher infrastructure on the raw request at turn start.

### Stage 3 — per-model effective window cap for chat-history trim
`trim_context` targets `min(model_window, cap)` via per-model overrides
(`chat.context.model_overrides` keyed by model id). The cap value is derived
from diagnosis: `get_context_usage()` at the moment of an observed failure
converts "fails after ~10 executions" into the causal unit (tokens). The
count-based trigger from the original discussion becomes the *calibration
method*, not the runtime rule.

### Stage 4 — miss-gated auto-compact
When stage 2 telemetry records N detected misses within a session, fire the
same path `/compact` uses (background summary + flatten), reset the counter.
Guards: no compaction mid-flight (active offload/agentic run/consent flow),
hysteresis (minimum turn gap after an auto-compact), silence (mechanical
signal event to Polaris only).

### Stage 5 — classifier prevention mode
The flag injects into the system_hint as a per-turn mechanical fact ("this
turn requires skill execution") — salience boost *before* generation,
specific to the turn, unlike the static REMINDER. False positives cost one
hint line; safe to enable once precision is known from stage 2 telemetry.

### Stage 6 — classifier enforcement mode
Flag=true + prose-only answer → corrective guardrail + regenerate (the
malformed-tag guardrail pattern). Precision-critical: only after stage 2
proves precision on real traffic; a false positive here forces skill calls
onto turns that deserve prose.

## 5. Explicitly rejected alternatives

- **Inline restoration into historical turns** (rewriting stripped records
  back into the assistant's past messages): lives in the trimmable region,
  so exemplars vanish exactly when the window grows; commands inline in
  conversational turns are indistinguishable from prior speech, inviting
  verbatim imitation; token accounting drift.
- **Full verbatim bodies in exemplars**: bodies can be entire files or
  clipboard dumps; window and record bloat.
- **Elided bodies with no teaching line**: the placeholder becomes a format
  the model may imitate — the same amnesia with a different symptom. The
  elision convention must be named, not inferred.
- **A companion `_orakle_command_source_` record**: two records need
  ordering/association; extending the existing trace with a trailing field
  keeps the trail atomic and every existing consumer compatible
  (Polaris's pill regex tolerates trailing fields; its tooltip regex was
  tightened to stop leaking facts/src into the tooltip).
