"""What the owner is asked, and what his replies mean. Replies are read by code. An approval is a 6-digit
code that works once, tied to the hashes of the files that were shown."""
import json
import re

from . import council, goal, ideas, plain, run as runs, waits
from .bridge import ROOT, HarnessError, LanderBusy, answer_question, atomic_write, check_code, file_lock, guide
from .plain import CODE, PARTS
from .run import Run, sha


class Question(Exception):
    """The reply was not accepted. Nothing changed. The text says what to do."""


# ---------------------------------------------------------------- messages

def terminal(run: Run, word: str, *more) -> str:
    """A command that works when the owner pastes it: `meta-loop` alone is not installed."""
    return " ".join([f"uv run --project {runs.short(ROOT)} meta-loop", word, run.id, *more, "--code"])


def replies(run_id: str, decisions: list) -> list:
    """What the owner can answer to a plan. The example uses a real decision and an option that is not recommended."""
    other = next((f"{d['id']} {o}" for d in decisions for o in d["options"] if o != d["default"]), None)
    return [("Yes, with everything I recommend" if other else "Yes, build it", f"/ml {run_id} approve", CODE),
            *([("Yes, but choose differently, for example", f"/ml {run_id} approve, except {other}", "")] if other else []),
            ("Change something", f"/ml {run_id}", "what should be different"), ("Stop it", f"/ml {run_id} abort", "")]


def older(run: Run) -> list:
    """The answers while something newer than the plan is on the table. The plan needs its number then, and is not called recommended."""
    v = run.s["version"]
    if not seen(run):
        return [*([("Yes, repair it", f"/ml {run.id} repair the plan", "")] if REPAIR in "".join(advice(run)) else []), ("Answer in your own words", f"/ml {run.id}", "your answer"), ("Stop it", f"/ml {run.id} abort", "")]
    return [("Answer in your own words", f"/ml {run.id}", "your answer"), (f"Build version {v} anyway, as it is", f"/ml {run.id} approve version {v}", CODE), ("Stop it", f"/ml {run.id} abort", "")]


def seen(run: Run) -> bool:
    """Was he shown the newest version of the plan? One whose checks do not work is never shown, and cannot be approved."""
    return run.s.get("seen", run.s["version"]) == run.s["version"]


def typed(options: list) -> str:
    return "\n".join(f"{why}: {command}{f' and {then}' if then else ''}" for why, command, then in options)


def gate1_message(run: Run, version: int, contract: dict, summary: dict, decisions: list, notes: str, diff: str = "", changed: str = "", worked: str = "", limits: dict | None = None, tried: tuple = ("", []), alone: str = "") -> list:
    from . import ship
    s, may, invariant = run.s, council.allowance(run), set(contract["invariants"])
    read, new = s.get("read") or {}, [d for d in decisions if d not in (s.get("read_choices") or [])]      # what he has read in an earlier version
    drafts, live = ship.has_remote(run) and not s["plan_only"], runs.settings(run).get("merge_deploys")
    merges = ship.may_merge(run)
    short = diff if len(diff) <= 1500 else diff[:1500] + f"\n[{len(diff) - 1500} more characters in v{version}/changes.diff]"
    return plain.message(run, f"{SHOWN}{f' This is version {version}.' if version > 1 else ''}", [
        ("What is different now", changed), *plain.news({h: summary[h] for h in PARTS}, read), *(goal.asked_parts(limits) if limits and not read else []), ("Who worked on it", "" if read else worked),
        ("Live, cost, undo", " ".join([
            "Nothing is built and nothing goes live, because you asked for a plan only." if s["plan_only"] else "Nothing goes live with this yes." + (
                f" Later, your last yes puts it live at once: {live}." if live else ""), council.quota(run), *([] if s["plan_only"] else [
                    "Until the result is on GitHub, everything can be thrown away. What was uploaded there cannot be taken back completely." + (f" {TAKE_BACK}" if merges else "") if drafts else
                    "Until your last yes, everything can be thrown away."])])),
        ("What you decide",
            plain.choices(new) + ("\nThe other choices are the same as before. You find them in the details." if len(new) < len(decisions) else "") if new else
            "Only whether I build it. The open choices are the same as before, and I take what I recommended. You find them in the details." if decisions else
            "Only whether I build it. There are no open choices. I recommend yes, if the points above are what you want."),
        ("If you do not answer", alone),
        ("What happens next", "After your yes I test whether the plan holds up. Then this ends." if s["plan_only"] else
         ("After your yes I build it step by step on a separate copy. An AI from another company checks every step, and at the end everything together. " if limits else
          "After your yes I build it on a separate copy, and an AI from another company checks it. ") + (
             "If that and every test find nothing wrong, I put the result into the project without asking you again. Otherwise I ask first. " if merges else
             "If that finds nothing wrong, I put the result on GitHub as a draft without asking you again. Otherwise I ask first. " if drafts else "Then I ask you whether it may go into the project. ") +
         "You hear from me when it is finished, or if I am stuck." + (f" There is no message for every step. `/ml {run.id}` tells you at any time where it stands." if limits else ""))],
        replies(run.id, decisions), [
        *(x for h, t in (*(goal.in_full(limits) if limits else []), ("What I tried before asking", tried[0])) if t for x in (h.upper(), t, "")),
        *plain.whole({h: summary[h] for h in PARTS}, read), *(["ALL OPEN CHOICES", plain.choices(decisions), ""] if len(new) < len(decisions) else []),
        "GOAL", contract["goal"], "", "THE FULL PLAN", contract["spec"].strip(), "", "TECHNICAL DECISIONS, ALREADY MADE", notes.strip() or "none", "",
        *(["YOUR TEXTS, WORD FOR WORD IN THE PLAN", *s["texts"], ""] if s.get("texts") else []),
        "COMMANDS THAT WILL RUN",
        *(f"{a['id']} ({'must keep passing' if a['id'] in invariant else 'new'}): {shown(a['cmd'])}" for a in contract["assertions"]), "",
        *(["TRIED ON THE PROJECT AS IT IS TODAY", *tried[1], ""] if tried[1] else []),
        *(["Later steps may run these commands with other test files from " + ", ".join(limits["test_folders"]) + ", and no other command.", "",
           "FILES THAT ANY STEP MAY CHANGE", ", ".join(limits["paths"]), "", "FILES THAT THE FIRST LIST OF STEPS CHANGES"] if limits else ["FILES THAT MAY CHANGE"]), *(f"{t['id']}: {', '.join(t['owns'])}" for t in contract["tasks"]),
        f"Protected: {', '.join(contract['protected']) or 'nothing'}", "",
        *(["AFTER THE REVIEW", MERGE_RULE if merges else DRAFT_RULE, ""] if drafts else []),
        "THIS RUN MAY TAKE", *([f"{limits['limits']['max_steps']} steps, attempts included, and {limits['limits']['max_hours']} hours of work"] if limits else []), f"{may['requests']} requests in all, {council.human(may['building'])} tokens for building, "
                             f"{council.human(may['thinking'])} tokens for leader, council and review. If that is not enough, I take a quarter more by myself, up to {runs.MORE} times, and tell you each time. Then I ask.", "",
        "USED SO FAR", *council.usage_lines(run),
        *(["", "CHANGED SINCE THE LAST VERSION", short] if diff else [])])


