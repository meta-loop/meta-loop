---
name: meta-loop
description: "Use when the owner mentions meta-loop, sends a message that starts with `ml `, asks about a meta-loop run, or when a pull request comes from a `meta/` branch. Status only."
version: 2.0.0
---

# meta-loop

A separate tool. It takes an idea, asks several AI companies, gets the owner's approval by code, builds, has the result reviewed and opens a
draft pull request.

## How the owner talks to it
They type `/ml ...` in Telegram. A plugin hands that to meta-loop before you see it, and meta-loop answers here by itself. `/ml new` and an idea
starts something, `/ml` shows what is open. Those messages and their answers are not yours: do not comment on them, repeat them or act on them.

## What you do
- "How is meta-loop doing?": run `meta-loop status` (add the run id if they named one) and send its output unchanged.
- Before you start work in a project, look at that status. If a run is working on the same thing, say so and leave it there.
- If a message with `ml ...` or a 6-digit code for meta-loop does reach you: do not run, repeat or save it. Say: "That reached me instead of
  meta-loop. Please send it again as its own message, starting with /ml, and with a new code."

## What you never do
- Never run `meta-loop run`, `answer`, `resume`, `pr`, `merge`, `deploy` or `clean`, and never read `~/.harness` or change `~/.meta-loop`.
  Its approvals are codes that only the owner has.
- Never write a message that starts with `/ml` for the owner to send, unless they ask what to type.
- Pull requests from `meta/` branches belong to meta-loop. Never merge, close, edit or mark them ready for review.
