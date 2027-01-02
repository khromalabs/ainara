# Proposal: templates move to `resources/templates/`

**Status:** Idea — pending, not scheduled. Small, single-session refactor.
**Author:** Rubén Gómez
**Date:** 2027-01-01
**Related:** `docs/architecture/contracts.md` (the declarative-artifact
doctrine this aligns with); landed alongside it:
`resources/contracts/` as the contracts home.

---

## 1. Motivation

Declarative artifacts now have a settled pattern: flat, dot-namespaced
data files under `resources/`, with owning code that loads, enforces and
serves them. Contracts already live there
(`resources/contracts/<owner>.<name>.yml`). Prompts and projection
skeletons are the same kind of artifact — declarative content consumed
by code — but live inside the Python package at `ainara/templates/`,
the only long-form content surface outside `resources/`.

Moving them under `resources/templates/` completes the picture:

- **One home for all declarative data**: `resources/` becomes the
  authoritative root (`contracts/`, `templates/`, `bin/`, models, ...),
  mirroring the data/code split of `docs/architecture/contracts.md` §1.
- **Frozen builds get simpler**: PyInstaller bundles `resources/`
  wholesale (`scripts/pyinstaller/servers.spec`), so the explicit
  `ainara/templates` datas entry (currently required because the
  directory sits inside the package) disappears.
- **Zero convention change**: filenames keep the
  `<owner>.<component>.<purpose>.mu` dot-namespacing (`framework.*`,
  `bureau.*`), flat — no subdirectories. The dot namespace is what keeps
  everything findable without deep directory digging; it is the same
  convention contracts use and it stays.

## 2. Design

- `ainara/templates/*.mu` → `resources/templates/*.mu` (git mv,
  filenames untouched).
- `TemplateManager`'s default `template_dir` resolution changes from
  package-relative (`dirname(dirname(__file__))/templates`) to the
  resources root, with the same candidate-path pattern the other
  resource loaders use (`sys._MEIPASS/resources/templates` for frozen
  builds, repo-root-relative from `__file__`, cwd variants as fallback).
- Nothing else changes: all construction sites call `TemplateManager()`
  with the default dir (12 sites: chat_manager, deep_recall,
  green_memories, agent/core, orakle_middleware, matcher/llm,
  notifications, topic_profile, pybridge, bureau/server,
  bureau/plan_schema), and template render *names* are filename-derived,
  so they survive the move untouched.

## 3. What must not break

- **Render names**: every `render("framework.chat_manager.system_prompt", ...)`
  call resolves by filename stem — unchanged.
- **Frozen builds**: verify `resources/templates` lands in the PyInstaller
  bundle via the wholesale resources entry (drop the dedicated templates
  entry in the same change) and that `_MEIPASS` resolution works.
- **The honesty tests**: `scripts/test_plan_schema.py` exercises the
  manual skeleton (`bureau.plan.manual.mu`) end-to-end; it failing at
  import/run time is the tripwire for a bad path.
- **The `os.makedirs` side effect**: `TemplateManager.__init__` creates
  the directory if missing — after the move it would silently create an
  empty `resources/templates/` if the path were wrong, masking the real
  failure. Prefer failing loud (no makedirs for the default dir, or keep
  makedirs but add the missing-file tripwire the tests already provide).

## 4. Migration steps

1. `git mv ainara/templates resources/templates`.
2. Update `TemplateManager` default-dir resolution (one place) with the
   `_MEIPASS`/`__file__`/cwd candidate pattern.
3. Drop the `ainara/templates` entry from `scripts/pyinstaller/servers.spec`.
4. Run `scripts/test_plan_schema.py` + the chat-manager-dependent tests;
   smoke-run Polaris once (the system prompt renders through the same
   loader).
5. Update the pointers: `contracts.md` §1 table row, any doc referencing
   `ainara/templates`.
6. Delete this proposal (folded into `contracts.md` §1, which becomes
   the durable statement of the layout).