SHOWN, REPAIR = "may I build this?", "Whether I repair the plan."
DRAFT_RULE = ("If the review is green and by an uninvolved company, I push the commit and open a draft pull request without asking you again. "
              "If a test on GitHub fails then, I repair it and go through all of that again, up to four times. The repair may also change the files that the failed test names, never protected ones. Otherwise I ask first. Your code for this plan covers that. A merge always needs its own code.")
MERGE_RULE = ("If the review is green and by an uninvolved company, I push the commit, open a draft pull request, wait for the checks on GitHub and merge exactly that commit, without asking you again. "
              "If a test on GitHub fails, I repair it and go through all of that again, up to four times. The repair may also change the files that the failed test names, never protected ones. If anything is still red, missing or in doubt, I ask first. Your code for this plan covers that. Nothing is deployed.")


def same_plan(run: Run, first: str, what: str) -> list:
    """The plan did not change. A plain approve does not mean it any more."""
    return plain.message(run, first, [plain.about(run), ("What you decide", what), ("What happens next", "Nothing until you answer. Your answer builds nothing: I use it for the next version of the plan, and then you decide.")],
                         older(run), [f"Version {run.s['version']} of the plan is unchanged."])


def shown(cmd: list) -> str:
    """The exact arguments. Quotes only where a space would mislead."""
    return " ".join(json.dumps(a, ensure_ascii=False) if re.search(r"[\s\"']", a) else a for a in cmd)


# ---------------------------------------------------------------- replies

class NotNow(Question):
    """The run asks nothing at the moment, so his words could not be used."""


def answer(text: str, carrier: str = "model") -> str:
    """One entry point for every reply, whoever carries it. Returns what happens next, or raises Question."""
    m = re.fullmatch(r"\s*(?:/?ml)\s+([a-z0-9]{4})(?:\s+(.*?))?\s*", text, re.S | re.I)
    if not m:
        raise Question("I cannot read that. Please write /ml, then the four characters of the run, then your answer. /ml alone shows all runs.")
    try:
        run = Run(m[1].lower())
    except HarnessError as exc:
        raise Question(str(exc)) from None
    words, code = m[2] or "", None
    if c := re.fullmatch(r"(?:(.*?)\s+)?(\d{6})", words, re.S):
        words, code = c[1] or "", c[2]
    words = short(run, words)
    if words.lower() == "abort":
        return abort(run)
    try:
        if goal.takes(run, words):              # counts at once, also while the run is working
            said = goal.reply(run, words, code)
            goal.wake(run)
            return sent(run, said)
        with file_lock(run.dir / "driver.lock", 10):
            state = run.state
            if state not in REPLIES:
                if said := while_working(run, words, code, carrier):
                    return sent(run, said)
                raise NotNow(f"{run.id} is not waiting for an answer. It {phrase(run)}.")
            said = REPLIES[state](run, words, code, carrier)
    except LanderBusy:
        if said := while_working(run, words, code, carrier):
            return sent(run, said)
        raise NotNow(f"{run.id} is working right now ({phrase(run)}). Answer again when it asks you something.") from None
    return sent(run, said)


NOTES = ("FRAMING", "RESEARCH", "COUNCIL_R1", "COUNCIL_R2", "SYNTHESIZING", "TRYING", "REVISING", "COMPILING", "EXECUTING", "NEXT_STEP", "PLANNING")     # before the last review has begun


def while_working(run: Run, words: str, code: str | None, carrier: str) -> list:
    """What he says without being asked is kept and built in.
    Only from himself, never through a model. It widens no limit, runs no command and approves nothing. Empty: nothing here to keep."""
    low = words.lower().split()
    if run.state in runs.RESTING:               # it came to rest just now, so the answer belongs to its question
        return []
    if low[:1] == ["approve"] and len(low) == 1:
        return late_yes(run, code)
    if carrier == "model" or ideas.is_question(run) or run.state not in NOTES and not (run.state == "VERIFYING" and goal.in_step(run.s)) or len(low) < 3 or low[0] in {*LATER, "approve", "defaults", "build", "goal"}:
        return []
    if len(words) > 2000:
        raise Question("A message may have at most 2,000 characters.")
    say = accepted(run, "I have noted that.", "I build it in without asking you again, and the last check looks whether it is there. The work goes on in the meantime.", [("What you wrote", words)])
    run.log.append("word", text=words, carrier=carrier, say=say)
    return say


