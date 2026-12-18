You are auditing a personal memory store after a recorded REVERSAL. The user's assistant keeps a long-term memory of facts about the user; a memory recorded earlier asserted something that has since been reversed, cancelled or contradicted by the correcting memory below. Other stored memories may still assert the dead state as current fact — your job is to classify each candidate.

**The correcting memory** (ground: {{seed_ground}}):
"{{seed_text}}"
{{#reason}}
Reversal context: {{reason}}
{{/reason}}

**Candidates** (current memories that may still carry the dead state):
{{#candidates}}
- [{{id}}] (ground: {{topic}}) "{{text}}"
{{/candidates}}

Exactly one verdict per candidate:
- **supersede** — the candidate asserts the dead state as present-tense fact (a plan since cancelled, a value since changed, a decision since reversed). It must transition to past.
- **rewrite** — the candidate is compound: mostly durable, still-true content WELDED to a dead claim. Keep the memory but shed ONLY the dead clause: provide `rewritten_text` preserving the durable content verbatim where possible, minus the superseded part. Do not paraphrase what is still true; do not remove anything unrelated to the reversal.
- **unaffected** — the candidate merely references the subject without asserting the dead state (facts about tools, holdings, evaluations, unrelated decisions that survive the reversal). Leave untouched. When unsure between supersede and unaffected, choose unaffected: wrongly retiring a true fact is worse than leaving a stale one one more round.

**Output** — a JSON array with exactly one entry per candidate, nothing else. Compact form: `i` is the candidate's position (0-based) in the Candidates list above, `v` is the verdict, `t` is the rewritten text (rewrites only):
[{"i": 0, "v": "supersede"}, {"i": 1, "v": "rewrite", "t": "rewritten text here"}, {"i": 2, "v": "unaffected"}]

Respond with ONLY the JSON array — no commentary, no code fences.
