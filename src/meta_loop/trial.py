"""The checks of a plan are tried on the untouched project before the owner is asked, and technical mistakes are repaired without him.

Why: in an early run he said yes, and only then a planned check turned out to need a build that nobody makes.
Before his code only the project's own test, check and build commands run, on a throwaway copy. Everything else waits for his code."""
import json
import os
import re
import shutil
import socket

from . import build, council, gates, goal, plain, waits
from .bridge import CommandGate, GateContext, HarnessError, gate_env, git, git_text, open_governor, redact, require, resource, tree_changes
from .compiler import INSTALL, dump
from .run import Run, Stop, pause, settings, step

REPAIRS = 4                                     # without a word from the owner in between
NAME = re.compile(r"(?:tests?|checks?|lint|typecheck|types|build|verify|coverage)(?::[\w.-]+)*")
RISKY = re.compile(r"deploy|publish|release|push|upload|prod|live|migrat|seed|reset|clean|watch|dev|fix|update|write", re.I)
QUIET = {"-q", "-qq", "-v", "-x", "--quiet"}


# ---------------------------------------------------------------- what may run before his code

def plain_path(arg: str) -> bool:
    try:
        return not arg.startswith(("-", "/", "~")) and len(resource(arg)) > 1
    except HarnessError:
        return False


def is_test(arg: str) -> bool:
    """A test file or a folder of tests. Any other file would be a program that the plan picked."""
    path = arg.split("::")[0]
    *folders, name = path.split("/")
    return plain_path(path) and (bool({*folders, name} & {"test", "tests", "spec", "specs", "__tests__"}) or bool(re.fullmatch(r"test_.+\.py|.+_test\.\w+|.+\.(?:test|spec)\.\w+", name)))


def own(cmd: list, read) -> bool:
    """Is this one of the project's own test, check or build commands, with nothing but test files behind it?
    read gives a file of the project as it is today, or nothing."""
    # ponytail: npm, pnpm and pytest are what his projects use. make, cargo, go and swift wait for the code until one needs them
    program, *rest = cmd
    if program in ("npm", "pnpm"):
        folder = ""
        if len(rest) > 1 and rest[0] in ("--prefix", "--dir", "-C"):
            folder, rest = rest[1] + "/", rest[2:]
            if not plain_path(folder.rstrip("/")):
                return False
        if rest[:1] == ["run"]:
            rest = rest[1:]
        elif rest[:1] != ["test"]:
            return False
        try:
            scripts = json.loads(read(f"{folder}package.json") or "{}").get("scripts") or {}
        except (ValueError, AttributeError):
            return False
        name, files = (rest or [""])[0], rest[2:] if rest[1:2] == ["--"] else rest[1:]
        return name in scripts and bool(NAME.fullmatch(name)) and not RISKY.search(name) and all(map(is_test, files))
    if program == "uv" and rest[:1] == ["run"]:
        rest = rest[1:]
        while rest and rest[0] in ("-q", "--quiet", "--locked", "--frozen"):
            rest = rest[1:]
        if rest[:1] == ["pytest"]:
            rest = ["python3", "-m", *rest]
    elif program == "python3":
        rest = cmd
    return rest[:3] in (["python3", "-m", "pytest"], ["python", "-m", "pytest"]) and "pytest" in (read("pyproject.toml") or "") and all(a in QUIET or is_test(a) for a in rest[3:])


# ---------------------------------------------------------------- the trial

