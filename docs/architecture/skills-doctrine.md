# Skills doctrine: deterministic pills for AI consumers

The design principle behind what a skill *is* — and why agentic
processing does not belong inside one. Contract-level documentation:
what the rule is, why it exists, and where each responsibility lives.
Routing mechanics live in `orakle-routing.md`; the concrete migration
that produced this doctrine is
`docs/proposals/deep-recall-agent-tier-refactor.md`.

## The app heritage

Pre-AI software was built as small (or not so small) pills of logic
designed towards humans: interfaces, menus, documentation — everything
assumed a human parsing intent on the other side. Skills are the same
species of artifact, re-targeted on purpose: pills of logic whose
consumer is a model. The design effort does not disappear — it moves
from the human interface to the AI interface:

| Human-era program | AI-era skill |
|---|---|
| UI / menus / CLI flags | `Annotated[...]` parameter descriptions, `Literal` types |
| Docstrings for developers | Semantic docstring = the model's contract (`matcher_info`, wizard) |
| Return codes, prose output | Structured returns (`{"success", "result"/"error"}`) |
| Input validation | Mechanical validation, fail-closed |
| User manual | Capability digest / lean projections per consumer |

This is why skill conventions are what they are (see `AGENTS.md`,
"Skill conventions"): the annotations *are* the form fields, the
docstring *is* the manual, and the structured result *is* the response
surface. A skill designed "towards the AI" advertises mechanically
what it can do and mechanically guarantees what it returns.

## Determinism is the contract

A skill's `run()` is deterministic and mechanical: same inputs → same
execution path, no model calls inside the skill's control flow.

- **Facts are framework-computed.** The model words the truth; it
  never computes it. Counts, sizes, costs, dates reach the model as
  data in the result payload.
- **Auditability.** Every fact in a result is traceable to code — no
  prompt-mediated step to reconstruct.
- **Testability.** A skill is unit-testable as a plain function;
  an in-skill model loop is not.
- **Uniform trust.** Conversation model, Bureau agents, scheduled
  jobs and Nexus apps consume the same surface with the same
  guarantees; nothing depends on which model happens to be listening.

## No inner agentic processing

**The rule: if a capability needs a multi-turn LLM loop, the loop
belongs to the agent tier** (`framework/agent/core.py::Agent.run`,
orchestrated by Bureau). The skill stays the thin, mechanical routing
surface into it — trigger the routine, await the result, return it.

Inner agentic processing inside a skill violates the idea above and
has a demonstrated cost, not just a stylistic one:

- **Duplication**: the agent core (Think → Act → Observe, turn caps,
  forgery scrubbing, goal detection) gets re-implemented, worse, per
  skill — each with its own bespoke protocol, parser and repair
  machinery.
- **The failure class is protocol-shaped**: the Deep Recall engine's
  2026-11-30 production failure (0% success across a provider chain)
  traced entirely to its bespoke marker protocol — a grouped-citation
  parser rejected digests with 100% real citations, a missing
  `<final>` wrapper had no salvage, and shared nudge counters
  cascaded one mechanicality into total failure. The investigation
  itself was fine.
- **Guards belong in validators, not prompts.** The anti-fabrication
  guarantee survives any refactor as a mechanical check (digest
  citations ⊆ ids actually returned by skill results), which no model
  phrasing can defeat. Protocol obedience cannot make the same claim.

Encapsulated skills remain legitimate (one invocation → one unified
result surface, per `orakle-routing.md`) — but encapsulation means
*mechanical* internalization. The moment the internal steps need a
model in a loop, the capability has outgrown the skill tier.

## The two-tier pattern

The same mechanical instruments serve both tiers; routing decides
which a request deserves (capability-first, agent-last):

```
"what did we say Friday 10–11?"      → conversation model →
  mechanical skill call → one synthesis

"investigate everything about X in
 September, verify the claims"       → compound capability card →
  Bureau routine (agent + same instruments + budget) → digest →
  mechanical validator → one synthesis
```

Deep Recall after the refactor is the reference shape: *the same
tools + a budget + an agent loop + mechanical validation*. Direct
lookups need no grounding validation (the model quotes
framework-computed skill output and authors no citation set); the
validator exists where a model authors claims.
