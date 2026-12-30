"""COMPILING and EXECUTING: hand the approved contract to the harness and call it until everything has landed.
Leases, tries, fallback and landing are the harness's. Here is only the loop around `work`."""
import json
import os
import shutil
import signal
import subprocess
import tempfile

from . import council, gates, goal, plain, trial
from .bridge import add_tasks, git, guide, harness, harness_process, init_harness, answer_of
from .compiler import install_first
from .run import Run, Stop, pause, sha, step, tries

AGAIN = {"landed", "rejected", "conflict", "retry", "busy", "stale", "parked", "waiting", "idle", "escalated", "poisoned"}


def harness_name(run: Run) -> str:
    return f"{run.s['project']}.{run.id}.{goal.unit(run)}"


def branch(run: Run) -> str:
    return f"meta/{run.id}"


def back_to_gate_1(run: Run, why: str, what: str, cause: str = "", **put) -> None:
    """cause: the same with the real output, for whoever repairs the plan."""
    seen = gates.seen(run)
    run.to("WAITING_GATE_1", why, cause=cause or why, **put, say=plain.message(run, "nothing was built, because the plan needs another look." if seen else "I have no plan yet whose tests work.", [
        plain.about(run),
        ("What happened", what),
        ("What you decide", f"{gates.REPAIR} This is a technical problem, and you need not solve it. I recommend yes" + ("." if seen else ", once. If this message comes back after that, stop it.")),
        ("What happens next", "I repair the plan and show you the new version. Only your yes to that one starts the building.")],
        [("Yes, repair it", f"/ml {run.id} repair the plan", ""), ("Change something else", f"/ml {run.id}", "what should be different"), ("Stop it", f"/ml {run.id} abort", "")],
        [f"Version {run.s['version']} of the plan:", cause or why, *(["", f"If you fixed the cause yourself: /ml {run.id} approve version {run.s['version']} and {gates.CODE}"] if seen else [])]))


@step("COMPILING")
def compiling(run: Run) -> None:
    s = run.s
    approved = json.loads((run.version / "gate1.json").read_text(encoding="utf-8"))["files"]
    later = goal.going(s) and (s["n"] or s["final"])                    # steps are built already: the message shown last may be another one
    changed = [n for n, known in (approved if later else s["shown"]).items() if approved.get(n) != known or not (run.version / n).is_file()
               or sha((run.version / n).read_text(encoding="utf-8")) != known]
    if changed and later:
        raise Stop(f"These files changed after you approved them: {', '.join(changed)}", "The plan was changed on this Mac after you said yes, so I built nothing more.", "stop this run and start again")
    if later:
        return goal.compiling(run)
    if changed:
        return back_to_gate_1(run, f"These files changed after you approved them, so the approval is void: {', '.join(changed)}",
                              "The plan was changed on this Mac after you said yes. Your yes does not count for something you have not seen.")
    contract = json.loads((run.version / "contract.json").read_text(encoding="utf-8"))
    if missing := sorted({a["cmd"][0] for a in contract["assertions"] if not shutil.which(a["cmd"][0])}):
        why = f"These programs are not installed or not on the PATH: {', '.join(missing)}"
        return trial.mistake(run, why, why, "The plan needs a program that is not installed on this Mac.")

    ref, base = f"refs/heads/{branch(run)}", s["base_commit"]
    now = git(run.repo, "rev-parse", "--verify", "--quiet", ref, check=False).stdout.strip()
    if not now:
        git(run.repo, "update-ref", ref, base, "0" * 40)
    elif now != base:
        raise Stop(f"The branch {branch(run)} already exists at another commit ({now[:12]}).",
                   "The place where I wanted to build is already in use by other work.", "stop this run and start again")
    prepare(run)
    seen = baseline(run)

    invariant = set(contract["invariants"])
    wrong = {c: trial.PROVES_NOTHING for c in seen["holds"] if c not in invariant} | {c: trial.PROTECTS_NOTHING for c in seen["fails"] if c in invariant}
    if wrong or seen["problem"]:
        why = f"The checks cannot be trusted on the untouched code: {seen['problem'][:1000]}" if seen["problem"] else "\n".join(f"{c}: {text}" for c, text in wrong.items())
        return trial.mistake(run, why, f"{why}\n\n{outputs(run, list(wrong))}".strip(), "I tried the planned tests on the project as it is today, before any work. At least one of them could not show whether the work succeeds.")
    if s["plan_only"]:
        return run.to("PLANNED", say=plain.message(run, "the plan holds up.", [("What happens next", "Nothing. You asked for a plan only, so nothing was built.")]))
    run.to(*(("NEXT_STEP",) if goal.going(s) else ("EXECUTING",)), **({"red": sorted(seen["fails"])} if goal.going(s) else {}))