@step("TRYING")
def trying(run: Run) -> None:
    s, v = run.s, run.s["version"]
    contract, project = json.loads(run.saved(f"v{v}/contract.json")), settings(run)
    commands, protects = {a["id"]: a["cmd"] for a in contract["assertions"]}, set(contract["invariants"])
    packages = {i for i, cmd in commands.items() if i == INSTALL and cmd == project.get("install")}     # from the owner's project file, not from a model
    mine = [i for i, cmd in commands.items() if i not in packages and own(cmd, lambda path: git_text(run.repo, "show", f"{s['base_commit']}:{path}"))]
    waits = sorted(set(commands) - set(mine) - packages)
    ran, left = attempt(run, contract, sorted({*mine, *packages})) if mine else ({}, [])
    if broken := [i for i in packages if i in ran and not ran[i][0]]:
        raise Stop(f"{' '.join(commands[broken[0]])} failed:\n{tail(ran[broken[0]][1])}", "I could not install the packages of the project, so I could not try the planned tests. Nothing is wrong with the plan.",
                   "let me try again once. If it happens again, have the details below looked at", again=300)
    wrong = {i: f"{i}: {commands[i][0]} is not installed on this Mac" for i in waits if not shutil.which(commands[i][0])}
    wrong |= {i: f"{i}: {PROTECTS_NOTHING if i in protects else PROVES_NOTHING}" for i in mine if ran[i][0] != (i in protects)}
    before = min((i for i in waits if i in protects), default=None)       # it may prepare something, such as a database
    doubt = [i for i in mine if i in wrong and i in protects and before is not None and before < i]
    later = [i for i in doubt if i in s.get("later", [])]
    real = [i for i in sorted(wrong) if i not in later]
    if any(i in ran for i in real) and (gone := [a for a in project.get("needs") or [] if not answers(a)]):
        raise Stop(f"Nothing answers at {', '.join(gone)}, and these tests failed: {', '.join(real)}", "The tests of this project need a database or another program that is not running now. Nothing is wrong with the plan.",
                   "start it on your Mac, then let me try again")
    tried = {"ran": {i: ran[i][0] for i in mine}, "waits": waits, "later": later, "left": left, "wrong": [wrong[i] for i in real], "output": {i: tail(ran[i][1]) for i in mine}}
    run.save(f"v{v}/tried.json", dump(tried))
    if not real and not left:
        return show(run, tried)
    why = [wrong[i] for i in real] + ([f"The checks left files behind: {', '.join(left[:10])}. Only folders with these names may stay: {', '.join(contract['scratch']) or 'none'}"] if left else [])
    unsure = [i for i in doubt if i in real]
    mistake(run, "\n".join(why), "\n\n".join(["\n".join(why), said({i: ran[i][1] for i in real if i in ran}), *([
        f"These checks could not be tried, because they are not the project's own test, check or build commands, and wait for the person's yes: {', '.join(waits)}. If {' or '.join(unsure)} fails only because one of them has to run first, "
        "leave it as it is and name it in META_JSON: \"later\": [\"" + '", "'.join(unsure) + "\"]"] if unsure else [])]), "I tried the planned tests on a copy of the project as it is today, before asking you. At least one of them cannot work.", unsure)


PROVES_NOTHING = "this new check already passes on the untouched code, so it proves nothing."
PROTECTS_NOTHING = "this check should protect what works today, but it already fails."


def attempt(run: Run, contract: dict, ids: list) -> tuple:
    """({id: (ok, output)}, files left behind): as the harness does it, in its test slot, in the order of the names, without secrets."""
    # ponytail: after a repair everything runs again, also what passed. Remember results by command if that takes too long
    gate, commit, gov, out = CommandGate({a["id"]: a["cmd"] for a in contract["assertions"]}, contract["gate"]["timeout"]), run.s["base_commit"], open_governor(), {}
    grant = None
    try:
        while grant is None:
            run.check_abort()
            slot = gov.admit(run.s["project"], "build", pid=os.getpid())
            grant = slot["grant"] if slot["admitted"] else pause(slot["retry_after"])
        with council.clone(run, commit, "tree") as tree:
            scratch = tree.parent / "scratch"
            scratch.mkdir()
            for i in ids:
                run.check_abort()
                out |= gate(GateContext(tree, commit, (i,), scratch, gate_env(scratch)))
                if i == INSTALL and not out[i][0]:
                    return out, []
            return out, tree_changes(tree, commit, scratch, contract["scratch"])
    finally:
        if grant:
            gov.release(grant)
        gov.close()


