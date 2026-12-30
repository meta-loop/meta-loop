# Contributing to meta-loop

Thank you for looking. Code, documentation, and reports of runs that went wrong all help.

## Run it

```sh
git clone https://github.com/meta-loop/meta-loop.git && cd meta-loop
uv run meta-loop run --dry-run                          # the whole way, with stand-ins for the AIs
uv run pytest -q tests/test_thinking.py                 # one file
uv run pytest -q -n 4 --dist worksteal                  # everything, several minutes
(cd vendor/harness && uv run pytest -q)                 # the build harness
```

No test calls a real AI or needs an account. Some need Node.js with npm.

## Make a change

1. For anything larger than a fix, open an issue first, so nobody builds something twice.
2. Write a test that fails, then the change that makes it pass.
3. Keep the runtime free of dependencies: Python's standard library and the harness only.
4. Open a pull request that says what a user will notice.

Using an AI to write the change is fine. You are responsible for it, so read it and run the tests first. [AGENTS.md](AGENTS.md) has the rules
for coding agents.

## Good first contributions

- **Another messenger.** `sink` in `projects.yaml` already sends messages through any program. The way in is `meta-loop answer`.
- **Restart on Linux.** A systemd timer that runs `meta-loop tick`, next to the launchd job in `cockpit/setup.py`.
- **Another coding agent.** `config/council.yaml` and `config/fallback_ladder.yaml` describe how each one is started.
- **A report.** Tell us about a run on your own project: what it did, where it stopped, and how long you waited.

## What will not be merged

- Anything that lets a model approve something for the user
- A second place for retries, budgets or working copies outside the harness
- Code that reads or prints a key, a token or an `.env` file
