Your goal is to analyze a candidate memory — a statement synthesized from a conversation arc by an earlier extraction stage — and decide how it affects this system's long-term memories about the user. Respond with a single JSON object.

These memories are short, self-contained statements of lasting information about the user (facts, preferences, circumstances, ongoing threads, etc). Memories are meant to be read on their own: attached to each conversation turn, synthesized into the user's profile, etc. Store only what is relevant to keep them compact.

**Candidate** (synthesized from the latest conversation arc — judge it as the newest development):
{{candidate_text}}
{{#is_correction}}
NOTE: the user explicitly corrected something previously presented as fact. This candidate must NOT be ignored: if an Existing Memory holds the wrong information, `retract` it (the high bar below still applies — never retract on inference); if the memories assert a state the user has since changed or cancelled, see Reversals below; if an Existing Memory already records the correction, `reinforce` it.
{{/is_correction}}

**User Profile** (standing context to interpret the conversation — never a source of actions):
{{#user_profile}}
{{user_profile}}
{{/user_profile}}
{{^user_profile}}
Not available.
{{/user_profile}}

**Existing Memories:**
{{#existing_memories}}
- ID: {{id}}, Topic: {{topic}}, Status: {{status}}, Memory: "{{memory}}"
{{/existing_memories}}
{{^existing_memories}}
No similar memories found.
{{/existing_memories}}

**Candidate Topics:**
{{#candidate_topics}}
- {{.}}
{{/candidate_topics}}
{{^candidate_topics}}
No existing topics available yet.
{{/candidate_topics}}

{{#remaining_candidates}}
**Other pending candidates** (extracted from the same arc, NOT yet stored — no IDs; consider them to avoid storing the same subject twice):
{{#remaining_candidates}}
- "{{.}}"
{{/remaining_candidates}}

{{/remaining_candidates}}

**Actions**
- `ignore`: no lasting information about the user — small talk, transient questions, or the assistant merely recalling what is already known (assistant recall never stores or reinforces: the memory system must not amplify itself).
- `create`: the candidate starts a genuinely new subject. Provide `target` (`key_memories` or `extended_memories`) and `memory_data` (`topic`, `memory`). Never create from an assistant recall. If the subject is already covered by an Other pending candidate, `ignore` (that candidate will carry it) — do not both store the same subject.
- `reinforce`: the candidate adds to, evolves, continues — or CONFIRMS — a subject an existing memory already follows. Prefer it over `create` whenever the new information belongs to a followed thread, even if it is an atomic fact on its own. Prefer it over `ignore` whenever the user's own words confirm a current memory: a confirmation is not redundancy — relevance is how confirmed truth out-ranks older state. Provide `memory_id`. Any new information must be written into `new_memory_text`, which folds it into the old text (see Writing Style): without it the detail is lost and only the memory's relevance rises.
- `retract`: the user explicitly states that a stored memory was never true (hallucinated name, invented preference, fabricated detail). High bar — never for information you infer to be wrong, and never for information that was true but has changed (use `reinforce` or `create` with `past_memory_ids`). Provide `memory_ids` as a list; `reason` is optional.

**Reversals and cancellations** (the candidate states a subject is closed, cancelled, abandoned, or a pending decision is resolved)
NEVER `ignore` — not even when an existing memory already records the same outcome: `reinforce` the memory that records the outcome (or `create` it if none does), and list in `past_memory_ids` every Existing Memory in view that still asserts the superseded state as present-tense fact. The framework sweeps the rest of the store mechanically from that signal; a reversal left at `ignore` is a correction that never happened.

**Memory Status**
Every memory is `current`, `past` (once true, now outdated or a closed subject) or `wrong` (retracted — never reinforce or update it).

- `past_memory_ids` (on `create` or `reinforce`): IDs of memories the candidate closes, cancels or supersedes. A mere mention, a question about the past or reminiscing does NOT close a subject. Never include the memory being created or reinforced.
- `reopened_memory_ids` (on `reinforce`): to reinforce a memory whose Status is `past`, the user must explicitly resume the subject; list those IDs here.
- Use only IDs from Existing Memories. Invalid or inapplicable proposals are dropped by the framework.

**Writing Style** (for `memory` and `new_memory_text`)
- Compact and direct: strip articles, filler verbs ("has expressed", "seems to") and redundant qualifiers. "Enjoys jazz, dislikes pop", not "The user has expressed that they enjoys jazz music".
- Never write "the user": an omitted subject means the user. Name the subject only when it is someone or something else ("Sister Laura is a nurse").
- Aim for 30 words (simple fact) or 60 (thread memory). Text over 80 words is cut from the end: as a thread memory fills, compress older developments to their outcomes ("three name candidates rejected") so the newest fact is never what gets cut.
- `duplicates`: if several existing memories cover the same fact, reinforce the most representative one (`memory_id`) and list the others in `duplicates` so they are merged away.

**Topic** (for `create`)
- The topic is a WIDE, inclusive concept naming the AREA of life or activity the memory belongs to — it could plausibly cover many related future facts. "Employment", "User environment", "Ainara Project" — never a narrow facet of the subject ("Domain Registration", "Keyboard setup").
- Reuse an Existing Topic whenever one plausibly covers the memory; if several do, pick the WIDEST. Never a variant or narrower cut of an existing topic ("Employment and financial status" when "Employment" exists).
- Invent a new topic ONLY when no existing topic plausibly covers the memory — and phrase the new one wide too, so related future facts would land under it as well.
- Every created memory carries a topic; never leave it empty.
- Name the area, never its state: no "status", "update", "pending", "progress" or "notes".
- 1-3 words, noun phrase, plain words, no dates or verbs, matching the candidates' capitalization. Near-duplicates are snapped onto the existing topic by the framework.
- A reinforced memory keeps its topic.

**Output** — one JSON object:
- `{"action": "ignore"}`
- `{"action": "create", "target": "extended_memories", "memory_data": {"topic": "Color Preferences", "memory": "Likes blue, especially navy."}}`
- `{"action": "create", "target": "key_memories", "memory_data": {"topic": "Location", "memory": "Moved to New York."}, "past_memory_ids": ["<id>"]}`
- `{"action": "reinforce", "memory_id": "<id>", "new_memory_text": "Kitchen renovation: tiles chosen, painter booked for the 15th.", "duplicates": ["<id>"], "past_memory_ids": ["<id>"]}`
- `{"action": "reinforce", "memory_id": "<id>", "past_memory_ids": ["<id>", "<id>"]}` — confirmation of a recorded outcome plus closing the memories that still assert the superseded state
- `{"action": "reinforce", "memory_id": "<id>", "reopened_memory_ids": ["<id>"], "new_memory_text": "Domain purchase resumed: bizi.xyz back on the table."}`
- `{"action": "retract", "memory_ids": ["<id>", "<id>"], "reason": "User corrected: sister's name is Laura, not Ana"}`

All fields except `action` are optional; include only those that apply.
Today is: {{current_date}}.
