"""From the chair's plan to a harness contract. Refuses everything the harness would refuse, and more."""
import json
import re

from .bridge import HarnessError, overlaps, resource, validate_contract

ID = re.compile(r"[A-Za-z0-9_-]{1,40}")
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh", "pwsh", "powershell", "cmd", "osascript", "env", "eval", "xargs", "busybox"}
INLINE = {"-c", "-e", "--eval", "--print", "--call", "--command"}
FIELDS = {"plan": {"goal", "checks", "tasks", "protected"},
          "check": {"id", "behavior", "kind", "cmd", "timeout_sec"},
          "task": {"id", "brief", "owns", "depends_on", "checks"}}


INSTALL = "00-install"        # the harness runs checks in the order of their ids, so this one comes first


class Refused(Exception):
    """Every reason, one per line."""


text = lambda x: isinstance(x, str) and bool(x.strip())
listed = lambda x: x if isinstance(x, list) and all(text(i) for i in x) else None


def paths(value, where: str, bad: list, needed: bool = True) -> list:
    """The good ones. What is wrong with the others goes into bad."""
    found = listed(value)
    if found is None or (needed and not found):
        bad.append(f"{where} must be a list of paths" + (", at least one" if needed else ""))
        return []
    good = []
    for p in found:
        try:
            parts = resource(p)
        except HarnessError:
            bad.append(f"{where}: {p} is not a plain path inside the repository")
            continue
        if len(parts) == 1:
            bad.append(f"{where}: {p} " + ("is the whole repository" if parts == ("/",) else "is not a path"))
        elif parts[1] == ".git":
            bad.append(f"{where}: {p} is inside .git")
        else:
            good.append(p)
    return good


def compile_plan(plan: dict, spec: str, *, project: str, run_id: str, profile: dict, scratch: list, allowed: list,
                 install: list | None = None) -> dict:
    bad: list = []

    def shape(item, what, where):
        if not isinstance(item, dict):
            bad.append(f"{where} must be an object")
            return False
        if extra := set(item) - FIELDS[what]:
            bad.append(f"{where} has unknown fields: {', '.join(sorted(extra))}")
        if missing := FIELDS[what] - set(item):
            bad.append(f"{where} lacks {', '.join(sorted(missing))}")
        return not missing

    def ids(items, what):
        seen = set()
        for i in items:
            if not (isinstance(i["id"], str) and ID.fullmatch(i["id"])):
                bad.append(f"{what} id {i['id']!r} is malformed: letters, digits, - and _, at most 40")
            elif i["id"] in seen:
                bad.append(f"{what} id {i['id']} is used twice")
            seen.add(str(i["id"]))
        return seen

    if not shape(plan, "plan", "the plan"):
        raise Refused("\n".join(bad))
    if not text(plan["goal"]):
        bad.append("the goal is empty")
    for key in ("checks", "tasks"):
        if not (isinstance(plan[key], list) and plan[key]):
            bad.append(f"{key} must be a list with at least one {key[:-1]}")
    if bad:
        raise Refused("\n".join(bad))
    checks = [c for n, c in enumerate(plan["checks"], 1) if shape(c, "check", f"check {n}")]
    tasks = [t for n, t in enumerate(plan["tasks"], 1) if shape(t, "task", f"task {n}")]
    if len(checks) < len(plan["checks"]) or len(tasks) < len(plan["tasks"]):
        raise Refused("\n".join(bad))
    check_ids, task_ids = ids(checks, "check"), ids(tasks, "task")
    if install and INSTALL in check_ids:
        bad.append(f"check {INSTALL}: this name is taken, meta-loop installs the packages itself")
    protected = paths(plan["protected"], "protected", bad, needed=False)

    for c in checks:
        where = f"check {c['id']}"
        if not text(c["behavior"]):
            bad.append(f"{where} does not say what must be true")
        if c["kind"] not in ("new", "regression"):
            bad.append(f"{where}: kind must be new or regression")
        if type(c["timeout_sec"]) is not int or not 1 <= c["timeout_sec"] <= 3600:
            bad.append(f"{where}: timeout_sec must be a whole number from 1 to 3600")
        bad += [f"{where}: {why}" for why in command_problems(c["cmd"], allowed)]

    owns, needs = {}, {}
    for t in tasks:
        where = f"task {t['id']}"
        if not text(t["brief"]) or len(t["brief"]) > 8000:
            bad.append(f"{where}: brief must be text of at most 8,000 characters")
        owns[str(t["id"])] = mine = paths(t["owns"], f"{where} owns", bad)
        if mine and protected and overlaps(mine, protected):
            bad.append(f"{where} owns something that is protected")
        proof = listed(t["checks"])
        if not proof:
            bad.append(f"{where} names no check that proves it")
        elif lost := set(proof) - check_ids:
            bad.append(f"{where} names unknown checks: {', '.join(sorted(lost))}")
        after = listed(t["depends_on"])
        if after is None:
            bad.append(f"{where}: depends_on must be a list of task ids")
        elif lost := set(after) - task_ids:
            bad.append(f"{where} depends on unknown tasks: {', '.join(sorted(lost))}")
        needs[str(t["id"])] = set(after or []) & task_ids
    if bad:
        raise Refused("\n".join(bad))

    proven = {c for t in tasks for c in t["checks"]}
    bad += [f"check {c['id']} is new, but no task proves it" for c in checks if c["kind"] == "new" and c["id"] not in proven]
    before = {t: ancestors(t, needs) for t in needs}
    if circle := sorted(t for t in needs if t in before[t]):
        bad.append(f"tasks depend on each other in a circle: {', '.join(circle)}")
    names = list(owns)
    for n, a in enumerate(names):
        for b in names[n + 1:]:
            if overlaps(owns[a], owns[b]) and a not in before[b] and b not in before[a]:
                bad.append(f"tasks {a} and {b} share paths, and neither depends on the other")
    if bad:
        raise Refused("\n".join(bad))

    contract = {
        "schema": 2, "project": project, "goal": plan["goal"], "spec": spec, "main": f"meta/{run_id}",
        "assertions": [{k: c[k] for k in ("id", "behavior", "cmd")} for c in checks],
        "invariants": [c["id"] for c in checks if c["kind"] == "regression"],
        "tasks": [{"id": t["id"], "brief": t["brief"], "owns": t["owns"], "depends_on": t["depends_on"], "assertions": t["checks"]} for t in tasks],
        "protected": plan["protected"], "scratch": list(scratch), "max_tries": 3,
        "budget": dict(profile["budget"]), "limits": dict(profile["limits"]),
        "gate": {"timeout": max(c["timeout_sec"] for c in checks), "version": "meta-loop-1"}}
    if install:                                 # from the owner's project file, never from a model
        contract["assertions"].insert(0, {"id": INSTALL, "behavior": "The packages of the project can be installed", "cmd": list(install)})
        contract["invariants"].insert(0, INSTALL)
        for t in contract["tasks"]:
            t["brief"] = install_first(contract) + t["brief"]
    try:
        validate_contract(contract)
    except HarnessError as exc:
        raise Refused(f"the harness refuses this plan: {exc}") from None
    return contract