def answers(address: str) -> bool:
    host, port = address.rsplit(":", 1)
    try:
        socket.create_connection((host, int(port)), 2).close()
        return True
    except OSError:
        return False


def tail(text: str, room: int = 2500) -> str:
    """The end of an output, where the reason stands, without colours and secrets."""
    text = redact(re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)).strip()
    return text if len(text) <= room else "[...]\n" + text[-room:].split("\n", 1)[-1]


def said(outputs: dict) -> str:
    """What the checks really printed, for whoever repairs the plan."""
    return "\n\n".join(f"REAL OUTPUT OF {i}\n{tail(text, max(600, 10_000 // len(outputs)) if len(outputs) > 4 else 2500)}" for i, text in outputs.items())


# ---------------------------------------------------------------- what follows

REPAIR = ("(The person has not answered. A program tried the checks of this plan, and something in it cannot work. Repair exactly what is named below and nothing else: the same goal and the same result for the people who use it. "
          "Better change how a check is run, its name or what runs before it. Leave a check out only if it cannot work here, and then say in changed, in plain words, what is no longer tested. Do not ask a question, nobody can answer it now.)")


def mistake(run: Run, why: str, cause: str, what: str, doubt: list = ()) -> None:
    """Something technical in the plan cannot work. That is my work, not the owner's. Only after two repairs he hears of it."""
    s = run.s
    if s.get("repaired", 0) < REPAIRS:
        return run.to("REVISING", why, repairing=True, repaired=s.get("repaired", 0) + 1, cause=cause, doubt=list(doubt), revision=s.get("revision", 0) + 1)
    build.back_to_gate_1(run, why, f"{what} I repaired the plan {times(s['repaired'])}, and it still does not hold up.", cause, doubt=list(doubt))


def times(n: int) -> str:
    return "once" if n == 1 else "two times" if n == 2 else f"{n} times"


def show(run: Run, tried: dict) -> None:
    """His question. From here on these exact files can be approved, and no others."""
    s, v = run.s, run.s["version"]
    text = {name: run.saved(f"v{v}/{name}") for name in s["made"]}
    require(all(t is not None for t in text.values()), f"a file of version {v} was changed before it was shown")
    limits, notes = json.loads(text["goal.json"]) if "goal.json" in text else None, text["03_technical_notes.md"].rstrip("\n")
    changed, contract = "\n".join(f"- {c}" for c in s["changes"][:10]), json.loads(text["contract.json"])
    if len(words := council.words_said(run)) > s.get("folded", 0):      # said while this plan was being made, so it belongs into it
        return run.to("REVISING", "he said something in the meantime", request="\n\n".join(words[s.get("folded", 0):]), folded=len(words), cause="", repairing=False, repaired=0, revision=s.get("revision", 0) + 1)
    if s.get("yes") and not (why := not_the_same(run, s["yes"], contract, limits, s["decisions"], tried)):
        return carry_on(run, s["yes"], changed)
    wait = waits.why_wait(run, contract, tried, s["decisions"], limits) if waits.minutes() else "off"
    alone = "" if wait == "off" or s["plan_only"] else f"I wait for you, because {wait}." if wait else (
        f"If I hear nothing for {waits.minutes()} minutes, I start building it on a separate copy, with everything I recommend. Then I ask you once at the end, when it is finished and checked.")
    message = gates.gate1_message(run, v, contract, s["summary"], s["decisions"], notes, text.get("changes.diff", ""), changed if s["seen"] else "",
                                  gates.who(run, s["chair"], s.get("lost", {})), limits, (in_words(run, tried, "" if s["seen"] else changed), lines(tried)), alone)
    from . import ship
    run.to("WAITING_GATE_1", shown=s["made"], seen=v, read=s["summary"], read_choices=s["decisions"], merge_shown=v if ship.may_merge(run) else 0, cause="", doubt=[], starts_alone=0 if wait else v, yes=0, say=message)


