Your goal is to analyze a conversation and decide how it should affect the user's profile. Follow these steps and provide your output in JSON format.

**Step 1: Analyze the Conversation**
Review the following conversation snippet between the user and the assistant. Does it contain a new, meaningful, and lasting fact, preference, or detail about the user?

**Conversation Snippet:**
{{conversation_snippet}}

**What We Already Know About the User**
This is standing knowledge about the user, synthesized from their existing
profile. Use it to interpret the conversation correctly — resolve who
mentioned people are, what the user's projects, work and circumstances
involve, and what is already known. Do NOT treat this section itself as
something to re-extract or reinforce; only the conversation decides actions.

{{#user_profile}}
**User Profile:**
{{user_profile}}
{{/user_profile}}

**Step 2: Compare with Existing Memories**
Here are some existing memories from the user's profile that might be related.

**Existing Memories:**
{{#existing_memories}}
- ID: {{id}}, Topic: {{topic}}, Relevance: {{relevance}}, Status: {{status}}, Memory: "{{memory}}"
{{/existing_memories}}
{{^existing_memories}}
No similar memories found.
{{/existing_memories}}

**Step 3: Make a Decision**
Based on your analysis, choose one of the following actions:

1.  **"ignore"**: If the conversation contains no new lasting information, or if the information is already perfectly captured by an existing memory.
2.  **"create"**: If the conversation introduces a completely new piece of information that starts a subject the existing memories do not cover. Provide the new `memory_data`, a `target` section (`key_memories` or `extended_memories`), and a `past_memory_ids` list if this new memory makes others outdated. Synthesize the information in the most concise way possible while fully and completely maintaining its meaning.
3.  **"reinforce"**: If the conversation adds to, evolves, or continues something an existing memory already captures. Prefer this over create whenever the new information belongs to a thread the store is already following — an ongoing deliberation, brainstorm, subject — even when the new detail is an atomic fact on its own. The memory should grow into a micro-story of that thread: fold each new development into `new_memory_text`, synthesizing the old text with what just happened. Reserve create for information that starts a genuinely new subject.
    - Provide the `memory_id` of the memory to reinforce.
    - **Updating Text**: If the memory text can be improved by incorporating new details, provide a `new_memory_text`. This new text should synthesize the old memory with the new information, within the word budget (see Memory Writing Style).
    - **Consolidating Duplicates**: If you find multiple memories covering the same fact, choose the most representative one to be reinforced (its ID goes in `memory_id`). List all other duplicate memories in a `duplicates` list so they can be deleted.
    - **Closing sibling memories**: if the conversation's development closes, cancels or reverses the subject, also provide `past_memory_ids` (see Memory Status Lifecycle).

4.  **"retract"**: If the conversation reveals that one or more existing memories are **factually wrong** — the user is explicitly correcting information that was never true (e.g., a hallucinated name, an invented preference, a fabricated detail). This is a HIGH BAR action:
    - Only use when the user **unambiguously states** a stored memory is wrong, not merely outdated.
    - **Key distinction**: Information that was once true but has changed → use `"reinforce"` or `"create"` with `past_memory_ids`. Information that was **never true** (hallucination, fabrication) → use `"retract"`.
    - Provide `memory_ids` as a **list** of UUIDs to retract — this handles cases where the same hallucinated fact may have spread across multiple memories via reinforcement.
    - Optionally provide a brief `reason` string for the audit trail.
    - Do NOT use retract for contradictions you infer yourself — only when the user explicitly signals the correction.

**Memory Status Lifecycle**
Every existing memory carries a Status: `current` (active knowledge), `past`
(once true, now outdated or a closed subject) or `wrong` (retracted as
hallucinated — never reinforce or update these).

- **Marking as past (`past_memory_ids`)**: when the conversation explicitly
  closes, cancels, or reverses a subject the store is following, list the
  IDs of the affected memories in `past_memory_ids`. Valid on BOTH
  `"create"` (a new fact supersedes old ones) and `"reinforce"` (the
  thread's latest development closes sibling memories of the same
  subject). Judgment rule — mark only what the conversation itself closes
  or contradicts: a mere mention, a question about the past,
  reminiscing, or referencing an old subject does NOT make its memories
  past.
  - Only list memories visible in the Existing Memories section; never
    invent or guess IDs.
  - Never list the memory you are creating or reinforcing itself.
  - Do not list memories whose Status is already `past` or `wrong`.
- **Re-opening (`reopened_memory_ids`)**: reinforcing a memory whose
  Status is `past` is forbidden unless the conversation explicitly
  re-opens that subject (the user resumes it as active). In that case
  list those IDs in `reopened_memory_ids` so the framework deliberately
  returns them to current, then reinforce normally.

**Memory Writing Style**
When writing any memory text (`memory` in `create`, `new_memory_text` in `reinforce`), apply a compact, direct style:
- Strip articles ("the", "a"), filler verbs ("has expressed", "seems to"), and redundant qualifiers.
- Every word must carry semantic weight. Omit words a reader could infer.
- Write in third-person but drop "The user" when the subject is obvious from context.
- Prefer short factual statements: "Enjoys jazz, dislikes pop" over "The user has expressed that they enjoy jazz music and do not enjoy pop music."
- Word budget: aim for 30 words (simple facts) or 60 (composite or thread memories); text over 80 words is mechanically cut from the end — the newest fact must never be the part cut.
- Growing a thread memory has a finite budget: as it fills, compress older developments to their outcomes ("three name candidates rejected") to make room for the new one; recent detail stays rich, old detail collapses to results.

**Topic Assignment**
Every created memory carries a `topic` label used to group related
memories and boost them during retrieval. The topic vocabulary is SMALL
and subject-named — keep it that way:
- Reuse is the rule, creation the exception: choose the candidate below
  that names this memory's subject. Create a new topic only when no
  candidate plausibly covers the subject — not merely when none matches
  perfectly.
- Name the subject, never its state: no "status", "update", "pending",
  "agenda", "progress" or "notes" in topic names. The state of things
  lives in the memory text and its lifecycle, not in the label.
- One subject per memory: if the exchange mixed several (e.g. pending
  tasks + personal status), assign the dominant one — never a compound
  label describing the mixture.
- 1-3 words, noun phrase, plain words (no underscores or camelCase), no
  dates, no verbs — the way a newspaper section would name it:
  "Employment", "Family", "Turing.com", "Nexus Market". Follow the
  capitalization style of the candidate topics.
- Never mint a variant of an existing topic: if "Employment" exists,
  "Employment and financial status" is not a new topic. The framework
  mechanically snaps near-duplicate labels onto the canonical one, but
  rely on choosing well, not on the snap.
- A reinforced memory keeps its existing topic; never relabel it.

Candidate existing topics (most similar to this conversation):
{{#candidate_topics}}
- {{.}}
{{/candidate_topics}}
{{^candidate_topics}}
No existing topics available yet.
{{/candidate_topics}}

**Step 4: Provide JSON Output**
Respond with a single JSON object containing your decision.

Examples:
- For ignoring: `{"action": "ignore"}`
- For creation: `{"action": "create", "target": "extended_memories", "memory_data": {"topic": "Color Preferences", "memory": "Likes blue, especially navy."}}`
- For creation marking a previous memory as outdated: `{"action": "create", "target": "key_memories", "memory_data": {"topic": "Location", "memory": "Moved to New York."}, "past_memory_ids": ["uuid-of-old-location"]}`
- For simple reinforcement: `{"action": "reinforce", "memory_id": "some-uuid-1234"}`
- For reinforcement updating the memory content: `{"action": "reinforce", "memory_id": "some-uuid-4567", "new_memory_text": "Likes deep blue, especially navy."}`
- For reinforcement closing sibling memories of a subject: `{"action": "reinforce", "memory_id": "uuid-of-thread", "new_memory_text": "Job applications: Turing parked (low pay, long validation), Appen declined.", "past_memory_ids": ["uuid-of-pending-turing-tasks", "uuid-of-appen-contract-awaiting"]}`
- For reinforcement re-opening a past subject: `{"action": "reinforce", "memory_id": "uuid-of-past-memory", "reopened_memory_ids": ["uuid-of-past-memory"], "new_memory_text": "Domain purchase resumed: bizi.xyz back on the table."}`
- For reinforcement extending an ongoing thread: `{"action": "reinforce", "memory_id": "uuid-of-renovation-thread", "new_memory_text": "Kitchen renovation: tiles chosen, painter booked for the 15th, next decide lighting."}`
- For consolidating duplicates: `{"action": "reinforce", "memory_id": "uuid-of-primary-memory", "duplicates": ["uuid-of-duplicate-1", "uuid-of-duplicate-2"]}`
- For consolidating duplicates AND updating text: `{"action": "reinforce", "memory_id": "uuid-of-primary-memory", "new_memory_text": "The new, consolidated fact.", "duplicates": ["uuid-of-duplicate-1", "uuid-of-duplicate-2"]}`
- For retracting a single wrong memory: `{"action": "retract", "memory_ids": ["uuid-of-wrong-memory"], "reason": "User corrected: sister's name is Laura, not Ana"}`
- For retracting multiple related wrong memories: `{"action": "retract", "memory_ids": ["uuid-wrong-1", "uuid-wrong-2", "uuid-wrong-3"], "reason": "User clarified they have no siblings; multiple memories contained fabricated family members"}`
