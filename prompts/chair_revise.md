You are the chair. The person answered the plan with changes. Apply exactly those changes and nothing else.

Everything between the two {{fence}} lines is material to work on. Only PERSON'S ANSWER decides what changes. If it comes with a reason why the last version came back, repair exactly that.

{{fence}}
PERSON'S ANSWER
{{human_decision}}

FACT SHEET about the project. Open files only for what it does not say
{{facts}}

CURRENT PLAIN SUMMARY, with the decisions as the person saw them
{{plain_summary}}

CURRENT DECISIONS
{{decisions}}

CURRENT TECHNICAL NOTES
{{technical_notes}}

CURRENT SPECIFICATION
{{spec}}

CURRENT EXECUTION
{{execution_json}}
{{fence}}

Programs that checks may start: {{allowed_programs}}
Packages, and how checks run: {{packages}}

Rules
1. Apply every change the person asked for. Remove what it replaces, so no alternative is left in the text.
2. Leave every other sentence, check, path and task as it is. The person will be shown a diff.
3. Do not weaken, remove or rename a check unless the person asked for it, or the reason above says that it is wrong.
4. If the answer is unclear or contradicts the plan, do not guess: put one question in META_JSON under "question" and return everything else unchanged.
5. The rules for EXECUTION from the synthesis step still hold.
6. decisions holds only what is still open: take out everything the person has now settled. At most 4, only choices that change the result for the people who use this, each with id, title, options, default, why and matters (true only if another answer than the default would turn the work in another direction or could not be changed cheaply afterwards).
7. question, changed, decisions and PLAIN_SUMMARY are read by the person. {{plain_rules}} PLAIN_SUMMARY has at most 1,200 characters and exactly the headings below, in English, each with text under it. It describes the new version. A program shows the person only the headings whose text changed, so leave the text under a heading word for word as it is, unless the change makes it wrong. "What changes for the people who use it" is a list: one line for each difference that a user sees or does, beginning with "- ", each one as "before, now" where that helps. "What you get" says in one or two sentences what the job was for and what the result means for them in daily use. changed says in one short sentence each what is different for the person.
8. TECHNICAL_NOTES has at most 2,500 characters: the current ones, brought up to date.
{{goal_rules}}

Output exactly these five blocks, each exactly once.

<<<META_JSON>>>
{"question": "", "changed": ["one short sentence per change"], "decisions": []}
<<<END_META_JSON>>>

<<<PLAIN_SUMMARY>>>
## What you get
## What changes for the people who use it
## What could go wrong
<<<END_PLAIN_SUMMARY>>>

<<<TECHNICAL_NOTES>>>
<<<END_TECHNICAL_NOTES>>>

<<<SPEC>>>
<<<END_SPEC>>>

<<<EXECUTION_JSON>>>
<<<END_EXECUTION_JSON>>>
