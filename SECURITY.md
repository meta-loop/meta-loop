# Security

## What meta-loop protects against

- A model approving something in your name: approvals need a code from your authenticator app and are tied to the files you saw.
- Commands you did not approve: only the approved ones run, as argument lists and never through a shell.
- Text in an idea, a file or an answer that pretends to be an instruction or an approval.

## What it does not protect against

- **It is not a sandbox.** Code and tests that an AI wrote run under your own user account. They could read your files, use your GitHub sign-in,
  or read the approval key in `~/.harness`. The workers' settings deny them some folders, but a program they start is not bound by that.
- A program that already runs under your account.
- Mistakes that pass every test and the review.

For work you don't trust, use a separate user, a virtual machine or a container. Keep `auto_merge` off until you trust a project's tests.

## Report a problem

Please report security problems [privately on GitHub](https://github.com/meta-loop/meta-loop/security/advisories/new) and not in a public issue.
Never include keys, tokens or your approval key.