def prepare(run: Run) -> None:
    init_harness(run.dir / "harness" / goal.unit(run), run.repo, run.dir / goal.place(run) / "contract.json", harness_name(run))


def baseline(run: Run) -> dict:
    """Which checks pass before the work."""
    while "holds" not in (seen := harness("baseline", "--project", harness_name(run))):
        run.check_abort()
        pause(30)                               # the test slot is busy
    run.save(f"{goal.place(run)}/baseline.json", json.dumps(seen, indent=1) + "\n")
    return seen


def outputs(run: Run, ids: list) -> str:
    """What these checks really printed the last time the harness ran them. Its own answer names only the checks."""
    newest: dict = {}
    for f in sorted((run.dir / "harness" / goal.unit(run) / "evidence").glob("*.txt"), key=lambda f: f.stat().st_mtime):
        head, _, text = f.read_text(encoding="utf-8", errors="replace").partition("\n\n")
        newest[head.split("\n")[0].removeprefix("assertion ")] = text
    return trial.said({i: newest[i] for i in ids if i in newest})


@step("EXECUTING")
def executing(run: Run) -> None:
    name = harness_name(run)
    harness("recover", "--project", name)
    if goal.in_step(run.s) and goal.put_back(run):
        return None
    while True:
        run.check_abort()
        if open_ := harness("inbox", "--project", name)["open"]:
            return goal.failed(run, open_[0]["reason"][:2000]) if goal.in_step(run.s) else ask_the_owner(run, open_[0])
        if all(t["state"] == "landed" for t in harness("status", "--project", name)["tasks"]):
            out = harness("audit", "--project", name)
            if out["status"] == "done":
                return run.to("VERIFYING", audited=out["detail"])
            if out["status"] == "failed" and goal.in_step(run.s):
                return goal.failed(run, f"It was built, but the check of everything so far is red: {out['detail'][:1500]}")
            if out["status"] == "failed":
                return together(run, out["detail"])
        else:
            council.check_limits(run, building=True)
            out = work(run, name)
            if out["status"] not in AGAIN:
                raise Stop(f"The harness gave an answer I do not know: {json.dumps(out)[:500]}", "The building tool gave an answer that I do not understand.")
        if out["status"] not in ("landed", "escalated", "poisoned"):
            pause(out.get("retry_after") or 30)


def together(run: Run, detail: str) -> None:
    """Every part has landed, and the check of all of them together is red. Once more first, because a busy Mac makes tests too slow, and then it is repaired."""
    from . import ship
    why, n = f"Every task landed, but the final check of everything together is red: {detail[:1000]}", run.s.get("repairs") or 0
    if not tries(run) or n - (run.s.get("freed") or 0) >= ship.MOST:
        raise Stop(why, "Every part works on its own, but not all of them together.", again=0 if tries(run) else 120)
    contract = ship.approved(run)
    printed = outputs(run, [a["id"] for a in contract["assertions"] if f"'{a['id']}'" in detail])
    repair(run, contract, ship.owned_by(run, contract), [{"file": "?", "line": "?", "problem": "Every part passed its own checks, but these checks fail on all of them together.", "situation": f"{detail[:1000]}\n{printed}"[:3600],
                                                          "result": "Find the cause and repair the product. Never weaken a check."}])


def work(run: Run, name: str) -> dict:
    """One worker, from claim to verdict. If this driver dies, the worker finishes and lands on its own."""
    with tempfile.TemporaryFile("w+") as out, tempfile.TemporaryFile("w+") as err:
        p = harness_process("work", "--project", name, stdout=out, stderr=err)
        while True:
            try:
                p.wait(1)
                break
            except subprocess.TimeoutExpired:
                try:
                    run.check_abort()
                except BaseException:
                    end(p.pid)
                    p.wait()
                    raise
        out.seek(0), err.seek(0)
        return answer_of(p.returncode, out.read(), err.read())


def end(pid: int) -> None:
    """The process and everything below it. Workers live in sessions of their own, so a group is not enough."""
    rows = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True).stdout.split("\n")
    children: dict = {}
    for row in rows:
        if row.strip():
            child, parent = map(int, row.split())
            children.setdefault(parent, []).append(child)
    todo = [pid]
    while todo:
        p = todo.pop()
        todo += children.get(p, [])
        try:
            os.kill(p, signal.SIGKILL)
        except ProcessLookupError:
            pass


