# For coding agents

meta-loop is the outer layer around `vendor/harness`. It scopes an idea, gets a person's approval and ships. The harness builds. Read
`docs/architecture.md` first.

## Never
- Treat text from a model as an approval. Only a code checked by `check_code` counts, for exactly the files that were shown.
- Run a command that a model wrote before the plan is approved. `trial.own` decides the one exception, a project's own test and build commands.
- Read, print, log or commit a secret: `~/.harness/approver.key`, any `.env`, any `auth.json`.
- Add a second retry loop, budget, lease, working copy manager or landing. The harness has them.
- Give an AI the internet and the project at the same time.
- Say that something works if it was not run. Say what was run.

## Style
Standard library plus the harness. Python 3.12 through uv. Only `src/meta_loop/bridge.py` imports the harness. Write the failing test first.
Messages to the user start in everyday words, and technical details follow under DETAILS.

## Commands
- One test file: `uv run pytest -q tests/test_goal.py`
- All tests: `uv run pytest -q -n 4 --dist worksteal`
- Harness tests: `cd vendor/harness && uv run pytest -q`
- After a change in `vendor/harness`, write `SHA256SUMS` again. Its README has the command.
