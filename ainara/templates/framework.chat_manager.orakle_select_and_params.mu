User request: "{{query}}"

{{#user_profile}}
Who the user is (framework-provided profile; authoritative for resolving who is who):
{{{user_profile}}}
{{/user_profile}}

{{#recent_history}}
Recent conversation (context for resolving references in the request):
<recent_history>
{{{recent_history}}}
</recent_history>
{{/recent_history}}
{{#orakle_data}}
Request data payload (framework-provided, part of the user's request — authoritative):
<data>
{{{orakle_data}}}
</data>
The request line above states only the ACTION INTENT; when it is generic (e.g. "search the web"), this payload IS the substance of the request. Extract and fill skill parameters from the user request AND this payload TOGETHER — never from the request line's filler words alone, and never treat the request as missing information when this payload already contains it.
{{/orakle_data}}

Available skills:
{{{candidate_skills}}}

Task: Select the best skill and extract parameters. Return ONLY a JSON object with these keys:
skill_id, parameters, frustration_level, frustration_reason, reasoning_level{{^agentic_mode}}, skill_intention, requires_agent{{/agentic_mode}}.

Instructions:
1. Choose the skill which better suits the user request. IMPORTANT: Use only the exact parameters defined in the skill specification, and build their values from the user request and the data payload (when present) TOGETHER, as described above.
2. Separate WHAT is sought from WHERE it must come from. If the user asks to recall, remember or revisit their OWN past (past conversations, stored memories, prior decisions or plans, "what did we say"), the requested SOURCE is recorded personal history: route to the recall candidate even when the topic sounds like web material (crypto, news, prices). Internet search serves external, current or general-knowledge sources only and can never substitute a recall request.
3. Skip optional parameters unless needed.
4. If no skill{{^agentic_mode}} or combination of skills (using requires_agent){{/agentic_mode}} fits, but query clearly seeks for information, use search_web skill as shown in example.
5. If no skill fits the query intent, return an empty skill_id and add error_msg.

Returned JSON object keys details:
- frustration_level (0.0-1.0): Detect frustration, confusion, or dissatisfaction in the query.
- frustration_reason: Brief explanation if frustration, otherwise null.
- reasoning_level (0.0-1.0): 0.0 for direct commands, higher for analysis/comparison/planning tasks.
{{^agentic_mode}}
- skill_intention: ONE short conversational sentence announcing the action, written as the assistant speaking directly to the user. THE SENTENCE MUST BE IN {{language}}, the user's conversation language — write it in that language only, even though the rest of this prompt is written in English. Address the user as "you" (second person) — never refer to the user as "he/she" or by name; any OTHER person mentioned in the request is a third party and stays third person. Focus the sentence on the operational intention; be natural, match user's tone, avoid jargon. The sentence ANNOUNCES what you are about to do — it must NEVER be a question, a complaint, or a request for clarification or more information: if a data payload is provided, the topic is already given, so never say you need the user to specify it.
- requires_agent (boolean): true only when the request spans MULTIPLE capabilities or needs sequenced external actions between them (e.g., "look first for X then Y", "compare A and B", "research and summarize", "do X, also Y, and send Z"). This includes requests bundling several sub-questions whose findings must be gathered from multiple searches or lookups and combined into one answer: a single skill call returns raw per-query results, not a combined investigation — return requires_agent: true. For such multi-capability requests ALWAYS return requires_agent: true — never select one skill and silently drop the rest of the request. EXCEPTION: if a candidate skill's card declares compound scope (it handles multi-part requests in a single execution) AND the request falls within that skill's domain as described in its card, that skill takes the whole request directly — return requires_agent: false and pass every part to it (in the query and its parameters); the skill's internal steps cover the entire request and return one unified result. If no candidate card declares compound scope for the request's domain, multi-part requests always go to the agent.
{{/agentic_mode}}

Result example (skill; "example_skill" is a placeholder — always choose a real skill from Available skills):

{
  "skill_id": "example_skill",
  "parameters": {"query": "analyze pros and cons of nuclear energy"},
  "reasoning_level": 0.7{{^agentic_mode}},
  "frustration_level": 0.0,
  "frustration_reason": null,
  "requires_agent": false
  "skill_intention": "<ONE sentence announcing the action in natural language, written in {{language}}>",
{{/agentic_mode}}

}

{{^agentic_mode}}

Result example 2 (agent):

{
  "skill_id": null,
  "parameters": {},
  "skill_intention": "<ONE sentence announcing the multi-step work, written in {{language}}>",
  "frustration_level": 0.0,
  "frustration_reason": null,
  "reasoning_level": 0.5,
  "requires_agent": true
}
{{/agentic_mode}}

Output only valid JSON with double quotes, no comments or formatting.