def late_yes(run: Run, code: str | None) -> list:
    """The work began without his answer, and now it comes. It counts for the same files, so nothing has to be asked at the end."""
    from . import ship
    s, file = run.s, f"v{run.s['version']}/gate1.json"
    if not s.get("began_alone") or run.state not in NOTES and run.state != "VERIFYING":
        return []
    for name_, known in json.loads((run.dir / file).read_text(encoding="utf-8"))["files"].items():
        if sha((run.version / name_).read_text(encoding="utf-8")) != known:
            raise Question(f"Something was changed after I showed it to you, so nothing is approved. I recommend that you stop this run: /ml {run.id} abort\n\nDetails: {name_}")
    use_code(code)
    drafts = ship.has_remote(run)
    merges = drafts and s.get("merge_shown") == s["version"] and ship.may_merge(run)
    record(run, f"v{s['version']}/gate1-later.json", {"gate": 1, "version": s["version"], "answer": "yes, after the start", "draft_pull_request": drafts, "merge": merges})
    say = accepted(run, "you said yes to the plan.", "The work is already going on. " + ("If nothing is wrong at the end, I put the result into the project without asking you again." if merges else
                   "If nothing is wrong at the end, I put the result on GitHub as a draft without asking you again." if drafts else "At the end I ask you whether it may go into the project."))
    run.log.append("approved", put={"auto_pr": drafts, "auto_merge": merges, "began_alone": False, "yes": s["version"]}, say=say)
    return say


def short(run: Run, words: str) -> str:
    """A short answer in the words of my own last question: "repair" for "Yes, repair it". Only where the answer needs no code, so this never builds, runs or ships anything."""
    core, last = lambda text: set(re.findall(r"\w+", text.lower())) - FILLER, next((e["say"] for e in reversed(run.log.read()) if e.get("say")), [])
    found = {m[2] for m in re.finditer(rf"^([^`\n]+): `/ml {run.id} ([^`\n]+)`$", "\n".join(last), re.M) if "for example" not in m[1] and core(m[1]) == core(words)}
    return found.pop() if core(words) and len(found) == 1 else words


def sent(run: Run, said: list) -> str:
    from . import outbox
    if run.state not in runs.RESTING and not runs.is_live(run):
        runs.start(run)
    outbox.kick(run)
    return "\n".join(said)


def phrase(run: Run) -> str:
    """What the run is doing, in everyday words: "7f3k ..."."""
    s = run.s
    if s["state"] == "SHIPPED" and not s.get("merged"):
        return "is finished: the draft on GitHub waits for your last yes"
    return runs.WAITS.get(s["state"]) or f"is {runs.WORKING.get(s['state'], 'working')}" + (" and tries that once more by itself" if runs.tries(run) else "")


def abort(run: Run) -> str:
    """Needs no code: it ships and deletes nothing."""
    if run.state in (*runs.FINISHED, "SHIPPING"):
        raise Question(f"{run.id} cannot be stopped any more. It {phrase(run)}.")
    run.log.append("abort")
    try:
        with file_lock(run.dir / "driver.lock", 0.1):
            run.to("ABORTED", "stopped by the owner")
            return f"{run.id} stopped. {runs.left_as_is(run.s)}"
    except LanderBusy:
        return f"{run.id} stops within a minute. {runs.left_as_is(run.s)}"


def unchanged(run: Run, folder: str) -> dict:
    """The files are still the ones that were shown, or nothing can be approved."""
    files = run.s["shown"]
    for name, known in files.items():
        path = run.dir / folder / name
        if not path.is_file() or sha(path.read_text(encoding="utf-8")) != known:
            raise Question(f"Something was changed after I showed it to you, so nothing is approved. I recommend that you stop this run: /ml {run.id} abort\n\nDetails: {name}")
    return files


def use_code(code: str | None, check=check_code) -> None:
    """Uses the code up, so this is always the last question before something happens."""
    if not code:
        raise Question("Please add the 6-digit code from your authenticator app at the end.")
    try:
        check(code)
    except HarnessError as exc:
        if "code" not in str(exc):
            raise
        raise Question("Too many wrong codes. For your safety no code works for the next 15 minutes." if "locked" in str(exc) else
                       "That code is wrong or was already used. Each code works once: wait for the next code in your app and answer again.") from None


def accepted(run: Run, what: str, will: str, parts: list = (), details: list = ()) -> list:
    """Every answer that counts is repeated to the owner, with what it will do."""
    return plain.message(run, f"understood, {what}", [*parts, ("What happens next", will)], [], details)


def leaders() -> dict:
    """Everyday name: member, for every AI that may lead."""
    return {council.NAMES.get(m, m).lower(): m for m in runs.config("council.yaml")["chair"]}


def name(member: str) -> str:
    return council.NAMES.get(member, member)


def names(members) -> str:
    *first, last = map(name, members)
    return f"{', '.join(first)} and {last}" if first else last


REASONS = ((": rate_limit", "its quota is used up"), ("quota", "its quota is used up"), (": auth", "it needs a new sign-in on your Mac"),
           (": outage", "its service was down"), ("unusable answer", "its answer could not be used"), ("answered nothing", "it gave no answer"))


