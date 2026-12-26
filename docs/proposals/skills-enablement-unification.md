# Proposal: Skills enablement unification — one mechanism, default-off as a framework concept

**Status:** Draft — decisions converged in design discussion 2026-12-26; not yet implemented.
**Related:** Issue #18 (operation authorization policy — rescoped by this proposal, see
`docs/proposals/operation-authorization-policy.md` §8), PR #12 / Issue #12 (skill
builder, first and currently only consumer of a bespoke enable flag), Issue #17
(tiered skills model).

---

## 1. Problem

Two mechanisms currently solve the same idea — "this skill should not run until
the user wants it":

1. **The framework denylist** (`skills.disabled`, list of capability IDs):
   applied at discovery by the capabilities manager; disabled capabilities stay
   loaded (re-enabling is restart-free) but are excluded from the `llm` view —
   routing, the semantic-matcher candidate pool and the scheduler — and fail
   closed on direct execution. The wizard's finish step renders a toggle per
   capability and writes the denylist back through PyBridge.
   Config-schema-backed, uniform, no per-skill code.
2. **skillbuilder's bespoke flag** (`skills.builder.enabled`): checked by hand
   inside `run()`, schema-validated nowhere, no wizard surface, restart
   required to take effect. It predates/ignores the denylist.

Every future powerful skill (file writes, command execution) would otherwise
face the temptation to hand-roll its own flag — the mess compounds.

