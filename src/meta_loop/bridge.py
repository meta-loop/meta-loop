"""The only door to the harness. Nothing else in this package imports it."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "vendor" / "harness"
sys.path.insert(0, str(HARNESS))

import harness_core as core  # noqa: E402
import harness_ctl as ctl  # noqa: E402
from harness_core import (CommandGate, EventLog, GateContext, HarnessError, LanderBusy, atomic_write, covers, digest, file_lock, gate_env, git,  # noqa: E402,F401
                          idempotency_key, overlaps, redact, require, resource, tree_changes, validate_contract)
from harness_ctl import classify_failure, load_yaml, open_governor, read_result, run_cli, usage  # noqa: E402,F401


def failure_rules() -> list:
    return ctl._config("fallback_ladder.yaml")["failures"]


def governed_projects() -> dict:
    return ctl._config("global_governor.yaml")["projects"]


def harness_process(*args, **io) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, str(HARNESS / "harness_ctl.py"), *map(str, args)], stdin=subprocess.DEVNULL, text=True, **io)


def harness(*args) -> dict:
    """One harness command as a subprocess: JSON out, HarnessError on refusal."""
    p = harness_process(*args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = p.communicate()
    return answer_of(p.returncode, out, err)


def answer_of(code: int, out: str, err: str) -> dict:
    if code == 0:
        return json.loads(out)
    try:
        raise HarnessError(json.loads(err.strip().splitlines()[-1])["message"])
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        if isinstance(exc, HarnessError):
            raise
        raise HarnessError(f"the harness stopped with code {code}: {err.strip()[-500:]}") from None


def check_code(code: str) -> None:
    """Uses the code up. Only the harness ever sees the key."""
    key = ctl.home() / "approver.key"
    require(key.is_file(), "there is no approver key; run the harness command approver-setup")
    gov = open_governor()
    try:
        ctl.check_code(gov, key.read_text().strip(), code)
    finally:
        gov.close()


def init_harness(state: Path, repo: Path, contract: Path, name: str) -> None:
    """Freeze the contract, once. Registering the name is the last thing init does, so a state
    without a name is one that a crash cut short, and nothing was built in it yet."""
    with file_lock(ctl.home() / "meta-loop-init.lock", 60):     # init rewrites one file for all projects
        if name in ctl.projects() and (state / "tasks.db").exists():
            return
        shutil.rmtree(state, ignore_errors=True)
        harness("init", "--state", state, "--repo", repo, "--contract", contract, "--approver", "owner", "--name", name)


def answer_question(name: str, eid: str, choice: str, code: str) -> None:
    """The harness checks the code itself. A question that was already answered needs only the code."""
    h, gov = ctl.open_project(name), open_governor()
    try:
        if ctl.escalation_packet(h, eid)["open"]:
            ctl.answer(h, gov, eid, choice, code)
        else:
            check_code(code)
    finally:
        h.close(), gov.close()


def guide(name: str, task: str, text: str, who: str = "owner") -> None:
    """Put the owner's words in front of the next worker. The code was checked before. who: meta-loop, for one more round that he allowed in general."""
    h = ctl.open_project(name)
    try:
        if h.tasks.row(task)["state"] in ("escalated", "poisoned"):
            h.resume(task, who, text)
    finally:
        h.close()


def git_text(repo, *args) -> str:
    """Like git, for file contents, which need not be UTF-8. Nothing on failure."""
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "LC_ALL": "C"}
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, stdin=subprocess.DEVNULL, env=env, timeout=120)
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""


def registered(name: str) -> bool:
    known = ctl.projects().get(name)
    return bool(known) and (Path(known["state"]) / "tasks.db").exists()


def proof(name: str) -> dict:
    """The output of every check, if the last whole audit still holds for the newest commit. Else nothing."""
    h = ctl.open_project(name)
    try:
        return {"commit": h.head(), "checks": {i: Path(p["evidence"]).read_text(encoding="utf-8") for i, p in h.ledger().passed.items()}} if h.complete() else {}
    finally:
        h.close()


def add_tasks(name: str, specs: list) -> None:
    """Repair work. The caller has checked that owns lies inside what was approved: the harness does not."""
    h = ctl.open_project(name)
    try:
        there = {r["id"] for r in h.tasks.rows()}
        for spec in specs:
            if spec["id"] not in there:
                h.add_task(spec, "meta-loop review")
    finally:
        h.close()


def land_commit(name: str, task: str, commit: str) -> dict:
    """Land a finished commit without a worker: merge it, test exactly that result, move the branch.
    Only the driver that holds the run's lock calls this, so a lease that is still open belongs to a dead one."""
    h, gov = ctl.open_project(name), open_governor()
    try:
        h.recover()
        row = h.tasks.row(task)
        if row["state"] == "landed":
            return {"status": "landed", "detail": row["commit_id"]}
        if row["state"] == "leased":
            h.release(task, row["token"], "the driver before this one died")
        lease = h.claim("meta-loop", task=task)
        if not lease:
            return {"status": row["state"], "detail": row["reason"] or "no lease"}
        h.submit(task, lease.token, commit)
        return ctl.land(h, gov, task, lease.token)
    finally:
        h.close(), gov.close()


def clean_harness(name: str) -> None:
    """Worktrees and private refs of one finished harness run. Its folder stays."""
    if not registered(name):
        return
    h = ctl.open_project(name)
    try:
        for row in h.tasks.rows():
            ctl.drop_worktrees(h, row["id"])
        git(h.repo, "worktree", "prune", check=False)
        for ref in git(h.repo, "for-each-ref", "--format=%(refname)", "refs/harness").stdout.split():
            if h.tag in ref.split("/"):
                git(h.repo, "update-ref", "-d", ref, check=False)
    finally:
        h.close()
