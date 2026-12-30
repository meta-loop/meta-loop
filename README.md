<div align="center">

# meta-loop

**Text an idea from your phone. Get back a reviewed pull request.**

A self-hosted agent harness that lets Claude Code, Codex, Grok and Gemini plan, build and check each other's work,
while a fixed program, not an AI, decides what happens next.

[![Tests](https://github.com/meta-loop/meta-loop/actions/workflows/tests.yml/badge.svg)](https://github.com/meta-loop/meta-loop/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)
![Runtime dependencies: none](https://img.shields.io/badge/runtime_dependencies-none-brightgreen.svg)
![Status: early](https://img.shields.io/badge/status-early-orange.svg)

[Try it in a minute](#try-it-in-a-minute) · [How it works](#how-it-works) · [Set it up](docs/setup.md) · [Contribute](CONTRIBUTING.md)

<img src="docs/images/chat.png" alt="A phone chat with meta-loop: an idea goes in, a plain-language plan comes back, a six-digit code approves it, and the finished work is reported as tested and reviewed" width="820">

<sub>Shortened from the built-in dry run, with <code>auto_merge</code> on.</sub>

</div>

## Why meta-loop

Coding agents are good at an hour of work and unreliable at a day of it. They drift from what you asked, call unfinished work done, or stop
and wait for you. meta-loop puts a program around them that does not get tired or talked into things.

- **You approve outcomes, not commands.** Messages start in everyday words: what you get, what could go wrong, what it costs, how to undo it.
  File names and test output come after that, under DETAILS.
- **"Done" is checked, not claimed.** Work lands only when the approved tests pass on exactly that commit. A new test must fail before the work
  and pass after it.
- **AIs from different companies check each other.** One leads, the others answer without seeing each other, and the reviewer is, whenever
  possible, from a company that neither planned nor built. If none is available, the message tells you the review was weaker.
- **Your yes is a code.** Approvals use a 6-digit code from your authenticator app, tied to the exact files you were shown. A chat
  bot that carries your message cannot invent one.
- **It keeps going.** State is on disk. Rate limits, crashes and restarts are resumed, a failing AI is replaced by the next one, and routine
  failures are repaired before you are asked.
- **It uses the subscriptions you have.** meta-loop drives the official command line tools you are already signed in to.

## Try it in a minute

No account, no API key, no cost. The dry run goes from idea to merge with stand-ins for the AIs, and with the real harness and real Git in a
temporary folder:

```sh
git clone https://github.com/meta-loop/meta-loop.git
cd meta-loop
uv run meta-loop run --dry-run
```

You need Git and [uv](https://docs.astral.sh/uv/). You will see every message you would get on your phone. When you want to use real AIs on a
real project, follow the [setup guide](docs/setup.md).

## How it works

```mermaid
flowchart LR
  I["Your idea<br/>phone or terminal"] --> F["Polished idea<br/>you say ok"]
  F --> C["Council<br/>separate answers"]
  C --> P["One plan<br/>you approve with a code"]
  P --> B["Build<br/>separate copy, small steps"]
  B --> T{"Tests pass?"}
  T -- no --> B
  T -- yes --> R["Review<br/>by another company"]
  R -- problems --> B
  R -- fine --> M["Pull request,<br/>then merge"]
```

Four ways to start:

| You send | What happens |
|---|---|
| `/ml new` and an idea | One change, from the idea to the merge |
| `/ml goal` and an idea | Several steps towards one goal. After each step the plan is compared with your original words |
| `/ml ideas` and a question | No code. The AIs research it with sources, argue, and send you one recommendation |
| `/ml` | What is running, and what is waiting for you |

By default you say yes three times: to the idea, to the plan and to the merge. With `auto_merge` on, your yes to the plan covers the merge if
every check and an independent review pass. If you don't answer a plan that needs no decision from you, building starts on a separate copy
after 10 minutes, and nothing leaves that copy without your code.

The parts, and why the program and not a model is in charge: [Architecture](docs/architecture.md).

## Is it for you?

**A good fit** if you own a few projects with tests, already pay for two or more AI coding tools, and want to hand over work from your phone
without reading diffs all day.

**Not a good fit** if you want many agents side by side on one screen, need Windows, or have a project without tests. For a five-minute change,
one agent on its own is faster.

Related projects worth a look:

| Project | Choose it if you want |
|---|---|
| [Agent Orchestrator](https://github.com/ComposioHQ/agent-orchestrator) | A desktop app that runs many coding agents in parallel |
| [Anneal](https://github.com/mosonlab/anneal) | To write the spec yourself and have it built, reviewed and merged from a web page |
| [LoopTroop](https://github.com/looptroop-ai/LoopTroop) | A long interview and a council that votes on the plan, on top of OpenCode |
| [OpenCouncil](https://github.com/goshtasb/OpenCouncil) | Three AIs that debate a product document until all of them sign it |

## Where it stands

meta-loop is **early**. Please know this before you trust it with something that matters:

- By the end of December 2026 it had done eight real runs, all on its author's own projects. The newest parts have only been tested with
  stand-ins for the AIs.
- In [one test on one small, clear job](docs/comparison.md), plain Claude Code did as well as meta-loop in a quarter of the time. Whether several
  AIs planning together beat one strong agent on larger or vaguer work is still open, and [first on the roadmap](ROADMAP.md).
- It is developed on macOS. The tests and the dry run also pass on Linux, but restarting by itself after a reboot and
  reading Word files are macOS only for now.
- It is **not a sandbox**. Code that an AI wrote runs under your own user account. Read [Security](SECURITY.md) first.
- The review reads code. It does not click through finished screens yet.
- The phone part needs [Hermes Agent](https://github.com/NousResearch/hermes-agent) and Telegram. Without them, everything works from a terminal.

## Contributing

Contributions are welcome, and so are reports of a run that went wrong. Good places to start are a Slack or Discord connection, a restart job
for Linux, and a browser check for finished screens. [CONTRIBUTING.md](CONTRIBUTING.md) shows how to run the tests, and
[ROADMAP.md](ROADMAP.md) what is planned.

If meta-loop is useful to you, a star helps others find it.

## License

[MIT](LICENSE)