Separately, some existing core skills are arguably not core (the "would
virtually every user expect it on first run?" test), and dangerous *future*
skills (filewrite, terminal execution) do not exist yet. Both want a way to
ship in the core distribution but **disabled by default**, without disturbing
users who already rely on them.

## 2. Decisions (converged 2026-12-26)

### D1 — One mechanism: the denylist, generalized. Per-skill flags die.

The denylist stays the single enablement mechanism. Default-off becomes a
framework concept instead of a per-skill code trick:

```python
class Skill(...):
    # Factory default only — the effective state is framework-computed from
    # config at discovery (D2). Never read as runtime state.
    enabled_by_default = True
```

Naming note (recorded deliberately): `enabled = False` was rejected — a class
attribute named `enabled` reads as runtime state and conflates default with
state; positive-case naming with the default-ness stated in the name was
chosen (`enabled_by_default`), matching the base-class default `True`.

Effective state at discovery:

```
disabled = (id in skills.disabled)
           or (not skill.enabled_by_default and id not in skills.enabled)
```

### D2 — Two config lists, computed dynamically (not seeded once)

- `skills.disabled` (existing): user's explicit off. Works for anything,
  including default-on skills. Already consumed by the wizard finish step.
- `skills.enabled` (new): user's explicit on — rescues a default-off skill.

Why two lists instead of seeding `skills.disabled` on first run: seeding runs
once, so a later release that marks another skill default-off would be missed
by existing installs. Computing dynamically means new default-off skills land
off for everyone, while both lists always respect past user choices.

### D3 — Migration of the legacy flag (active write-back)

On startup, if the legacy key `skills.builder.enabled` is explicitly `true`,
add the skillbuilder capability to `skills.enabled` and **persist both
changes**: write the updated `skills.enabled` back and remove the legacy key
from the user's `ainara.yaml`. Decision: active migration over silent
ignore-with-fallback — the user base is still small, no "logic trap" (a dead
key silently steering behavior) is left behind, and there is one unified
criterion instead of a permanent legacy fallback path. Idempotent by
construction: after the write-back the legacy key is gone. The
`skills.builder.*` schema entries are removed.

### D4 — Enablement IS the authorization model (for now, possibly for good)

The per-operation `prompt` posture from #18 is **rejected for interactive
use**: in a conversational agent, intent and authorization co-occur in the
same utterance — "rename these files" IS the per-operation consent. A consent
card on top adds friction exactly when routing worked, and trains dismissal
(consent fatigue). Enablement is **standing consent**; the utterance is
**per-operation consent**.

Residual risks, named honestly (accepted, and mitigated by existing design
rather than by auth):

- **Routing errors** (user consents to the intent, agent misroutes wider):
  mitigated by deterministic mechanical skills, honest semantic contracts and
  routing quality — not by confirmation dialogs, which rubber-stamping
  defeats anyway.
- **Untrusted content** (a web page steering a powerful skill): same
  mitigation set. Enablement and per-op prompts are equally blind to it.

### D5 — #18 rescoped to three cheap items

1. **Advice vocabulary** — author-written per-skill
   `advice: Optional[str]` (concrete, mechanical, honest: "generates
   Python code and writes it into your skills directory when you ask for new
   abilities", not "may be dangerous"). Naming: "risk" was rejected as too
   strong — the field is plain guidance for the enabling decision, and the
   name says just that: `advice`. Consumed by the wizard (D6) and
   available to any future policy consumer.
2. **Audit trail** — mechanical, no-friction record of which skill
   wrote/moved/ran what. Zero consent fatigue; makes "allowed, period"
   *recoverable*: when something goes wrong the user can inspect what happened
   and disable the skill. Highest value-per-cost item in this rescoped scope.
3. **Agent-tier rule** — default-off skills do not enter Bureau blueprint
   `allowed_skills` by default. Rationale: the conversational consent model
   breaks exactly there — a scheduled routine has no utterance, hence no
   consent event. Exclusion is structural curation, not a mechanical prompt.

### D6 — Wizard disclosure (when the UX lands): the app-store permissions model

Default-off skills appear in the finish step under a visually distinct group —
**"Off until you enable them"** — with one honest group sentence ("These skills
can make changes beyond reading: writing files, running commands, generating
and installing code") and the per-skill `advice` one-liner, rendered as a
slightly highlighted note next to the skill. Toggling is a
normal toggle: **no modal, no "I understand" checkbox, at setup or later**.
Rationale: at first run the user has zero context, so a consent ceremony buys
friction without comprehension; the risk only becomes concrete at use time,
and use-time is covered by D4 (utterance consent) rather than by setup
friction. Generic danger language is banned; only concrete consequences.

### D7 — Invisibility over refusal

A disabled skill is simply **not visible**: it leaves the `llm` view, so the
assistant never sees it, never selects it, never explains anything about it —
no crafted refusal copy exists anywhere (the bespoke skillbuilder
enable-instructions message is deleted with its gate). Direct execution
still fails closed mechanically (a safety property, not UX), answering with
the generic framework error; no special messaging is built.

## 3. Sequencing

- **Now (plumbing, no #18 dependency):** D1–D3 + D7 — base-class attribute,
  `skills.enabled` list, denylist computation, skillbuilder conversion,
  active legacy migration. Plus the two phase-1 items agreed for
  correctness: `enabled_by_default` exposed in the capabilities payload
  (properties/full views), and a minimal finish-step fix so default-off
  capabilities render unchecked (checkbox computed from the *effective*
  state — today it would lie, showing them checked). Visual treatment is
  still deferred to D6.
- **With/after the #18 rescope:** D5 items and D6 wizard treatment, consuming
  the same classification vocabulary so the schema is designed once.

## 4. Non-goals

- **No sandboxing** — local-first; the user is the authority (recorded
  principle, inherited from #18).
- **No per-operation consent UI** in interactive use (rejected by D4). If a
  future threat model changes this, it changes #18, not the enablement layer.
- **No distribution coupling** — "some of these skills are not really core"
  is a Nexus-tier question, deliberately decoupled: default-off inside core
  costs zero routing bloat (disabled caps leave the matcher pool); demotion
  to Nexus can happen later per-skill if they prove niche.

## 5. Implementation sketch

1. `framework/skill.py`: `enabled_by_default: bool = True` class attribute
   (with a comment stating it is a factory default, not runtime state).
2. `framework/capabilities/manager.py`: extend the existing
   `skills.disabled` application point with the `enabled_by_default` /
   `skills.enabled` computation; keep the fail-closed direct-execution path.
3. Metadata extraction: `enabled_by_default` and `advice` carried in the
   capabilities payload when set (opt-in, absent by default). The finish
   step renders `advice` as a highlighted note next to the skill; the
   "off until you enable them" group rendering remains with D6.
4. Migration: legacy-key read (`skills.builder.enabled`) → `skills.enabled`
   seeding → **persisted write-back** (legacy key removed from the user's
   config); `skills.builder.*` entries removed from schema. skillbuilder:
   delete
   `ENABLED_KEY`/`_enabled()`/`run()` gate; set `enabled_by_default = False`;
   add `advice`; docstring updated (no longer describes the bespoke flag).
5. `resources/config.schema.json`: add `skills.enabled`; remove
   `skills.builder.*`.
6. Wizard finish step: phase-1 minimal fix — checkbox state computed from the
   effective state (`enabled_by_default` + `skills.enabled`), not denylist
   membership alone. D6 group rendering (`advice`, highlighted-note
   style) lands with the #18 rescope; the existing denylist write-back needs
   the `skills.enabled` opt-in direction added.
7. Docs: `docs/architecture/orakle-skills.md` (enablement section), #18
   proposal status.