def missing(lost: dict, later=()) -> str:
    """Who gave nothing, and why, in everyday words. later: they did an earlier part."""
    why = lambda text: next((plain_ for mark, plain_ in REASONS if mark in text), "it stopped with an error")
    return " ".join(f"{name(m)} was missing{' later' if m in later else ''}: {why(text)}." for m, text in lost.items())


def who(run: Run, writer: str, lost: dict) -> str:
    """Who did what for this plan. Read from the log, never from what a model says about it."""
    s = run.s
    studied, answered = council.author(run, s["framed"]) if s.get("framed") else writer, sorted(s.get("answers", []), key=name)
    lost = {m: why for m, why in lost.items() if m != writer}
    return " ".join(x for x in (
        f"{name(writer)} studied the project and wrote the plan." if studied == writer else f"{name(studied)} studied the project. {name(writer)} wrote the plan.",
        f"{names(answered)} answered separately." if answered else "",
        f"{missing(lost, (studied, *answered))} I went on without." if lost else "") if x)


def others(run: Run, lead: str) -> list:
    """Who answers besides the leader, as far as they are there."""
    everybody, gone = [m for m in runs.config("council.yaml")["council"] if m != lead], {p for p, _, _, blocked, _ in council.windows(run) if blocked}
    return [m for m in everybody if m not in gone] or everybody


def idea_message(run: Run, idea: dict, text: str, version: int, lead: str, lost: dict, old: dict = {}) -> list:
    """Who does what is written here and not by a model: one promised "Claude will lead", and nothing made that true."""
    questions, ask = ideas.look_up(run, text)
    other = next((m for m in leaders().values() if m != lead), lead)
    return plain.message(run, f"is this what you mean?{f' This is version {version}.' if version > 1 else ''}", [
        *plain.news(idea, old), *(ideas.searches(questions, ask) if questions or ask else []),
        ("Live, cost, undo", f"Nothing is built and nothing goes live. {council.quota(run)}"),
        ("What you decide", "Whether I understood you. I recommend ok, if everything under \"What I assumed\" is right."),
        ("What happens next", (f"{missing(lost)} So another AI leads this time. " if lost else "") + f"{name(lead)} leads and has studied the project. After your ok, {names(others(run, lead))} each answer separately from its notes, "
         f"and {name(lead)} writes the plan from all of it. If one of them does not answer, I go on and tell you. " + ("" if questions else "Nothing is looked up on the internet, because this does not need it. ") + f"Then you get the plan. {waits.announce(run)}")],
        [("Yes, that is it", f"/ml {run.id} ok", ""), ("Yes, but another AI should lead", f"/ml {run.id} ok, {name(other).lower()} leads", ""),
         ("Something is wrong or missing", f"/ml {run.id}", "your correction in your own words"), ("Stop it", f"/ml {run.id} abort", "")],
        [*plain.whole(idea, old), "USED SO FAR", *council.usage_lines(run)])


def confirm_idea(run: Run, words: str, code: str | None, carrier: str) -> list:
    """The one answer that needs no code: it can only start the council. It approves nothing that builds, runs or ships."""
    text, fixes = f"{words} {code or ''}".strip(), run.s.get("corrections", [])     # six digits at the end may belong to the text
    if m := re.fullmatch(r"ok(?:ay)?(?:\W+(\w+) leads?)?(\W+(?:and\W+)?(?:then\W+)?build(?: it| them)?)?\W*", words.lower()):
        if m[1] and m[1] not in leaders():
            raise Question(f"{m[1].capitalize()} cannot lead. These can: {', '.join(x.capitalize() for x in leaders())}. For example: /ml {run.id} ok, codex leads")
        unchanged(run, "")
        lead = leaders()[m[1]] if m[1] else run.s["chair"]
        question, on = ideas.is_question(run), bool(m[2])      # on: straight to a plan for what comes out. The plan still needs his code
        say = accepted(run, "the question is right." if question else "the idea is right.", f"Several AIs now work on it separately, and {name(lead)} leads. Nothing is built. " + (
            "Then you get my recommendation, and I go straight on and plan what I can build of it. Only your yes to that plan, with your 6-digit code, starts the building." if question and on else
            "Then you get one message with my recommendation." if question else f"Then you get the plan. {waits.announce(run)}"))
        run.to("RESEARCH" if question or ideas.look_up(run, run.saved(run.s["framed"]))[0] else "COUNCIL_R1", chair=lead, say=say, **({"then_build": on} if question else {}))
        return say
    if len(text.split()) < 2 or re.fullmatch(r"(?:defaults?|approve)\W*", words.lower()):
        raise Question(f"This is only about the idea. Please answer one of:\nYes, that is it: /ml {run.id} ok\nSomething is wrong: /ml {run.id} and your correction in your own words\nStop it: /ml {run.id} abort")
    if len(fixes) >= 5:
        raise Question(f"You have corrected this idea five times. I recommend a new brief: stop this one with /ml {run.id} abort and start again. Or say /ml {run.id} ok")
    if len(text) > 2000:
        raise Question("A correction may have at most 2,000 characters.")
    say = accepted(run, "you want the idea changed.", f"You get version {len(fixes) + 2} of the idea. Nothing is built.", [("What you wrote", text)])
    run.to("FRAMING", corrections=[*fixes, text], say=say)
    return say


def unsettled(run: Run) -> tuple:
    """What the owner was asked or told after the plan was shown, like advice(). Then "approve" alone could mean that, or the plan."""
    last = next(("\n".join(e["say"]) for e in reversed(run.log.read()) if e["kind"] == "state" and e["to"] == "WAITING_GATE_1" and e["say"]), SHOWN)
    return () if SHOWN in last.split("\n")[0] else advice(run)


