"""What happens when the owner does not answer. tick looks, no model is asked.
One reminder for each thing that waits. After that, a question about a taste or a wording may be settled as recommended, if he has switched that on.
A plan that needs nothing from him first starts after a few minutes, on a separate copy: begin_alone.
Never without him: whether an idea is right, a limit, a review that says no, a step that does not work, anything on GitHub or live."""
import contextlib
import time

from . import gates, goal, plain, run as runs
from .bridge import LanderBusy, file_lock
from .run import Run, config

WAITING = ("WAITING_KIND", "WAITING_IDEA", "WAITING_GATE_1", "WAITING_GATE_2", "ESCALATED")
OLD = 48        # hours. Whatever has waited longer than this was left on purpose


def minutes() -> int:
    """How long a finished plan waits for him before the building starts without him. 0: it always waits."""
    return config("council.yaml")["unanswered"].get("build", 0)


def announce(run: Run) -> str:
    """What happens after the plan, for the messages before it."""
    return "Only your yes to it, with your 6-digit code, starts the building." if not minutes() or run.s["plan_only"] else (
        f"You say yes to it with your 6-digit code. If you do not answer within {minutes()} minutes and nothing in it needs you first, I start building on a separate copy, and you say yes to the finished result instead.")


def why_wait(run: Run, contract: dict, tried: dict, decisions: list, limits: dict | None) -> str:
    """Why this plan cannot start without him, or nothing. Building on a separate copy with the project's own commands can be thrown away. Everything else waits."""
    return next((why for wrong, why in (
        (run.s["plan_only"], "you asked for a plan only"),
        (any(d.get("matters", True) for d in decisions), "one of the choices above decides the direction, and it is yours"),
        (bool(tried["waits"] or tried["later"]), "it needs commands that are not the project's own, and those run only after your yes"),
        (any(map(goal.guarded, [*(p for t in contract["tasks"] for p in t["owns"]), *(limits or {}).get("paths", [])])), "it changes how the project is installed or tested")) if wrong), "")


def begin_alone(run: Run) -> None:
    """The owner asked for this.
    Not his approval, and never written down as one: nothing leaves the separate copy before his yes with a code at the end."""
    with contextlib.suppress(LanderBusy), file_lock(run.dir / "driver.lock", 1):
        s = run.s
        if not may_begin(run, s, time.time()):  # he was faster
            return
        files = gates.unchanged(run, f"v{s['version']}")
        gates.record(run, f"v{s['version']}/gate1.json", {"gate": 1, "version": s["version"], "answer": "nobody answered", "alone": True, "files": files, "draft_pull_request": False, "merge": False})
        run.to("COMPILING", "nobody answered, so the work began", auto_pr=False, auto_merge=False, began_alone=True, yes=0, **(goal.begin(run) if goal.is_goal(run) else {}), say=plain.message(run, "I heard nothing, so I start building.", [
            plain.about(run), ("What I decided", "I take what I recommended in the plan. Everything stays on a separate copy, and nothing is published."),
            ("What happens next", "You need not do anything. When it is finished and checked, I ask you once whether it may go into the project.")],
            [("Yes, I agree with the plan", f"/ml {run.id} approve", gates.CODE), ("Tell me something that should be different", f"/ml {run.id}", "your words"), ("Stop it", f"/ml {run.id} abort", "")]))


def may_begin(run: Run, s: dict, now: float) -> bool:
    """Only the version that announced it, only if nothing newer was asked, and only if the message has reached him."""
    from . import outbox
    return bool(s["state"] == "WAITING_GATE_1" and minutes() and s.get("starts_alone") == s["version"] and now - s["since"] >= minutes() * 60 and not gates.unsettled(run) and not outbox.pending(run))


def look(run: Run) -> None:
    cfg, now = config("council.yaml")["unanswered"], time.time()
    if may_begin(run, run.s, now):              # at any hour: he said ten minutes
        begin_alone(run)
    if not cfg["from"] <= time.localtime(now).tm_hour < cfg["to"]:
        return
    told = {e["about"]: e["ts"] for e in run.log.read() if e["kind"] == "reminder"}
    due = lambda since: cfg["remind"] <= (now - since) / 3600 < OLD
    if goal.going(run.s) and run.state not in runs.FINISHED:
        for q in goal.open_questions(run):
            about, may = f"question {q['id']} of version {run.s['version']}", cfg["decide"] and harmless(q)
            if about in told:
                if may and now - told[about] >= cfg["decide"] * 3600:
                    settle(run, q)
            elif due(asked_at(run, q)):
                run.log.append("reminder", about=about, say=goal.question_message(run, q, "This is a reminder, and the only one. " + (
                    f"If I hear nothing for another {cfg['decide']} hours, I go on as I recommend. In that case I ask you before the result goes into the project." if may else "I do not decide this without you.")))
    about = f"{run.state} {run.s['since']}"
    if run.state in WAITING and about not in told and due(run.s["since"]):
        run.log.append("reminder", about=about, say=plain.message(run, f"a reminder, and the only one. This {gates.phrase(run)}.", [
            plain.about(run), gates.advice(run) or ("", ""), ("What happens next", "Nothing until you answer. My last message about it says how.")]))


def harmless(q: dict) -> bool:
    """A choice inside what his code allowed. It opens no file and no command, and no reviewer or test has said no."""
    return q["about"] == "words" and not q["paths"] and not q["commands"]


def asked_at(run: Run, q: dict) -> float:
    return next(e["ts"] for e in run.log.read() if e["kind"] == "state" and q["id"] in e["put"].get("asked", []) and e["put"].get("version", run.s["version"]) == run.s["version"])


def settle(run: Run, q: dict) -> None:
    """Not his approval, and it is never written down as one: alone says that nobody answered."""
    with file_lock(run.dir / "answers.lock", 10):
        if q["id"] in goal.replies(run):        # he was faster
            return
        run.log.append("reply", question=q["id"], version=run.s["version"], choice="yes", text="", paths=[], commands=[], alone=True, say=plain.message(run, "I went on without your answer.", [
            ("What I decided", f"{q['question']} I go on as I recommended: {q['recommend']}"),
            ("What happens next", "The work goes on. I ask you before the result goes into the project, and you can still say no then.")], [("Stop everything", f"/ml {run.id} abort", "")]))
