# Answer reference surfaces: artifacts / sources / raw results

**Status:** Steps 1–2 implemented and design-final (artifacts rename +
labels; sources curation channel; list-under-header rendering).
Step 3 (ephemeral raw results) — pending, deliberately deferred.
**Related:** `docs/architecture/skill-standard.md` (reserved names),
`docs/architecture/orakle-skills.md`, `framework/orakle_middleware.py`
(`_extract_message_links`), commit 07741f34 (mechanical links section).

## Motivation

The mechanical links section (07741f34) gave every skill result a single
reserved `links` field rendered as clickable history artifacts. Two
problems surfaced immediately with search results:

1. **Domain-only labels** — Polaris renders URL labels as
   `host.split('/')[0]`; the full URL is in the `href` but the visible
   pill is uninformative, while the search result title (available in
   the same payload) is never used.
2. **No curation** — the field is stripped before the interpretation
   pass, so the model lost its judgment role: a search returning 10
   results stores all 10, every time.

Root cause: the design conflated three distinct species of "thing
involved in an answer" into one field.

## The taxonomy

The separating test: **would the user plausibly click this again after
the conversation ends?** The persistent transcript is a *library*, not a
*log*.

| Species | Example | Selection | Persistence |
|---|---|---|---|
| **Artifact** (produced) | forensic report path, generated file | none — existence is the criterion | persistent, always rendered |
| **Source** (consumed) | article URLs the answer draws on | semantic — "carries evidence for the answer" | persistent, model-curated |
| **Process data** (touched) | the 40 files a shell command read | none — machinery, not content | ephemeral, collapsed raw view |

Artifacts and curated sources are the library; process data is the log
and lives in an ephemeral surface only.

## Design

### Reserved fields: `links` → `artifacts`, new `sources`

- `artifacts` — current `links` semantics, renamed: file paths / URLs
  the interaction *produced*. Skill declares, framework renders,
  unconditional. The conductor `report` path is the archetype.
- `sources` — candidate references (URLs) the answer *draws on*. The
  skill declares candidates; the interpretation model curates.
- Entries may be strings (back-compat) or objects
  `{"url": ..., "label": ...}`; the search skill declares result titles
  as labels. Polaris label precedence: object label → file basename →
  full URL path display (never domain-only).
- Both fields extracted before the interpretation pass, stripped from
  every prompt (existing mechanical-record family), never spoken.

### Model curation with anti-fabrication validation

Same contract as digest citations (⊆ ids actually returned):

1. `_extract_message_links` (renamed accordingly) injects the candidate
   list into the interpretation prompt as **mechanical data** —
   numbered, with labels. Facts injected; the model never invents URLs.
2. The interpretation model returns its selection through a structured
   channel (`cited_sources`: indexes or exact candidate strings) —
   never record syntax, so the un-imitability invariant survives.
3. A mechanical validator checks selection ⊆ candidates. Empty or
   invalid selection → no sources section (fail to silence). Hard cap
   on the post-curation set (~8) as sanity bound, not criterion.
4. The middleware writes the record from the validated subset.

The curation criterion is prompted, not a count rule: "select only
references that actually inform the answer — evidence, further reading;
selecting nothing is a normal outcome." A directory listing yields an
empty selection; "find me repos about X" legitimately curates most
results.

### Ephemeral raw results

Universal, framework-written record of each skill result envelope for a
collapsed "raw skill result" expander in Polaris (same mechanical
surface family as consent receipts and trace pills):

- **Kept forever in the transcript store** (not GC'd — inspecting last
  month's command output should work), but **outside persistent chat
  memory**: stripped from every prompt at build time like the other
  record families, and excluded from GREEN ingestion / history
  compaction.
- **Size-capped, configurable**: `chat.raw_results.max_size_kb`
  (default ~64; oversized envelopes stored truncated with a marker),
  `chat.raw_results.enabled: true`. A user who wants everything sets
  the cap to 0/unlimited. Keys declared in
  `resources/contracts/framework.config.yml`.
- Chat history only — no notification surface in v1.

### Failure containment

Artifacts are unconditional, sources are semantic-but-validated, raw
results are unconditional-but-ephemeral. A bad curation can only omit
sources; a bloated raw result can only bloat a capped ephemeral view;
nothing the model says can mint a record in any family.

## Implementation sequence

1. Rename `links` → `artifacts` in the two declarers (web search,
   plan_conductor), migrate `_extract_message_links`, Polaris renderer
   and `skill-standard.md`; richer labels (object entries, no
   domain-only).
2. `sources` curation channel: template injection, structured
   selection, validator, record write; web search switches to it.
3. Ephemeral raw-result records: record family + strip regex, config
   keys + contract entries, Polaris collapsed expander, GREEN/compaction
   exclusion.
4. Doctrine paragraph (library-vs-log, taxonomy table) folded into
   `docs/architecture/orakle-skills.md` / `skill-standard.md`.

A GitHub issue becomes the canonical record when implementation starts.