def advice(run: Run) -> tuple:
    """What the newest message recommends, with its heading. The one place to look before anybody tells the owner what to do with a run."""
    if run.state in runs.FINISHED and (run.state != "SHIPPED" or run.s.get("merged")) or run.state not in runs.RESTING:
        return ()
    for e in reversed(run.log.read()):
        if e["kind"] == "state" and (m := re.search(r"^(WHAT I RECOMMEND|WHAT YOU DECIDE)\n(.+?)(?=\n\n[^a-z\n]+\n|\Z)", "\n".join(e["say"]), re.M | re.S)):
            return ("What I recommend" if "RECOMMEND" in m[1] else "What you decide"), m[2]
    return ()


def recommend(run: Run, text: str) -> list:
    """The phone and the session never say different things: a new view goes to the phone first. It approves nothing, so it needs no code."""
    try:
        with file_lock(run.dir / "driver.lock", 10):
            if not advice(run):
                raise Question(f"{run.id} waits for no decision. It {phrase(run)}.")
            try:
                text = plain.refuse("the recommendation", text, 700, council.own_words(run))
            except council.blocks.Malformed as exc:
                raise Question(str(exc)) from None
            at_plan = run.state == "WAITING_GATE_1"
            say = plain.message(run, "I recommend something else now than in my last message.", [
                plain.about(run),
                ("What I recommend", text), ("What happens next", "Nothing until you answer." + ("" if at_plan else " Your answers are the same as before."))],
                older(run) if at_plan else [("See where it stands", f"/ml {run.id}", "")])
            run.to(run.state, run.s["why"], say=say)
    except LanderBusy:
        raise Question(f"{run.id} is working right now ({phrase(run)}).") from None
    from . import outbox
    outbox.kick(run)
    return say


LATER = {"pr", "merge", "deploy", "accept", "retry", "more", "guidance"}
FILLER = {"please", "thanks", "thank", "you", "it", "that", "this", "all", "everything", "the", "plan", "yes", "ok", "okay", "now"}


def not_yet(run: Run, last: str) -> str:
    """The owner said approve, but the newest message was about something else. What it would build, in plain words."""
    s, v = run.s, run.s["version"]
    left_out = s.get("request") if run.saved(f"v{v}/revision-{s.get('revision')}.md") else ""       # the change that led to the question
    return "\n\n".join(x for x in (
        "Nothing is approved, because I am not sure what you mean by it. My last message to you was:", last,
        f"The plan you have is older than that. Approving it would build version {v}, which gives you this:", s.get("about", ""),
        f"What you wrote after it is not in there: \"{left_out[:300]}{'...' if len(left_out) > 300 else ''}\"" if left_out else "") if x)


def gate_1(run: Run, words: str, code: str | None, carrier: str) -> list:
    """approve builds exactly the version that was shown, with a code. Everything else is a change: it builds nothing, so it needs no code."""
    s = run.s
    if m := re.fullmatch(r"(\d{6})\b[\s,.:;-]*(.*)", words, re.S):         # the code came first
        code, words = code or m[1], m[2]
    low, last = " ".join(words.lower().split()), unsettled(run)
    help_ = f"Please answer one of:\n{typed(older(run) if last else replies(run.id, s['decisions']))}"
    if low in LATER:
        raise Question(f"{run.id} waits for your answer to the plan. There is nothing to {low} yet.\n\n{help_}")
    unclear = Question(f"I am not sure what \"{words[:60]}\" means here.\n\n{help_}")
    yes = re.fullmatch(r"(?:approve|defaults)\b\W*(.*?)\W*", low)
    request, picks = words, []
    if not seen(run):
        if yes and (not yes[1] or re.match(r"version|except", yes[1])):
            raise Question(f"You have not seen this version of the plan, because its tests do not work yet. So there is nothing to approve.\n\n{help_}")
        if low in ("repair the plan", "yes", "ok", "okay") and last and REPAIR in last[1]:      # the tests first: maybe he has mended the cause himself
            say = accepted(run, "I try once more.", "I try the tests again and repair the plan if they still do not work. Then you get the plan and decide. Nothing is built yet.")
            run.to("TRYING", repaired=0, say=say)
            return say
    if yes and (not yes[1] or re.fullmatch(r"version \d+|except(?:[\s,]+\d+\s*[a-z]?\b)*", yes[1])):
        named = re.fullmatch(r"version (\d+)", yes[1])
        if named and int(named[1]) != s["version"]:
            raise Question(f"Version {s['version']} of the plan is the one that waits, not version {named[1]}.\n\n{help_}")
        picks = [] if named or not yes[1] else chosen(yes[1], s["decisions"], help_)
        if not picks and last and not named:
            raise Question(f"{not_yet(run, last[1])}\n\n{help_}")
        if not picks:
            return approve_plan(run, code)
        request = "\n".join(["Take these options instead of the defaults, and keep every other default:"] +
                            [f"Decision {d['id']} ({d['title']}): {o}, {d['options'][o]}" for d, o in picks])
    elif not low or yes and set(re.findall(r"\w+", yes[1])) <= FILLER:
        raise unclear
    elif not yes and len(low.split()) < 3 and (low not in ("yes", "ok", "okay", "no") if last and last[0] == "What you decide" else True):
        raise unclear
    if seen(run):
        unchanged(run, f"v{s['version']}")
    say = accepted(run, "you want the plan changed.", f"You get a new version of the plan and decide again. Nothing is built yet." + (
        " I left out the 6 digits: a change needs no code." if code else ""),
        [("What you chose", "\n".join(f"{d['title']}: {d['options'][o]}" for d, o in picks)) if picks else ("What you wrote", request[:1500])])
    if last:                                    # "yes" means nothing without the question, and the question nothing without what led to it
        before = s["request"] + "\n\n" if run.saved(f"v{s['version']}/revision-{s.get('revision')}.md") else ""
        request = f"{before}WHAT THE PERSON WAS ASKED OR TOLD THEN\n{last[1]}\n\nTHE PERSON'S ANSWER\n{request}"
    run.to("REVISING", request=request, cause=s.get("cause") or s["why"], repairing=False, repaired=0, revision=s.get("revision", 0) + 1, yes=0, say=say)
    return say


