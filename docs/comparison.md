# One small job: meta-loop, plain Claude Code and another tool

December 2026. One job, one run each. Treat it as a first data point.

**Plain Claude Code and meta-loop both delivered correct work. meta-loop took four times as long.** For a small job with clear instructions, use one agent on its own.

## The job

A real change from a private project of the maintainer, replayed from just before it was made: a stricter check for text in two languages. The written instructions were detailed. Each builder got the same text and its own copy, without the real solution or its tests.

The third builder is another open-source tool that also has several AIs build and review. It needed changes to run here: a different model for one reviewer, and reviews that work without GitHub. It also used different AI models from the other two. This result is therefore no verdict on that tool, and it is not named.

## Results

| | Plain Claude Code | meta-loop (`quick`) | The other tool, adapted |
|---|---|---|---|
| Tests of the real change, hidden from the builders | 195 of 195 | 195 of 195 | 195 of 195 |
| Extra checks written before the runs | 207 of 207 | 207 of 207 | 207 of 207 |
| Cases the old code caught and the new code misses, in 40,000 random texts | 0 | 0 | 150 |
| Time | 5.5 min | 22.1 min | 42.5 min |
| AI sessions | 1 | 7 | 4 |
| Tokens, without cached input | about 103,000 | about 409,000 | about 332,000 |
| Stops for a person | 0 | 3 | 0 |

A script answered meta-loop's questions at once, so the time a person would need to answer is not included.

## What the reviews did

- **meta-loop:** the reviewer, from a different company than the builder, found two faults in the first version. One was a real regression: numbers written with full-width digits were no longer recognised. Both were repaired, and the repaired version was reviewed again.
- **The other tool:** its two reviews found a serious speed problem. The fix for it caused the 150 missed cases, and in this run nothing reviewed the code after that fix.
- **Plain Claude Code:** no review. It never made the regression that meta-loop's first version had. It does miss the smaller case, as the original code did.

A review only helps if the repair is reviewed too. meta-loop does that. On this job, it repaired a mistake that the single agent had not made.

## Limits

- One job and one run each. The next run could turn out differently.
- The job was small and its instructions exact, which suits a single agent. Vague ideas, long jobs and the council were not tested.
- Plain Claude Code and meta-loop's planner and builder used the same Claude model. The model behind meta-loop's Codex reviews was not recorded.
- The times are rough. Another job ran on the same computer during about 14 of meta-loop's 22 minutes and 34 of the other tool's 42.5. About 8 of those 42.5 minutes were an unexplained wait in its queue.
- meta-loop ran without Gemini.
- Claude ran the test and judged the results. It read the main code changes before it was told which builder made them. The random texts were added after that reading and run the same way on all three.
- The project is private, so the code can't be published and others can't repeat this exact test.

## What follows from it

Use one agent for small, clear jobs. meta-loop is meant for ideas that still need a plan, for work you leave alone, and for changes where you want a second company's review and your own approval checked by code. Whether it is better at those is still to be measured, with a larger and vaguer job.
