# Set up meta-loop

This takes you from the dry run to a first real change. Use a small project with tests that you can afford to break.

## 1. What you need

- macOS, or Linux without the automatic restart in step 7
- Git, [uv](https://docs.astral.sh/uv/) and, for pull requests, the [GitHub command line](https://cli.github.com/), signed in
- At least two of these, installed and signed in: Claude Code (`claude`), Codex (`codex`), Grok (`grok`), Antigravity for Gemini (`agy`).
  Claude leads and builds by default
- An authenticator app on your phone

## 2. Copy the settings

```sh
mkdir -p ~/.meta-loop ~/.harness
cp -n config/projects.yaml ~/.meta-loop/
cp -n config/global_governor.yaml config/fallback_ladder.yaml ~/.harness/
```

| File | Edit this |
|---|---|
| `~/.meta-loop/projects.yaml` | Replace `my-app` with your project: its folder, its main branch, how to install its packages |
| `~/.harness/global_governor.yaml` | Use the same project name. Set your memory and how much each AI may be used |
| `~/.harness/fallback_ladder.yaml` | Who builds, and who takes over. The defaults are fine to begin with |

The copies in your home folder win over the ones in the repository, so your settings never end up in Git.

## 3. Create your approval key

```sh
python3 vendor/harness/harness_ctl.py approver-setup
```

Add the line it prints to your authenticator app. That line **is** the key: do not paste it anywhere, and do not take a screenshot of it.

## 4. Check everything

```sh
uv run meta-loop doctor
```

Every `PROBLEM` line says what is missing. An AI you do not use may stay a problem.

## 5. First real run

Begin with a plan only. It uses your AI subscriptions, but changes nothing in the project:

```sh
uv run meta-loop run --project my-app --plan-only --brief "When a month has no rows, export a file with only the header"
uv run meta-loop status
```

Messages arrive in `~/.meta-loop/messages.log`. Every run has four characters as its name, for example `7f3k`. Answer like this:

```sh
uv run meta-loop resume 7f3k --approve ok                        # yes, that is what I mean
uv run meta-loop resume 7f3k --approve approve --code 123456     # yes to the plan, with a code from your app
uv run meta-loop resume 7f3k --abort                             # stop
```

Leave out `--plan-only` to have it built. `--profile quick` skips the council for small changes.

## 6. Use it from Telegram

This needs [Hermes Agent](https://github.com/NousResearch/hermes-agent) with its Telegram gateway. A small plugin hands every message that
starts with `/ml` to meta-loop, before any model sees it.

1. In `~/.meta-loop/projects.yaml`, fill in `telegram` and set `sink` to Hermes. The comments at the top of the file show both lines.
2. Look at what would change, then do it. The command prints how to undo it:

```sh
python3 cockpit/setup.py telegram
python3 cockpit/setup.py telegram --write
```

3. Send `/ml` in Telegram.

If Hermes may run commands on your computer, also forbid it `meta-loop run`, `answer`, `resume`, `pr`, `merge`, `deploy` and `clean`, and any
access to `~/.harness`.

## 7. Continue after a restart (macOS)

```sh
python3 cockpit/setup.py restart
python3 cockpit/setup.py restart --write
```

This adds a job that looks every five minutes whether a run was interrupted, and continues it. It never calls an AI by itself.

## Later

- `auto_merge: true` in a project lets your yes to a plan cover the merge. Switch it on once you trust the project's tests.
- `merge_deploys` names what goes live after a merge. meta-loop then always asks before merging.
- `uv run meta-loop clean ID` removes the working copies of a finished run.