def approve_plan(run: Run, code: str | None) -> list:
    from . import ship
    s = run.s
    files, drafts = unchanged(run, f"v{s['version']}"), ship.has_remote(run) and not s["plan_only"]
    merges = s.get("merge_shown") == s["version"] and ship.may_merge(run)      # only if the plan he saw said so
    use_code(code)
    contract = json.loads((run.version / "contract.json").read_text(encoding="utf-8"))
    say = accepted(run, "you said yes to the plan." if s["version"] == 1 else f"you said yes to version {s['version']} of the plan.",
                   "I test whether the plan holds up. Then this ends, because you asked for a plan only." if s["plan_only"] else
                   ("I build it step by step on a separate copy and have every step checked. " if goal.is_goal(run) else "I build it on a separate copy and have it checked. ") + (
                       "If nothing is wrong, I put the result into the project without asking you again. Otherwise I ask first." if merges else
                       "If nothing is wrong, I put the result on GitHub as a draft without asking you again. Otherwise I ask first." if drafts else
                       "Nothing is published before you answer again."), [], [
                       f"Version {s['version']}, exactly as shown. {len(contract['tasks'])} tasks on the new branch meta/{run.id}. Checks run once on the untouched code first.",
                       *([MERGE_RULE if merges else DRAFT_RULE] if drafts else []), "Approved files (SHA-256):", *(f"{sha_[:16]} {name}" for name, sha_ in files.items())])
    record(run, f"v{s['version']}/gate1.json", {"gate": 1, "version": s["version"], "answer": "defaults", "files": files, "draft_pull_request": drafts, "merge": merges})
    run.to("COMPILING", say=say, auto_pr=drafts, auto_merge=merges, yes=s["version"], began_alone=False, **(goal.begin(run) if goal.is_goal(run) else {}))
    return say


def chosen(rest: str, decisions: list, help_: str) -> list:
    """[(decision, option)] that differ from what was recommended, from "except 1 B, 2 A"."""
    m = re.fullmatch(r"except\s+(\d+\s*[a-z]\b(?:\s*,\s*\d+\s*[a-z]\b)*)", rest)
    if not m:
        raise Question(f"I cannot read that answer.\n\n{help_}")
    known, picks = {d["id"]: d for d in decisions}, {}
    for number, letter in re.findall(r"(\d+)\s*([a-z])\b", m[1]):
        d = known.get(int(number))
        option = next((o for o in d["options"] if o.lower() == letter), None) if d else None
        if option is None or int(number) in picks:
            raise Question(f"There is no option {letter.upper()} in decision {number}, or it is named twice.\n\n{help_}")
        picks[int(number)] = (d, option)
    return [(d, o) for d, o in picks.values() if o != d["default"]]


def record(run: Run, name: str, data: dict) -> None:
    atomic_write(run.dir / name, json.dumps({**data, "at": run.log.clock()}, indent=1) + "\n")


def escalated(run: Run, words: str, code: str | None, carrier: str) -> list:
    from . import ship
    s, first = run.s, (words.lower().split() or [""])[0]
    q, rest = s.get("question") or {}, words[len(first):].strip()
    kind, name = q.get("kind"), f"{s['project']}.{run.id}.{goal.unit(run)}"
    guided = kind == "harness" or (kind == "review" and q["repairable"])
    unclear = Question(f"Please answer one of:\n{typed(ways_out(run, kind, guided, q=q))}")
    put: dict = {}
    if s["back"] == "SHIPPING" and s["ship"] != "pr" and not may_ship(carrier, s["ship"]):
        raise never(run, s["ship"], carrier, "resume", "--retry")        # a retry of a merge is a merge
    if first in ("guidance", "accept") and (not rest or len(rest) > 2000):
        raise Question(f"{first} needs a text of at most 2,000 characters: /ml {run.id} {first}, then the text, then {CODE}")
    if kind == "review":
        put["heard"] = sorted({*(s.get("heard") or []), *q.get("doubt", [])})
    if first == "keep" and q.get("doubt"):
        unchanged(run, "")
        use_code(code)
        put.update(guidance={"text": f"I was asked about decision {', '.join(map(str, q['doubt']))}. It stays as it is, I keep it.", "commit": s["audited"], "doubt": q["doubt"], "word": "keep"}, freed=s.get("repairs") or 0)
        say = accepted(run, "your hint stays.", f"What the check had against it is noted for later. If something is left to repair, I repair it, and everything is tested and checked again. {ON_MY_OWN}")
    elif first == "accept" and kind == "review":
        unchanged(run, "")
        use_code(code)
        put["accepted"] = {"reason": rest, "commit": s["audited"]}
        say = accepted(run, "you accept the problems that the reviewer found.", "The problems are noted for later with your reason, and I go on to the end. I do not ask you about them again.", [("Your reason", rest)])
    elif first == "guidance" and kind == "review" and guided:
        unchanged(run, "")
        use_code(code)
        put.update(guidance={"text": rest, "commit": s["audited"], **({"doubt": q["doubt"], "word": council.about_hint(rest)} if q.get("doubt") else {})}, freed=s.get("repairs") or 0,
                   dropped=sorted({*(s.get("dropped") or []), *(q.get("doubt") or [] if council.about_hint(rest) == "back" else [])}))
        say = accepted(run, "I try one more repair.", f"The AI that builds this reads the problems and your hint. Then everything is tested and checked again. {ON_MY_OWN}", [("Your hint", rest)])
    elif first == "guidance" and guided:
        use_code(code)
        guide(name, q["task"], rest)
        put["hint"] = rest
        say = accepted(run, "I go on with your hint.", "The next AI that builds this reads your hint word for word.", [("Your hint", rest)], [f"Task: {q['task']}"])
    elif rest or first not in ("retry", "more") or (first == "more" and kind != "harness") or kind == "review":
        raise unclear
    elif kind == "harness":
        use_code(code, lambda c: answer_question(name, q["id"], {"retry": "A", "more": "B"}[first], c))
        say = accepted(run, "I try again." if first == "retry" else "I try again and may use a quarter more for this part.", "The building goes on where it stopped.", [], [f"Task: {q['task']}"])
    else:
        use_code(code)
        put["more"] = s.get("more", 0) + (kind == "usage")
        on = s["back"] == "SHIPPING" and s["ship"] == "merge" and s.get("pr")
        if on:                                  # his yes to the merge counts for a repaired version too, where a merge does not go live by itself
            put.update(mended=0, merge_yes=ship.may_merge(run))
        say = accepted(run, "I go on.", (MENDS_IT if put["merge_yes"] else "I try to put it into the project. If a test on GitHub fails, I repair it, and then I ask you again.") if on else "I go on where I stopped." + (" It may take a quarter more of your AI subscriptions than planned." if kind == "usage" else ""), [], [f"Step: {s['back']}"])
    run.to(s["back"], say=say, question=None, **put)
    return say


