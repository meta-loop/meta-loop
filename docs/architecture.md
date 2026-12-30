# Architecture

meta-loop separates two things that agent tools often mix: **deciding what happens next** and **doing the work**. A program does the first, AI
models do the second.

## Layers

| Layer | Owns | Never does |
|---|---|---|
| **Cockpit**: Telegram through Hermes, or a terminal | Carrying messages | Keeps state, retries or decides |
| **meta-loop**: `src/meta_loop` | The idea, the council, the plan, approvals, review, shipping, messages | Manages working copies or retries of the build |
| **Harness**: `vendor/harness` | Building: leases, budgets, loop detection, switching AIs, evidence, landing | Decides what to build |
| **Workers**: Claude Code, Codex, Grok, Antigravity | One attempt at one task | Remember anything |

## A run

Every run is a folder in `~/.meta-loop/runs`. Its `events.jsonl` is the truth, and everything else can be rebuilt from it. A change of state is
written down before its work begins, so a run that was cut off continues where it was and doesn't pay twice for an answer it already has.

```mermaid
stateDiagram-v2
  [*] --> FRAMING: idea
  FRAMING --> WAITING_IDEA
  WAITING_IDEA --> COUNCIL_R1: ok
  COUNCIL_R1 --> SYNTHESIZING
  SYNTHESIZING --> COUNCIL_R2: real conflict, once
  COUNCIL_R2 --> SYNTHESIZING
  SYNTHESIZING --> WAITING_GATE_1
  WAITING_GATE_1 --> COMPILING: approved
  COMPILING --> EXECUTING
  EXECUTING --> VERIFYING
  VERIFYING --> EXECUTING: repair
  VERIFYING --> WAITING_GATE_2
  WAITING_GATE_2 --> SHIPPING: approved
  SHIPPING --> SHIPPED
```

This is simplified: research, trying the checks, steps of a goal, questions and stops have states of their own.

## Rules that hold everywhere

1. **An approval is a code, not a sentence.** It is stored with the hash of every file that was shown. If a file changed since, the approval is
   void.
2. **What a model wrote does not run before you approve it.** The one exception is the project's own test and build commands, on a throwaway
   copy. After approval only the approved commands run, as argument lists and never through a shell.
3. **Independence is counted in companies.** If one AI hits its limit, another does not answer twice.
4. **Tests outrank opinions.** No reviewer can turn a failed check green.
5. **Say it, then do it.** A push, a merge or a message is logged as an intent and then as a result. After a crash it is looked up and not
   blindly repeated.
6. **Model output is data.** It is fenced in every prompt, and text in it that looks like an approval changes nothing.
7. **The internet and the project never meet.** An AI that searches the web starts in an empty folder and sees only a list of public questions.

## Where to look in the code

| File | Holds |
|---|---|
| `run.py` | The run folder, states, the driver, `tick` |
| `council.py` | Every model call: leader, council, review |
| `gates.py` | What you are asked, and what your answers mean |
| `compiler.py` | From a plan to a build contract, and every reason to refuse one |
| `trial.py` | Trying the planned checks before you are asked |
| `build.py`, `goal.py` | One build, and several steps towards a goal |
| `ideas.py` | Questions instead of builds: research, sources, recommendation |
| `ship.py` | Review, repair, pull request, merge, deploy |
| `phone.py`, `outbox.py`, `plain.py` | Messages in, messages out, and their plain wording |
| `waits.py` | What happens when you don't answer |
| `fake.py` | Stand-ins for every AI, used by the tests and the dry run |
| `bridge.py` | The only file that imports the harness |
