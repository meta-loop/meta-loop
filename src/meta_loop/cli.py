"""Commands. Whoever carries a reply, it ends in the same few functions."""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import build, council, gates, goal, ideas, outbox, phone, run as runs, ship, trial  # noqa: F401  (build, council, goal, ideas and ship register their steps)
from .bridge import HarnessError, git, harness, require


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="meta-loop", description="A rough idea in, reviewed and shipped code out")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="start a run and return at once")
    p.add_argument("--brief", help="a file, or the text itself")
    p.add_argument("--dry-run", action="store_true", help="the whole way with canned answers, in a temporary folder. Costs nothing")
    p.add_argument("--project"), p.add_argument("--repo"), p.add_argument("--base")
    p.add_argument("--profile", default="standard"), p.add_argument("--plan-only", action="store_true")
    p = sub.add_parser("status", help="short enough for a phone")
    p.add_argument("id", nargs="?"), p.add_argument("--json", action="store_true")
    p = sub.add_parser("resume", help="answer at this keyboard")
    p.add_argument("id")
    how = p.add_mutually_exclusive_group(required=True)
    how.add_argument("--approve", metavar="TEXT"), how.add_argument("--retry", action="store_true")
    how.add_argument("--guidance", metavar="TEXT"), how.add_argument("--accept-findings", metavar="REASON")
    how.add_argument("--abort", action="store_true")
    how.add_argument("--recommend", metavar="TEXT", help="tell the owner's phone what is recommended now. Whoever advises him in a session says it here first")
    p.add_argument("--code", default="")
    p = sub.add_parser("answer", help='any reply, word for word: "ml 7f3k defaults 492039"')
    p.add_argument("text", nargs="*")
    p.add_argument("--carrier", choices=("model", "direct", "telegram"), default="model",
                   help="direct: no model touched this text. telegram: only for the plugin in Hermes, with the text on stdin")
    for name in ("--user", "--chat", "--thread", "--message", "--odd"):
        p.add_argument(name, default="", help=argparse.SUPPRESS)
    for name, text in (("pr", "push the approved commit and open a draft pull request"), ("merge", "merge it. Only from a terminal"),
                       ("deploy", "run the project's deploy command once. Only from a terminal")):
        p = sub.add_parser(name, help=text)
        p.add_argument("id"), p.add_argument("--code", default="")
    sub.add_parser("verify", help="run the approved checks again").add_argument("id")
    sub.add_parser("clean", help="remove worktrees and merged branches of a finished run").add_argument("id")
    sub.add_parser("doctor", help="what is missing on this Mac").add_argument("--project")
    sub.add_parser("tick", help="restart what should be working; launchd runs this")
    for name in ("_drive", "_deliver"):
        sub.add_parser(name).add_argument("id")
    a = ap.parse_args(argv)
    try:
        runs.set_path()
        return COMMANDS[a.cmd](a) or 0
    except gates.Question as q:                 # for whoever carries the reply: print it, it is meant for the owner
        print(q)
        return 1
    except (HarnessError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 1


def carrier() -> str:
    """Only a person sits at a terminal. Without one, a model may have typed this."""
    return "keyboard" if sys.stdin.isatty() else "model"


def cmd_run(a) -> None:
    if a.dry_run:
        from . import fake
        return fake.dry_run()
    require(a.brief and a.project, "a run needs --brief and --project")
    brief = a.brief
    if len(brief) < 1000 and os.path.isfile(os.path.expanduser(brief)):
        brief = open(os.path.expanduser(brief), encoding="utf-8").read()
    run = runs.create(brief, a.project, a.repo, a.base, a.profile, a.plan_only)
    runs.start(run)
    print(f"{run.id} started for {runs.label(run)}. See: {gates.terminal(run, 'status').removesuffix(' --code')}")


def cmd_status(a) -> None:
    chosen = [runs.Run(a.id)] if a.id else runs.all_runs()
    if a.json:
        print(json.dumps([r.s for r in chosen] if not a.id else chosen[0].s, indent=1, ensure_ascii=False))
    elif not chosen:
        print("No runs yet.")
    else:
        print("\n\n".join(status_text(r, bool(a.id)) for r in chosen))


def status_text(run, full: bool = True) -> str:
    return "\n".join(phone.status(run)) if full else f"{run.id} {runs.label(run)}: {phone.line(run)}{goal.where(run)}"


def cmd_answer(a) -> None:
    if a.carrier == "telegram":                 # no code in the process list, and the reply goes to Telegram
        return phone.heard(sys.stdin.read(), a.user, a.chat, a.thread, a.message, a.odd)
    print(gates.answer(" ".join(a.text), a.carrier))


def cmd_resume(a) -> None:
    if a.recommend:
        return print("\n".join(gates.recommend(runs.Run(a.id), a.recommend)))
    words = ("abort" if a.abort else "retry" if a.retry else f"guidance {a.guidance}" if a.guidance else
             f"accept {a.accept_findings}" if a.accept_findings else a.approve)
    print(gates.answer(f"ml {a.id} {words} {a.code}", carrier()))


def cmd_ship(a) -> None:
    print(gates.answer(f"ml {a.id} {a.cmd} {a.code}", carrier()))


def cmd_verify(a) -> int:
    good, text = ship.verify(runs.Run(a.id))
    print(text)
    return 0 if good else 1


def cmd_clean(a) -> None:
    print("\n".join(ship.clean(runs.Run(a.id))))


def cmd_doctor(a) -> int:
    """Looks from the configured PATH, because launchd and Hermes have no other. Says that a key exists, never what it is."""
    problems = 0

    def line(good, what, text=""):
        nonlocal problems
        problems += not good
        print(f"{'ok     ' if good else 'PROBLEM'} {what}{': ' + str(text) if text else ''}")
    h = harness("doctor")
    for key in ("python", "git", "sqlite_wal", "event_log", "memory_pressure", "config", "approver"):
        line("PROBLEM" not in str(h[key]), f"harness {key}", str(h[key]).replace("PROBLEM: ", ""))
    cfg, known = runs.config("council.yaml"), runs.config("projects.yaml")
    for name, m in cfg["members"].items():
        line(shutil.which(m["run"][0]), name, shutil.which(m["run"][0]) or f"{m['run'][0]} is not on the PATH")
    line(shutil.which("gh"), "gh", shutil.which("gh") or "needed for pull requests")
    print("        programs for checks:", ", ".join(p if shutil.which(p) else f"{p} (missing)" for p in cfg["allowed_programs"]))
    sink = known.get("sink", "file")
    print("        messages go to:", "~/.meta-loop/messages.log" if sink == "file" else " ".join(sink))
    if sink != "file":
        line(shutil.which(os.path.expanduser(sink[0])), "message program", sink[0])
    for name in [a.project] if a.project else known["projects"]:
        try:
            p = runs.project_config(name)
            repo = Path(p["repo"]).expanduser()
            git(repo, "rev-parse", "--verify", f"refs/heads/{p.get('base', 'main')}")
            line("logins" in p, name, repo if "logins" in p else "no logins in the project file yet")
            if t := known.get("telegram"):
                print(f"        {name} messages: telegram:{t['chat']}:{p.get('topic') or t['topic']}")
            for variable, folder in (p.get("logins") or {}).items():
                line(Path(folder).expanduser().is_dir(), f"{name} {variable}", folder)
            if "install" in p:
                line(*node_version(repo, p.get("base", "main"), p["install"], f"{name} node"))
            for address in p.get("needs") or []:
                line(trial.answers(address), f"{name} needs {address}", "it answers" if trial.answers(address) else "nothing answers there, so its tests will fail")
        except HarnessError as exc:
            line(False, name, exc)
    return 1 if problems else 0


def node_version(repo: Path, base: str, install: list, what: str) -> tuple:
    """The version that the checks would use against engines in package.json. Reads only the usual form, >=24.7."""
    folder = install[install.index("--prefix") + 1] + "/" if "--prefix" in install else ""
    wants = json.loads(git(repo, "show", f"{base}:{folder}package.json").stdout).get("engines", {}).get("node", "")
    try:
        has = subprocess.run(["node", "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
    except OSError:
        return False, what, "node is not on the PATH"
    number = lambda text: tuple(int(n) for n in re.findall(r"\d+", text)[:2])
    good = number(has) >= number(wants) if re.fullmatch(r">=\s*[\d.]+", wants) else True
    return good, what, f"{has}, the project asks for {wants or 'nothing special'}"


def cmd_tick(a) -> None:
    started = runs.tick()
    if started:
        print("restarted", *started)


COMMANDS = {"run": cmd_run, "status": cmd_status, "resume": cmd_resume, "answer": cmd_answer, "pr": cmd_ship, "merge": cmd_ship, "deploy": cmd_ship,
            "verify": cmd_verify, "clean": cmd_clean, "doctor": cmd_doctor, "tick": cmd_tick,
            "_drive": lambda a: runs.drive(runs.Run(a.id)) and None, "_deliver": lambda a: outbox.deliver(runs.Run(a.id))}

if __name__ == "__main__":
    sys.exit(main())