def not_the_same(run: Run, version: int, new: dict, limits: dict | None, decisions: list, tried: dict) -> str:
    """Why his yes to an earlier version does not cover this one, or nothing. He never asked for a change in between: gate_1 takes the yes away then.
    A machine repaired how something is tested or built. The aim, the choices, the limits and what is protected have to be the same."""
    old = json.loads(run.saved(f"v{version}/contract.json") or "null")
    terms = json.loads(run.saved(f"v{version}/goal.json") or "null")
    if not old:
        return "the approved version is gone"
    known, owned = [a["cmd"] for a in old["assertions"]], {p for t in old["tasks"] for p in t["owns"]}
    commands = {a["id"]: a["cmd"] for a in new["assertions"]}
    before = {d["id"]: (d["title"], d["default"]) for d in run.s.get("read_choices") or []}
    return next((why for wrong, why in (
        (new["goal"] != old["goal"], "the aim is another one"),
        (bool(limits) != bool(terms) or limits and any(limits[k] != terms[k] for k in ("goal", "done", "limits")), "what done means is not the same"),
        (limits and not set(limits["paths"]) <= set(terms["paths"]), "it may change more parts of the project"),
        (not set(old["protected"]) <= set(new["protected"]), "less is protected"),
        (any(goal.guarded(p) and p not in owned for t in new["tasks"] for p in t["owns"]), "it changes how the project is installed or tested"),
        (any(commands[i] not in known for i in tried["waits"]), "it runs a command that you have not seen"),
        (any(d.get("matters", True) and before.get(d["id"]) != (d["title"], d["default"]) for d in decisions), "there is a new choice for you")) if wrong), "")


def carry_on(run: Run, version: int, changed: str) -> None:
    """The same work with a repaired plan. The record says that his yes was to another version."""
    s, v = run.s, run.s["version"]
    first = json.loads((run.dir / f"v{version}" / "gate1.json").read_text(encoding="utf-8"))
    gates.record(run, f"v{v}/gate1.json", {"gate": 1, "version": v, "answer": f"carried over from version {version}", "files": s["made"], **{k: first[k] for k in ("draft_pull_request", "merge")}})
    run.to("COMPILING", f"his yes to version {version} covers this repair", shown=s["made"], seen=v, read=s["summary"], read_choices=s["decisions"], merge_shown=v if s.get("auto_merge") else 0, cause="", doubt=[],
           **(goal.begin(run) if goal.is_goal(run) else {}), say=plain.message(run, "I repaired the plan and go on.", [
               ("What happened", f"After your yes, a planned test could not work here. I repaired that. What you get, the choices and the limits are the same, so your yes still counts."),
               ("What changed", changed), ("What happens next", "I go on building. You need not do anything.")], [], [f"Version {v}, repaired from version {version} that you approved."]))


def in_words(run: Run, tried: dict, changed: str) -> str:
    s, n, rest = run.s, len(tried["ran"]) - len(tried["later"]), len(tried["waits"]) + len(tried["later"])
    after = "If one of them does not work then, I build nothing and repair the plan. I ask you again only if something that you decided would change."
    return " ".join(x for x in (
        f"After the start with version {s['seen']}, one of the tests that had to wait for it did not work. Nothing was built." if s["seen"] and (run.dir / f"v{s['seen']}" / "gate1.json").exists() else "",
        f"I repaired the plan {times(s['repaired'])}, because a test could not work." if s.get("repaired") else "",
        f"None of the {rest} planned tests could run yet, because they are not the project's own commands. They run right after your yes. {after}" if not n else
        f"I ran all {n} planned tests on a copy of the project as it is today, and they do what they should." if not rest else
        f"I ran {n} of the {n + rest} planned tests on a copy of the project as it is today, and they do what they should. The rest can only run after your yes. {after}") if x) + (f"\nWhat I changed in the plan:\n{changed}" if changed else "")


def lines(tried: dict) -> list:
    word = lambda i: "waits for your yes, it needs one that waits" if i in tried["later"] else "waits for your yes" if i in tried["waits"] else "works today" if tried["ran"][i] else "fails today, as it must"
    return [f"{i}: {word(i)}" for i in sorted([*tried["ran"], *tried["waits"]])]
