# The Ainara contract system

This page is the normative statement of what a **contract** is in the
Ainara framework: a declarative artifact that gives an authoritative
format to a framework concept, plus the owning code that enforces and
serves it. Contracts are the framework's way of saying "this is the
format, there is exactly one copy of this truth, and here is what
checks it".

## 1. The data/code split

The framework keeps declarative truth OUT of Python modules. The same
ideology appears everywhere:

| Kind of content | Home |
|---|---|
| Prompts | `ainara/templates/*.mu` (Mustache; pending move to `resources/templates/` — see `docs/proposals/templates-to-resources.md`) |
| Format-manual skeletons | `ainara/templates/*.mu` (e.g. `bureau.plan.manual.mu`) |
| Config format | `resources/contracts/framework.config.yml` |
| Connector interfaces | `resources/contracts/connectors.*.yml` |
| Conductor plan format | `resources/contracts/bureau.plan.yml` |
| Skill UI components | `_components/<Class>/` (index.html, script.js, style.css) |

A module that embeds long strings or data structures is a mix of
responsibilities and WILL drift from the truth it claims to restate.
Contracts follow the rule: **content lives in files; code consumes it.**

## 2. Anatomy of a contract

Every contract has exactly four parts. All four are REQUIRED.

1. **The data file** — under `resources/contracts/`, named
   `<owner>.<name>.yml` (or `.mu` where templating is genuine). The
   filename stem IS the contract id. Content is YAML.
2. **The envelope** — top-level `contract_version` and `owner` keys,
   matching the filename prefix (the prefix and the envelope are the
   same fact; loaders/tests check the agreement). Dialects tolerate the
   envelope keys as unknown keywords (JSON Schema draft-07 validators
   and OpenAPI tooling both ignore them).
3. **The owning code** — the module of the owning component that loads
   the file, enforces it and serves it. Enforcement is code-resident:
   validators, projections and honest-failure behavior live in code,
   never in the data file and never in prompt text.
4. **The honesty mechanism** — a test that verifies the contract against
   reality (the real parser, the real validator, the real runtime). A
   contract without a mechanism that checks it against what the code
   actually does is just documentation. Reference implementation:
   `scripts/test_plan_schema.py`.

### Serving

The owning component serves its contract mechanically over REST, so all
consumers (skills, authoring agents, docs) read the SAME verified
artifact. Reference: Bureau's `GET /v1/conductor/plans/schema`
(`plan_schema.get_plan_schema()`).

### Consumers and projections

One contract, many projections, one authority:

- **Validators** consume the machine-checkable parts (key sets, types,
  required fields) and DERIVE their checks from the contract, so
  extending the contract extends the checks.
- **LLMs** (authoring agents, selection prompts) consume generated
  projections compiled mechanically from the contract — the manual, the
  capability digest pattern (`framework/capability_digest.py`). A
  projection cannot state something the contract does not; this is the
  same principle as the "nothing pre-recorded" rule, applied to
  format knowledge.
- **Humans** read the contract file and the doctrine pages that
  reference it.

### Dynamic facts

Facts the runtime derives from code (e.g. the plan contract's built-in
static roots) are injected by the owning code at load time, at a
documented token in the data file — never restated in the file, never
computed in the projection. The loader is the injection point; contract
files stay pure static data.

Projections rendered as Mustache templates (e.g. the plan manual via
`templates/bureau.plan.manual.mu`) need RAW tags (triple-mustache):
pystache HTML-escapes by default, and contract content carries quotes,
block scalars and `{{$...}}` binding syntax. Substituted values are
never re-parsed by Mustache, so bindings inside them are safe — the
only hazard is literal `{{$...}}`-shaped text IN the skeleton file
itself (including inside `{{! comments }}`, where the first `}}` closes
the tag): don't write it. Contract DATA files are deliberately not
Mustache-rendered at all — loader injection has no escaping hazards.

## 3. Current registry

| Contract id | File | Owner | Enforced by | Honesty test |
|---|---|---|---|---|
| `framework.config` | `framework.config.yml` | framework | `framework/config.py` (Draft7Validator at load) | config load path itself |
| `connectors.messages` | `connectors.messages.yml` | connectors | `framework/connectors/router.py` (response validation) | connector tests |
| `connectors.channels` | `connectors.channels.yml` | connectors | `framework/connectors/router.py` (response validation) | connector tests |
| `bureau.plan` | `bureau.plan.yml` | bureau | `bureau/plan_schema.py` (`validate_structure()`, draft-time) + `Plan._validate()` (semantic, load-time) | `scripts/test_plan_schema.py` |

Dialects: `framework.config.yml` is JSON Schema (expressed in YAML);
`connectors.*.yml` are OpenAPI 3.0 documents; `bureau.plan.yml` is a
curated format contract. The dialect is the contract's choice; the
envelope, the owning code and the honesty mechanism are uniform.

### Related formats that are NOT contracts (yet)

The skill artifact standard (`docs/architecture/skill-standard.md`) is
a normative contract in prose form. Where its rules become
machine-checkable (reserved names, annotations, structured returns,
front-matter shape), they graduate into a contract data file + checker
following this page — the plan contract is the template.

## 4. Adding a contract

1. Write the data file in `resources/contracts/` with the envelope.
2. Write the owning code: loader, enforcement, serving.
3. Write the honesty test FIRST-RUN proof: it must pass against reality,
   and it must fail if the contract and reality drift apart.
4. Register it in the table above.
5. Naming: owner is the top-level component holding the enforcement
   code (`framework`, `connectors`, `bureau`, ...); a contract that
   later grows satellite files in other languages graduates to a
   directory named after its stem (the `_components/<Class>/` pattern).
