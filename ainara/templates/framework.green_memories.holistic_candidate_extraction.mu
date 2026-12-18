Extract candidate long-term memories from the conversation excerpt below. Respond with a single JSON array and nothing else.

**Conversation Excerpt** (chronological; each line is prefixed with its message reference):
{{conversation_view}}

**User Profile** (standing context to interpret the conversation — never a source of candidates; do not re-extract what it already says):
{{#user_profile}}
{{user_profile}}
{{/user_profile}}
{{^user_profile}}
Not available.
{{/user_profile}}

**Existing Topics** (vocabulary of already-used topic labels):
{{#candidate_topics}}
- {{.}}
{{/candidate_topics}}
{{^candidate_topics}}
No topics established yet.
{{/candidate_topics}}

{{#prior_candidates}}
**Candidates already extracted from earlier parts of this conversation** (do not repeat them):
{{#prior_candidates}}
- "{{.}}"
{{/prior_candidates}}

A subject spanning the whole excerpt is ONE candidate describing its state at the end of the excerpt: a subject opened, evolved and closed yields a single candidate describing the closed outcome — the intermediate back-and-forth is not separate candidates. Do not extract anything already covered by the User Profile or by an earlier candidate.

{{/prior_candidates}}
**What to extract**
A candidate is a lasting fact about the user: stable circumstances (home, work, family, projects), durable preferences and opinions, ongoing threads with their evolution, decisions and outcomes. Fold an evolving subject into ONE candidate describing its final state.

Do NOT extract:
- transient questions and answers, assistant explanations or recitals of what is already known;
- small talk, greetings, pleasantries;
- code, data or file contents themselves — only the fact that they were discussed and about what;
- speculations or possibilities the user did not actually commit to;
- anything already covered by the User Profile or by an earlier candidate.

Salience bar: when unsure whether something will still matter later, leave it out.

**Writing style** (for `text`)
- Compact and direct: strip articles, filler verbs ("has expressed", "seems to") and redundant qualifiers. "Enjoys jazz, dislikes pop", not "The user has expressed that they enjoys jazz music".
- Never write "the user": an omitted subject means the user. Name the subject only when it is someone or something else ("Sister Laura is a nurse").
- Aim for 30 words (simple fact) or 60 (a thread with evolution).

**Topic** (for `topic_hint`)
- The topic is a WIDE, inclusive concept naming the AREA of life or activity the candidate belongs to — it could plausibly cover many related future facts. "Employment", "User environment", "Ainara Project" — never a narrow facet of the subject ("Domain Registration", "Keyboard setup").
- Reuse an Existing Topic whenever one plausibly covers the candidate; if several do, pick the WIDEST. Never a variant or narrower cut of an existing topic ("Employment and financial status" when "Employment" exists).
- Invent a new topic ONLY when no existing topic plausibly covers the candidate — and phrase the new one wide too, so related future facts would land under it as well.
- Every candidate carries a topic; never leave it empty.
- Name the area, never its state: no "status", "update", "pending" or "notes".
- 1-3 words, noun phrase, plain words, no dates or verbs, matching the topics' capitalization: "Employment", "Family", "User environment".

**refs**
- Message references (the `[user <ref> | ...]` / `[assistant <ref> | ...]` prefixes) the candidate derives from: the minimal set of lines supporting it. Copy the refs exactly as shown.

**is_correction**
- true if the conversation contains an explicit user correction or reversal of something presented as established fact — by the assistant, by stored memories surfaced as context, or stated as known in the User Profile ("that's cancelled", "actually it changed", "I never said that"). You cannot check the memory store — just flag the correction; a later stage resolves it. Otherwise false.

**Output** — a JSON array (possibly empty) of items, each exactly:
- `{"text": "Kitchen renovation: tiles chosen, painter booked for the 15th.", "topic_hint": "Home improvement", "refs": ["<ref>", "<ref>"], "is_correction": false}`

Respond with ONLY the JSON array — no commentary, no code fences.