MENDS_IT = ("I put it into the project as soon as every test passes. If a test on GitHub fails, I repair it, have everything checked again and put in the repaired version, without asking you again. "
            "You hear from me if that does not work after four repairs.")
ON_MY_OWN = "If the check finds something new, I repair that too, up to five times without asking you."


def ways_out(run: Run, kind: str | None, guided: bool, more: str = "Try again, with a quarter more", q: dict = {}) -> list:
    """The answers when a run is stuck, the recommended one first. q: for a review, what is recommended."""
    hint = [("Try again with a hint from you", f"/ml {run.id} guidance", f"your hint, then {CODE}")] if guided else []
    accept = [("Take it as it is", f"/ml {run.id} accept nobody would notice it", CODE) if q.get("take") else ("Take it as it is", f"/ml {run.id} accept", f"your reason, then {CODE}")] if kind == "review" else []
    stop = ("Stop it", f"/ml {run.id} abort", "")
    if q.get("doubt"):
        keep, other = [("Yes, keep my hint", f"/ml {run.id} keep my hint", CODE)], [("No, go by the check", f"/ml {run.id} guidance go by the check, not by my hint", CODE)] if guided else []
        return [*(keep + other if q["keep"] else other + keep), *([("Say it in your own words", *hint[0][1:])] if guided else []), *accept, stop]
    return [*([("Try again", f"/ml {run.id} retry", CODE)] if kind != "review" else []), *([(more, f"/ml {run.id} more", CODE)] if kind == "harness" else []),
            *(accept + hint if q.get("take") else hint + accept), stop]


def may_ship(carrier: str, word: str) -> bool:
    """merge and deploy never pass through a model. merge may come from Telegram if the owner has switched that on, deploy never."""
    return carrier in ("keyboard", "direct") or (carrier == "telegram" and word == "merge" and merge_by_phone())


def merge_by_phone() -> bool:
    return (runs.config("projects.yaml").get("telegram") or {}).get("merge") is True


def never(run: Run, word: str, carrier: str, *command) -> Question:
    why = f"For your safety, {word} works only in the Terminal of your Mac." if carrier == "telegram" else f"For your safety, {word} never passes through a model. Type it yourself, in the Terminal of your Mac."
    return Question(f"{why} Paste this and put {CODE} at the end:\n`{terminal(run, *command)}`")


