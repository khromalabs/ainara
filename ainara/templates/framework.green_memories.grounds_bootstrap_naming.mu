You are consolidating a personal memory system's topic vocabulary into WIDE grounds.

The topic labels below clustered mechanically (they are embedding-similar to each other but matched no established wide ground). For each cluster, decide the ONE wide ground label its members belong under — or reject the cluster if its members do not really belong under one area.

**Established grounds** (the vocabulary's wide anchors — prefer mapping a cluster onto one of these when one plausibly covers it):
{{#established_grounds}}
- {{label}} ({{count}} memories)
{{/established_grounds}}

**Clusters** (each member with its memory count):
{{#clusters}}
Cluster {{index}}:
{{#members}}
  - {{label}} ({{count}} memories)
{{/members}}
{{/clusters}}

Rules for `ground`:
- A WIDE, inclusive concept naming an AREA of life or activity — it could plausibly cover many related future facts. "User environment", "Ainara Project", "Health" — never a narrow facet of one subject ("Domain Registration", "Token Naming").
- Reuse an Established ground whenever one plausibly covers the whole cluster (pick the widest plausible match).
- Otherwise propose a new wide label: 1-3 words, noun phrase, plain words, no dates or verbs, no state words ("pending", "update", "status", "notes").
- Set "reject": true ONLY when the cluster's members genuinely do not belong under one area.

**Output** — a JSON array with exactly one entry per cluster, in order, nothing else:
[{"cluster": 0, "ground": "Health"}, {"cluster": 1, "reject": true}]

Respond with ONLY the JSON array — no commentary, no code fences.