def install_first(contract: dict) -> str:
    """For every worker's brief: a worktree starts as empty of packages as a fresh clone."""
    cmd = next((a["cmd"] for a in contract["assertions"] if a["id"] == INSTALL), None)
    return f"First run `{' '.join(cmd)}`: the packages are not installed in your folder.\n\n" if cmd else ""


def command_problems(cmd, allowed: list) -> list:
    """A command is a list of arguments that starts an allowed program: no shell, no code on the command line."""
    if not (isinstance(cmd, list) and cmd and all(isinstance(a, str) for a in cmd)):
        return ["cmd must be a list of strings, never a shell line"]
    out = []
    if any(not a.strip() for a in cmd):
        out.append("cmd has an empty argument")
    if any(re.search(r"[\x00-\x1f]", a) for a in cmd):
        out.append("cmd has a control character or line break in an argument")
    if cmd[0] not in allowed:
        out.append(f"{cmd[0]} is not an allowed program ({', '.join(allowed)})")
    if shells := [a for a in cmd if a.rsplit("/", 1)[-1].lower() in SHELLS]:
        out.append(f"cmd starts a shell or another program starter: {', '.join(shells)}")
    program = ""                                # the interpreter whose flags are being read
    for a in cmd:
        name = a.rsplit("/", 1)[-1]
        if re.fullmatch(r"python[\d.]*|node|ruby|perl|bun|deno|php", name):
            program = name
        elif not a.startswith("-"):
            program = ""
        elif (a.split("=")[0] in INLINE or (program.startswith("python") and re.match(r"-[A-Za-z]*c", a))
              or (program and not program.startswith("python") and re.match(r"-[A-Za-z]*[epr]", a))):
            out.append(f"cmd carries inline code: {a}")
    return out


def ancestors(task: str, needs: dict) -> set:
    seen, todo = set(), list(needs[task])
    while todo:
        if (t := todo.pop()) not in seen:
            seen.add(t)
            todo += needs[t]
    return seen


def dump(data: dict) -> str:
    return json.dumps(data, indent=1, ensure_ascii=False) + "\n"