def gate_2(run: Run, words: str, code: str | None, carrier: str) -> list:
    """After the review, and again after a pull request or a merge. The approval names one commit."""
    from . import ship
    s, low = run.s, " ".join(words.lower().split())
    word = {"deploy again": "deploy", "draft": "pr"}.get(low, low)
    base, commit, pr, merged, remote = s["base"], s["commit"], s.get("pr"), s.get("merged"), ship.has_remote(run)
    if word not in ("pr", "merge", "deploy"):
        raise Question("Please answer one of:\n" + typed([
            *([("Put it on GitHub as a draft", f"/ml {run.id} draft", CODE)] if remote and not pr and not one_yes(run) else []), *([] if merged else [last_yes(run)]),
            *([("Stop it", f"/ml {run.id} abort", "")] if s["state"] == "WAITING_GATE_2" else [])]))
    if word != "pr" and not may_ship(carrier, word):
        raise never(run, word, carrier, word)
    if word == "deploy":
        return approve_deploy(run, code, low == "deploy again")
    if merged:
        raise Question(f"{run.id} is already part of the project ({base}).")
    if word == "pr" and pr and s["state"] == "SHIPPED":
        raise Question(f"The draft is already on GitHub: {pr['url']}")
    if word == "pr" and not remote:
        raise Question(f"This project is not on GitHub, so there is no draft. Your last yes puts it into the project. In the Terminal of your Mac, with {CODE} at the end:\n{terminal(run, 'merge')}")
    one = word == "merge" and remote and not pr and one_yes(run)
    if word == "merge" and remote and not pr and not one:
        raise Question(f"This project is on GitHub, so the draft comes first: /ml {run.id} draft and {CODE}")
    files = unchanged(run, "")
    if ship.tip(run, f"refs/heads/meta/{run.id}") != commit:
        use_code(code)
        say = plain.message(run, "nothing was published, because the work has moved since I showed it to you.",
                            [("What happens next", "Everything is tested and checked again. Then I ask you again.")], [], [f"The branch meta/{run.id} is no longer at {commit}."])
        run.to("EXECUTING", "the branch moved after the delivery message", say=say)
        return say
    use_code(code)
    if word == "pr":
        return ship_it(run, word, "I put it on GitHub as a draft.", "The tests on GitHub run. You hear from me when they are done.",
                       "Nothing goes live. What was uploaded cannot be taken back completely.", [f"Pushes commit {commit[:12]} to origin as meta/{run.id} and opens a draft pull request into {base}. Nothing is merged."], files)
    if one:                                     # he was not there at the start, so this is his only yes, and it covers the way over GitHub too
        return ship_it(run, "pr", "this goes into the project.", MENDS_IT, f"Nothing goes live by this. What was uploaded cannot be taken back completely. {TAKE_BACK}", [
            f"Pushes commit {commit[:12]} to origin as meta/{run.id}, opens a draft pull request into {base}, waits for the checks on GitHub and merges exactly that commit."], files, unasked=True, mended=0, merge_yes=True, auto_pr=True, began_alone=False)
    live, yes = ship.goes_live(run), bool(pr) and ship.may_merge(run)
    return ship_it(run, word, "this goes into the project.", MENDS_IT if yes else "I wait for the tests on GitHub, at most an hour, and only then put it in. If one fails, I repair it, and then I ask you again." if pr else
                   "I test it once more together with the newest version of the project and then put it in. Then you hear from me.",
                   " ".join([live or "Nothing goes live by this.", TAKE_BACK]),
                   [f"Merges exactly commit {commit[:12]} into {base} on GitHub: {pr['url']}", f"It waits for the checks on GitHub first. If something watches {base} and deploys from it, that starts by itself."] if pr else
                   [f"Tests commit {commit[:12]} together with the newest {base}, then moves {base} forward to the tested result."], files, mended=0, merge_yes=yes)


def one_yes(run: Run) -> bool:
    """The work began without his answer. Then one yes at the end is enough, where his yes to a plan covers the merge as well."""
    from . import ship
    return bool(run.s.get("began_alone")) and ship.may_merge(run)


AGAIN = ("--approve", '"deploy again"')
TAKE_BACK = "Taking it back later needs a new change."


def last_yes(run: Run) -> tuple:
    return ("Yes, put it into the project", f"/ml {run.id} merge", CODE) if merge_by_phone() else ("Put it into the project, in the Terminal of your Mac", terminal(run, "merge"), CODE)


def next_word(run: Run) -> str:
    """The one command that goes on from here, for a short status."""
    from . import ship
    s = run.s
    if s["state"] == "WAITING_GATE_2" and ship.has_remote(run) and not s.get("pr") and not one_yes(run):
        return f"/ml {run.id} draft"
    return last_yes(run)[1]


def approve_deploy(run: Run, code: str | None, again: bool) -> list:
    from . import ship
    s = run.s
    command, where = runs.settings(run).get("deploy"), s["repo"]
    if not s.get("merged"):
        raise Question(f"{run.id} has not been merged into the project yet, so there is nothing to deploy.")
    if not runs.in_own_folder(run):
        raise Question(f"{run.id} worked in {where}. That is not the folder of {s['project']}, so nothing of {s['project']} is deployed from here.")
    if not command:
        raise Question(f"{s['project']} has no deploy command. You can set one in the project file: deploy: [program, argument]")
    if s.get("deployed") and not again:
        raise Question(f"This was already deployed once, with the result: {s['deployed']}. To run it once more, with {CODE} at the end:\n{terminal(run, 'resume', *AGAIN)}")
    if command != s.get("deploy_shown"):
        run.to(s["state"], s["why"], deploy_shown=command)
        raise Question(f"You have not seen this deploy command yet:\n{shown(command)}\n\nIf it is right, answer again with {CODE}:\n{terminal(run, 'deploy')}")
    if not ship.contains(run, "HEAD", s["merged"]):
        raise Question(f"{where} does not contain the merged commit {s['merged'][:12]} yet. Update it first, then answer again.")
    use_code(code)
    return ship_it(run, "deploy", "this goes live now.", "It starts once. Then you hear from me.", "It goes live at once, and I cannot undo it.", [f"Runs once, in {where}:", shown(command)], {}, deploys=s.get("deploys", 0) + 1)


def ship_it(run: Run, word: str, what: str, will: str, warn: str, details: list, files: dict, **put) -> list:
    commit, say = run.s["commit"], accepted(run, what, will, [("Live, cost, undo", warn)], details)
    record(run, "gate2.json", {"gate": 2, "answer": word, "commit": commit, "files": files})
    run.to("SHIPPING", say=say, ship=word, **put)
    return say


REPLIES = {"WAITING_KIND": lambda *a: ideas.which_kind(*a), "ADVISED": lambda *a: ideas.chosen(*a), "WAITING_IDEA": confirm_idea, "WAITING_GATE_1": gate_1, "ESCALATED": escalated, "WAITING_GATE_2": gate_2, "SHIPPED": gate_2}
