# Proposal: SkillCard — one declaration surface for framework-facing skill facts

**Status:** Draft — design agreed in discussion, not implemented.
**Author:** Rubén Gómez
**Date:** 2027-01-02
**Related:** `docs/architecture/skill-standard.md` (§4.3 class attributes —
the surface this replaces); `ainara/framework/skill.py` (the base class);
`ainara/framework/skill_properties.py` (`_PROPERTIES` mixin); the
enablement doctrine (`orakle-skills.md` Part III); tier audiences
(`orakle-skills.md` Part IV).

---

## 1. Motivation

The framework-facing declaration surface grew organically and now
lives scattered across **three different mechanisms**:

| Mechanism | Members |
|---|---|
| Class attributes | `compound_scope`, `interpretation_template`, `audiences`, `default_schedule`, `enabled_by_default`, `advice`, `matcher_info` (subclass-defined), `ui_mode` |
| Instance attributes set in `__init__` | `self.name`, `self.required_data`, `self.connector_manager` |
| `_PROPERTIES` mixin | wizard-exposed configuration |

The boundary between "the framework consumes this" and "the skill's
own logic uses this" is purely conventional. Concrete warts:

1. **`hiddenCapability`** — camelCase in an otherwise snake_case
   surface.
2. **`self.name` is a framework fact the framework gets wrong.** The
   base sets it to the class name (`AssistantPlanConductor`), and every
   skill manually corrects it in its own `__init__`
   (`self.name = "plan_conductor"`) because the capability id derives
   from it. User skills already get namespace-path derivation; core
   skills never did.
3. **Class-vs-instance inconsistency.** `default_schedule` is declared
   twice (class attr + re-defaulted instance attr); `required_data` is
   framework-facing but instance-set, so discovery cannot see it
   before instantiation while its peers are class-level.
4. **No structural boundary.** Nothing prevents a future contributor
   from adding a new magic attribute the framework half-notices.

## 2. Design — the Card (option A, with a central reader)

One declaration object on the base class:

```python
from ainara.framework.skill import Skill, SkillCard

class AssistantPlanConductor(Skill):
    card = SkillCard(
        matcher_info="Use this skill to RUN a named ...",
        audiences=("conversation",),
        default_schedule={"trigger": "interval", "minutes": 1, ...},
    )

    def run(self, ...): ...
```

`SkillCard` is a frozen dataclass in `framework/skill.py` bundling
every framework-facing declaration with safe defaults:
`matcher_info`, `ui_mode`, `audiences`, `compound_scope`,
`interpretation_template`, `enabled_by_default`, `default_schedule`,
`advice`, `hidden` (renamed from `hiddenCapability`), `required_data`,
`properties` (absorbing `_PROPERTIES`).

Design properties:

- **Structural boundary.** If the framework consumes it, it is in the
  card; if the skill's logic uses it, it is a plain attribute. Adding
  a framework knob means adding a typed, documented card field — one
  place — instead of inventing a new magic attribute.
- **Zero OOP machinery.** It is data: no metaclass, no descriptors,
  no ABC changes. The pill metaphor keeps its vocabulary: annotations
  are the form fields, the docstring is the manual, the card is the
  packaging label.
- **One access seam.** All framework consumers (discovery, capabilities
  manager, wizard, scheduler, digest) read through a single resolver —
  conceptually `Skill._declaration(cls)` (option C) — which returns the
  card. Consumption consolidates even during migration.

### Rejected: nested `Meta` class (option B)

Lighter-looking, but nested classes do not inherit: every skill would
need `class Meta(Skill.Meta): pass` boilerplate or silently lose all
defaults. Worse than it looks.

## 3. Migration (incremental, legacy-fallback discipline)

1. **Card + resolver.** Add `SkillCard` and the resolver; the resolver
   reads `cls.card` when declared, else falls back to the legacy
   attributes (the same fallback discipline as config-key renames).
   No skill changes; everything green.
2. **Migrate the declarations.** Skills move their framework facts
   into `card` (mechanical, one skill at a time is fine — the
   fallback keeps mixed states valid). `_PROPERTIES` folds in as
   `card.properties`. Standard §4.3 rewritten around the card; the
   legacy attribute rows become the migration note.
3. **Derive ids; delete the warts.** Core-skill capability ids derive
   from the namespace path (same rule as user skills:
   `assistant/plan_conductor.py` → `assistant_plan_conductor`), and
   the per-skill `self.name = "..."` overrides die.
   `hiddenCapability` → `card.hidden`. `required_data` moves to the
   card (discovery sees it pre-instantiation). The doubled
   `default_schedule` default collapses.
4. **Enforce.** Unknown framework-facing attribute names on a Skill
   subclass trigger a discovery warning (catches new magic-attribute
   drift early). Framework internals (`_ainara_initialized`,
   `connector_manager` wiring) stay instance-level — they are not
   declarations.

## 4. Deliberately NOT this proposal

- Not a validation framework for card *values* beyond what discovery
  already validates (audience values, `ui_mode` fail-closed, schedule
  shape) — the card changes the declaration surface, not the rules.
- No metaclass-based auto-registration or decorator API — the plain
  `card = SkillCard(...)` assignment is the whole mechanism.
- No per-action or per-audience card variants (rejected alongside
  action-level audience filtering — `orakle-routing.md`, "Tier
  audiences").

## 5. Non-goals / future

- Nexus app skills follow the same card contract once core migrates
  (payload composition already reads the same surface).
- If the wizard later needs richer per-field metadata (help text,
  grouping), card fields grow — the point of the card is that growth
  has one home.