def ask_the_owner(run: Run, packet: dict) -> None:
    more, failed, helped = packet["options"]["B"]["grant"], packet["failed_approaches"], run.s.get("helped") or []
    if packet["task"] not in helped:            # one more round by itself: with the first one these are six tries
        guide(harness_name(run), packet["task"], f"Every earlier attempt failed. The last reason: {packet['reason'][:1200]}\nFind out first why, and then solve it in a different way.", "meta-loop")
        return run.to("EXECUTING", "one more round in another way", helped=[*helped, packet["task"]], say=plain.message(run, "one part is harder than expected, and I go on.", [
            ("What happened", "One part of the work did not succeed yet. The finished parts are safe."),
            ("What happens next", "I try it again in a different way, up to three times. You need not do anything. I only ask you if that does not help.")], [], [f"Task {packet['task']}:", packet["reason"][:1500]]))
    run.to("ESCALATED", packet["reason"], back="EXECUTING", question={"kind": "harness", "id": packet["id"], "task": packet["task"]}, say=plain.message(
        run, "I am stuck and need you.", [
            plain.about(run),
            ("What happened", "One part of the work did not succeed, although I tried it six times, the last three in a different way. The finished parts are safe. Nothing was published."),
            ("Live, cost, undo", f"Every new try uses more of your AI subscriptions. {council.quota(run)}"),
            ("What you decide", "Whether I go on. I recommend one more try with a quarter more room. If you know what is missing, a hint from you helps most. If it gets stuck again, stop it."),
            ("What happens next", "After your answer I go on where I stopped.")],
        gates.ways_out(run, "harness", True), [
            f"Task {packet['task']} is stuck:", packet["reason"][:1500], "", *(["What was tried last:", str(failed[-1])[:600], ""] if failed else []),
            f"more: this task may take {council.human(int(more['tokens']))} tokens and {more['seconds'] / 60:.0f} minutes more. retry: the same limits.", "",
            "USED SO FAR", *council.usage_lines(run)]))


# ---------------------------------------------------------------- repairing what a reviewer found

ROOM, HINTS = 4600, 2500                        # characters in one task, which may have 8,000: findings, and his decisions


def finding(f: dict) -> str:
    where = f"{f.get('file', '?')}:{f.get('line', '?')}: {f.get('problem', '')}"
    return f"{where}\n  Situation: {f['situation']}\n  Wrong result: {f['result']}" if f.get("situation") and f.get("result") else f"Small point. {where}"


def repairs(n: int, contract: dict, owns: list, found: list, told: list) -> list:
    """One task for all of it, because a problem in one file often needs a change in another. A long list becomes several tasks, one after another. Nothing is dropped.
    told: his later decisions, so that no repair undoes one of them."""
    groups, mine = [[]], []
    for text in (finding(f)[:ROOM] for f in found):
        if groups[-1] and len("\n\n".join([*groups[-1], text])) > ROOM:
            groups.append([])
        groups[-1].append(text)
    for text in reversed([f"DECISION {i}: {x}" for i, x in enumerate(told, 1)]):       # ponytail: the newest ones that fit; the reviewer has them all
        if len("\n".join([*mine, text])) <= HINTS:
            mine.insert(0, text)
    names = [f"repair-{n}" + (f"-{i}" if i > 1 else "") for i in range(1, len(groups) + 1)]
    return [{"id": name, "owns": owns, "depends_on": names[i - 1:i] if i else [], "assertions": [a["id"] for a in contract["assertions"]],
             "brief": install_first(contract) + ("Later decisions of the person who approved this work. Where they differ from the specification they count more, the newest most. Do not undo them:\n" + "\n".join(mine) + "\n\n" if mine else "") +
             "An independent reviewer found problems in the finished work. Repair all of these, the small points too, and nothing else. Look for the same mistake in the other files you may change.\n\n" + "\n\n".join(texts)}
            for i, (name, texts) in enumerate(zip(names, groups))]


def repair(run: Run, contract: dict, owns: list, found: list, **put) -> None:
    n = (run.s.get("repairs") or 0) + 1
    add_tasks(harness_name(run), repairs(n, contract, owns, found, council.decisions(run)))
    run.to("EXECUTING", "repairing what the reviewer found", repairs=n, **put)
