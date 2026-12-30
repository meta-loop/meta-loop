#!/bin/sh
# End to end on this machine, without any account: a fake CLI hits a 429, a second fake
# CLI finishes the work, the harness lands it and proves the contract. Takes about 5 s.
# Uses its own temporary HARNESS_HOME and repository. Usage: sh smoke.sh [python3]
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
PY=${1:-python3}
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
export HARNESS_HOME="$T/home"
mkdir -p "$HARNESS_HOME" "$T/repo"
cd "$T/repo"
git init -q -b integration .
echo start > README
git add . && git -c user.name=a -c user.email=a@b commit -qm start
git checkout -q -b desk
sed 's/project-a:/smoke:/' "$HERE/config/global_governor.yaml" > "$HARNESS_HOME/global_governor.yaml"
cat > "$HARNESS_HOME/fallback_ladder.yaml" <<Y
schema: 2
order: [claude, codex]
providers:
  claude: {run: [sh, -c, "echo 'HTTP 429 rate_limit, retry-after: 60' >&2; exit 1"], prompt: stdin}
  codex: {run: [sh, -c, "echo hello > hello.txt && git add -A && git -c user.name=w -c user.email=w@x commit -qm hello"], prompt: stdin}
failures:
  - {kind: rate_limit, match: "429"}
Y
cat > "$T/contract.yaml" <<Y
schema: 2
project: smoke
goal: hello.txt says hello
main: integration
assertions:
  - {id: A1, behavior: hello.txt contains hello, cmd: [grep, -qx, hello, hello.txt]}
tasks:
  - {id: hello, owns: [hello.txt], assertions: [A1]}
budget: {max_cost: 5, max_tokens: 1000000}
Y
h() { "$PY" "$HERE/harness_ctl.py" "$@"; }
h init --state "$T/state" --repo "$T/repo" --contract "$T/contract.yaml" --approver smoke > /dev/null
h work --project smoke
h audit --project smoke
h status --project smoke > "$T/status"
grep -q '"complete": true' "$T/status"
test "$(git show integration:hello.txt)" = hello
h doctor --project smoke > "$T/doctor" || true
grep -E '"(python|platform|git|sqlite_wal|event_log|memory_pressure|config)"' "$T/doctor"
echo "SMOKE OK"
