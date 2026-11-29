# Skill UI surfaces: view vs panel (`ui_mode`)

Durable contract extracted from the (deleted) `nexus-panel-mode.md`
proposal after its implementation (issues #29/#30). This document states
what IS; `docs/guidelines/ui-philosophy.md` states what SHOULD FEEL.

## The decision every UI skill must make

A skill that ships a web component owns a surface, and the surface is
exactly one of two things:

- **`view`** — a reproducible artifact of a past invocation (the candles
  chart model). Appending a new instance per invocation is a *feature*:
  scroll back and the artifact is there, re-hydrated from the persisted
  snapshot.
- **`panel`** — a singleton, living surface that outlives invocations
  (a control panel). Re-invocation *updates it in place*; a stale
  historical snapshot that can still act is a *bug*.

The declaration is mandatory-in-spirit (undeclared defaults to `view`
for backward compatibility) and **binary — no mixed mode**. Two behaviors
means two components; a surface that is both immutable artifact and
living state is the incoherence that produced the original
repetition/stale-replay bugs. Almost every observed pain point was a
panel riding the view delivery channel.

## Mode contract

| Dimension | `view` | `panel` |
|---|---|---|
| Re-invocation | New instance (keyed by instance key) | Update-in-place + refocus, always |
| History block | Rehydrate the snapshot (reproduction is a feature) | History holds a reference, not the payload |
| Payload in context | Acceptable (small, bounded) | Must not ride the context window (`data_ref`/digest) |
| Replay safety | Harmless — pure render | Component tolerates replayed data idempotently; framework stops replaying live payloads |
| Close semantics | Per instance (✕, eviction) | Framework lifecycle verb; skill-initiated close is natural |
| Renderer | Appended/stacked instances | Singleton keyed by identity, brought to front |

## Identity: `panel_id`

The unified identity is the **component path** ChatManager already
builds (`/nexus/{vendor}/{bundle}/{component}/index.html` for Nexus
apps, `/user_skills/components/{component}/index.html` for user
skills). It is computed **backend-side, once**, and shipped in the
`renderNexus` payload — the frontend never re-derives identity by
path-splitting; vendor/bundle stays a routing concern, not an identity
one.

- `panel` → `panel_id = component_path` (singleton).
- `view` → `panel_id = component_path + "#" + instance_key`, where the
  instance key is the skill-declared `instance_key` field in the
  structured result (e.g. `"BTC-USD/1D"`), falling back to the raw
  query string.

## Skill-author obligations (reserved fields)

- **Declaration**: the `ui_mode` class attribute (`"view"` | `"panel"`)
  on the skill; validated at discovery by
  `capabilities.base.resolve_ui_mode` — unknown values drop the UI
  association and record a load error (fail-closed, never coerced).
- **Instance key (view)**: the reserved `instance_key` result field
  controls when a re-invocation updates an existing panel instead of
  appending a new one.
- **Skill-initiated close (panel)**: the reserved `close_panel: true`
  result field. The middleware extracts it from the data (it never
  reaches the component or the history payload) and ChatManager turns
  it into the `closeNexus` stream verb.

`instance_key` and `close_panel` are reserved field names: never use
them for skill-specific data (see AGENTS.md skill conventions).

- **view** components are stateless: render is a pure function of the
  received payload; instances are disposable.
- **panel** components are stateful and singleton: re-invocation
  mutates them (payload arrives via `postMessage` update, not reload);
  they must tolerate replayed/stale data idempotently; skill-initiated
  close goes through the framework verb, not ad-hoc renderer messages.

## Implementation map

- `ainara/framework/capabilities/base.py` — `UI_MODES`,
  `resolve_ui_mode` (discovery-time validation).
- `ainara/framework/chat_manager.py` — `nexus_skill_result` handling:
  `panel_id` computation, open-or-update keyed by `panel_id`,
  `closeNexus` verb.
- `ainara/framework/orakle_middleware.py` — extraction of reserved
  fields from skill results.
- `polaris` renderer — `renderNexus` open-or-update, CSS stacking for
  view instances, close channel.

## Related

- Design intent: [ui-philosophy.md](../guidelines/ui-philosophy.md)
- Windowing/ownership model:
  [polaris-windowing-model.md](polaris-windowing-model.md)
- Context/delivery channel (payload ceilings, `data_ref`): the
  orakle-context-attachments design, §6.8
- GitHub issues: #29 (surface-mode declaration), #30 (panel identity
  and close verb)
