# Memory Tuning Runbook

The dynamic-memory ecosystem — GREEN contextual injection (per-turn
embedded memories), Reflex Recall (ambient topic profiles), and Deep
Recall (on-demand research) — is complex enough that its parameters
deserve periodic review against real traffic, not intuition. Every
layer already emits the mechanical observability needed; this page
records the surfaces, the healthy ranges observed at the 2026-12-23
review, and the change discipline for adjusting knobs.

## Observability surfaces

### GREEN contextual injection (pybridge.log)

- `CONTEXTUAL INJECTION (floor=F, kept N/M): …` — one INFO line per
  retrieval (`memory.injection.trace`, on by default): every memory
  that made the block with its semantic (`sem=`) and combined (`cmb=`)
  scores. This is the tuning surface for the floor.
- `Semantic floor F pruned X/M contextual candidates` — floor activity.
  When the lexical-coverage exemption fires, the line carries
  `(N lex-exempt kept)`: candidates below the floor that were kept
  because their IDF-weighted coverage of the query's content terms
  reached `memory.injection.floor_lexical_exemption` (default 0.5).
  A persistently high exempt count with weak block quality means the
  exemption (or the boost `scale`) is too generous — lower it; a
  persistently zero count means the knob is inert.
- A CRITICAL `SEMANTIC FLOOR DISABLED (fail-open)` line means the
  circuit breaker tripped: sustained 100% prune = score-space defect
  (formula vs metric/normalization mismatch — see `framework/storage/vector_base.py`),
  never a tuning signal. Fix the score space, not the floor.

### Reflex Recall (pybridge.log, `topic_profile`)

The funnel, in order — every stage is logged:

```
trigger accepted, submitted: <subject>
profile run started: <subject>
gate 3a vocabulary probe passed / gate 3c relevance floor …
synthesis attempt on <provider>
synthesis failed citation validation; sending repair nudge
fabricated citations persisted after nudge; report dropped
synthesis succeeded on <provider>
report ready in <t>s
Reflex Recall profile injected as reflex_profile artifact
```

- `gate 3c relevance floor dropped K/20 …` with high K, or the
  `only N genuinely relevant candidate(s) … skipped` line, are
  GREEN-corpus coverage signals, not Reflex Recall faults.
- `expanded report over budget` / `residual budget overshoot` are
  handled (condense + inject anyway); a rising rate means the
  synthesis prompt's budget instruction is being ignored by the
  memory-tier LLM.

### Deep Recall (pybridge.log, `deep_recall`)

`DEEP_RECALL: memory-tier provider produced no digest; trying next in
chain` — same memory-tier provider chain as Reflex Recall, so
provider-quality findings transfer.

## Healthy ranges (2026-12-23 review, paraphrase-multilingual-MiniLM-L12-v2)

- Injected `sem` distribution should center near 0.40 with a real tail
  above 0.50 (the strong-match band on this embedding model). At the
  review: mean 0.397, only ~7.6% of slots ≥ 0.50, `top_k` binding
  (kept 20/60) in ~84% of retrievals — the cap forces filler, and the
  floor (then 0.15) never bit. Response: `semantic_floor` 0.15 → 0.30.
- The `sem` gap between first and last block entries should be small
  but positive; order is `cmb`-driven (importance × recency × topic
  boosts), so persistent high-`cmb`/low-`sem` head entries are the
  signal to revisit `relevance_weight` or the boost ceiling — change
  that only after the floor value has settled.
- Reflex Recall: citation-validation drops above ~30% of synthesis
  chains point at the memory-tier provider (or the synthesis prompt),
  not at the validator. Observed at the review: ~61% of chains dropped,
  concentrated on one provider of the same model — provider order
  (`llm.memories_processors`) is the first lever, prompt hardening the
  second.

## Review procedure

From the log directory (`/home/ruben/.local/share/ainara/logs`):

```bash
# Injection score distribution
grep -h "CONTEXTUAL INJECTION" pybridge.log* | grep -oP "sem=[0-9.]+" \
  | grep -oP "[0-9.]+" | sort -n | awk '{a[NR]=$1; s+=$1} \
  END{print "n:",NR," mean:",s/NR," p50:",a[int(NR/2)]," p90:",a[int(NR*0.9)]}'

# Floor activity
grep -h "Semantic floor" pybridge.log* | grep -c pruned

# Reflex Recall funnel
grep -h "TOPIC_PROFILE" pybridge.log* | sed -E 's/.*TOPIC_PROFILE: //' \
  | awk '{print $1, $2, $3}' | sort | uniq -c | sort -rn | head -25
```

Judge against the healthy ranges above; log-rotation truncates
history, so review at least monthly.

## Change discipline

One knob at a time; after each change, let the trace lines accumulate
across several sessions before judging and before touching the next
knob. The knobs, in the order they should typically be touched:

1. `memory.injection.semantic_floor` — prune obvious noise (default 0.30),
   with `memory.injection.floor_lexical_exemption` (default 0.5) as its
   companion knob: how much lexical coverage exempts a below-floor
   candidate (2026-12-26 'angel investor' review — see the exemption
   note under Observability surfaces).
2. `llm.memories_processors` order — citation fidelity of memory-tier
   synthesis (Reflex Recall, Deep Recall).
3. `memory.injection.relevance_weight` / boost ceiling — only if
   ordering still ignores semantic match after (1) has settled.
4. Synthesis prompt (template `framework.topic_profile.report`) —
   hardening for a specific fabrication pattern.

## Deferred ideas

Ideas considered at the 2026-12-23 review but deliberately not
implemented. Each carries the observable that should trigger picking
it up at a future review — an idea without a trigger is speculation,
not backlog.

- **Ordering rebalance** (`relevance_weight` and/or a ceiling on the
  boost stack): make `cmb` ordering track `sem` more closely so
  high-importance memories stop surfacing on weak matches (observed:
  head entries with `cmb=2.62` at `sem=0.37`). Trigger: floor 0.30
  has settled, and the trace still shows persistent high-`cmb` /
  low-`sem` head entries. Careful: the boost stack feeds the
  score-space contract (`framework/storage/vector_base.py`) — any
  ceiling must not break the breaker's assumptions.

- **Dynamic top_k (semantic decay cut)**: stop filling the injection
  block at the cap when semantic similarity decays (e.g. trim at the
  first candidate below floor + margin) instead of always filling to
  `top_k`. Trigger: with the floor settled, blocks still end in a
  mediocre 0.30–0.40 band that adds tokens without context. The floor
  removed the egregious tail; this removes the *filler* tail.

- **Reflex Recall citation fallback**: accept topic-level citations
  (handle + topic match) when exact-ID validation fails after the
  repair nudge, instead of dropping the report. Trigger: fabrication
  drop rate stays above ~30% after the provider reorder AND prompt
  hardening. Contract warning: this weakens the anti-fabrication gate
  (`_citations_valid` is deliberately strict — the citation-derived
  topic pinning depends on it); any fallback must keep every
  surviving citation traceable to a real record.

- **Reflex Recall latency tail**: median turnaround is 1.8s but p90
  was 30s (max 74s) — nudge retries walking the full provider chain.
  Options: skip the nudge on providers with known fabrication rates,
  or cap total chain time. Trigger: p90 still above ~10s after the
  provider reorder.

- **Budget inflation pre-compensation**: handle→id expansion inflates
  validated reports past `report_max_chars` (condensing already
  handles it, residual overshoot injects anyway). Trigger: a rising
  `expanded report over budget` rate — treat it as synthesis-prompt
  signal first, code second.
