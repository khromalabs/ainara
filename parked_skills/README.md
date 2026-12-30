# Parked core skills

Non-operative holding area for core skills awaiting review and/or refactor.
This directory is deliberately OUTSIDE the Python package:

- **Not discovered** — `CapabilitiesManager` scans only
  `ainara/orakle/skills/`, so parked skills generate no capability
  payloads, appear in no routing menu and never reach the wizard.
- **Not shipped** — PyInstaller bundles the `ainara` package; a
  repo-root directory is not packaged.
- **Not importable** — parked code is reference material, not a
  library. Relative imports only work again once the file returns to
  its original location.

The structure mirrors `ainara/orakle/skills/` so a return move is a
plain `git mv` back into the same category path, restoring the
original capability id (`system_finder`, `system_applauncher`,
`code_intelligence`) with no downstream renames.

## Why a directory and not deletion

Every skill here was judged to fail the current core bar (skills must
be deterministic pills — no LLM loop inside `run()`, see
`docs/architecture/skill-standard.md`) but to carry a capability idea
worth rethinking, not discarding. Parking keeps the material visible
and out of the routing path until that rethink happens. A parked skill
is debt with a name — it must never become a permanent residence:
either it returns refactored, or it is deleted.

## Contents and debt notes

- `system/finder.py` (+ `finder_backends/`, used only by finder) —
  natural-language file search. The mechanical backends (recoll,
  custom) are fine; the embedded `parse_query` LLM call violates the
  no-LLM-loop rule. Return path: structured parameters filled by the
  selection layer via `Annotated` descriptions (and possibly a
  `Literal` of backends), mechanical search beneath.
- `system/applauncher.py` — app launching by name. Accessibility-
  critical capability ("open Chrome" for users who cannot use a mouse).
  Same violation: embedded `parse_query` LLM call. Return path: app
  name as an annotated parameter with a `Literal` rebuilt at
  `__init__` from the installed-apps scan.
- `code/intelligence.py` (+ `lib/neovim.py`, `lib/parser.py`, used
  only by intelligence) — LLM-assisted code editing with Neovim/
  tree-sitter context. A genuinely good idea ("code with Ainara's live
  help") that did not work well in practice. Return path: as a
  build-time flow it belongs to the agent tier (Bureau routine on
  `framework/agent/core.py`), not to a skill — same target shape as
  the skillbuilder migration. Requires the routine-trigger contract
  first.

## Related state

- `resources/config.schema.json` still declares the `smart_finder`
  config key; harmless while the skill is parked and restored with it.
  Remove it only if the skill is deleted for good.
- The routing benchmark fixture
  (`scripts/evaluation/routing_benchmark/fixtures/registry.json`) is a
  snapshot of a live registry and still contains the parked ids; the
  benchmark fails loudly on the mismatch until the snapshot is
  refreshed from a running Orakle (`runner.py --snapshot ...`).
- `requirements.in` / `requirements.txt`: `pynvim` and the
  `tree-sitter` family were parked with `code/` and are removed from
  both files. Re-add them only when `code/` returns.
