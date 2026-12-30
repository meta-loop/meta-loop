# The build harness

The engine that meta-loop builds with. It runs one attempt at one task at a time, checks the result, and lands it. It has no dependencies
beyond Python's standard library and Git, and works without meta-loop.

| File | What it holds |
|---|---|
| `harness_core.py` | One project: tasks, leases, budgets, loop detection, evidence, landing |
| `harness_ctl.py` | The whole computer: slots, memory, quotas, switching between AIs, approval codes, command line, MCP server |
| `harness_opt.py` | Rules for trying a changed setting on held-out tasks. Not used by meta-loop yet |
| `mutation_audit.py` | Switches off safety checks one at a time and looks whether a test notices |
| `smoke.sh` | End to end in seconds, with stand-ins instead of real AIs |

```sh
sh smoke.sh                                     # a quick proof on this computer
python3 -m pytest -q                            # the whole suite
python3 harness_ctl.py approver-setup           # creates the key for your authenticator app
python3 harness_ctl.py doctor                   # what is missing
```

**It is not a sandbox.** Tests that an AI wrote run under your own user account. For work you do not trust, use a separate user, a virtual
machine or a container.

meta-loop imports the harness in one file only, `src/meta_loop/bridge.py`. `SHA256SUMS` shows whether a file was changed by accident. After a
change on purpose, write it again:

```sh
find . -type f ! -name SHA256SUMS ! -path '*/__pycache__/*' | sort | xargs shasum -a 256 > SHA256SUMS
```
