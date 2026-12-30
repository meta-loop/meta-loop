"""Every model call: chair, council, debate, review. All of them go through the governor,
run in a read-only clone, and are paid for once: a call is finished when its file is saved."""
import contextlib
import difflib
import json
import math
import os
import random
import re
import shutil
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import blocks, compiler, gates, goal, ideas, plain, trial
from .bridge import HarnessError, atomic_write, classify_failure, failure_rules, git, git_text, open_governor, read_result, redact, resource, run_cli, usage
from .run import Aborted, Run, Stop, config, pause, settings, sha, step

COUNTING = threading.Lock()


class Lost(Exception):
    """This member gives no usable answer now. Nobody answers in its place."""


def soon(lost) -> int:
    """Seconds until it makes sense to ask the same AIs once more. A quota needs an hour, a hiccup five minutes, a missing sign-in needs the owner."""
    return 0 if any(w.endswith(": auth") for w in lost) else 3600 if any(w.endswith(": rate_limit") for w in lost) else 300


# ---------------------------------------------------------------- usage

def taken(run: Run) -> dict:
    """What this run used, per provider: thinking from our log, building from the harness's."""
    out: dict = {}

    def add(provider, requests, tokens):
        u = out.setdefault(provider, {"requests": 0, "tokens": 0})
        u["requests"] += requests
        u["tokens"] += tokens
    for e in run.log.read():
        if e["kind"] == "asked":
            add(e["member"], 1, 0)
        elif e["kind"] == "answered":
            add(e["member"], 0, e["tokens"])
    for e in sessions(run):
        add(e["provider"], 1, usage({"usage": e["usage"]})[1])
    return out


def sessions(run: Run, part: str = "*") -> list:
    """Every building session of this run, over all versions of the contract, or those of one part."""
    out = []
    for log in sorted((run.dir / "harness").glob(f"{part}/events.jsonl")):
        out += [e for e in map(json.loads, log.read_text(encoding="utf-8").splitlines()) if e["kind"] == "session"]
    return out


OWN = 0.25          # so much more thinking than planned needs no question. The owner hears of it afterwards. Building always asks.


def allowance(run: Run, own: float = 0) -> dict:
    """What this run may take. Each yes from the owner after it ran out adds a quarter."""
    mine, more = goal.going(run.s), 1 + 0.25 * run.s.get("more", 0)
    p = goal.terms(run)["limits"] if mine else run.profile              # his code fixed them for a goal
    return {"requests": math.ceil(p["max_requests"] * (more + own)), "calls": math.ceil(p["thinking"]["max_calls"] * (more + own)),
            "thinking": math.ceil(p["thinking"]["max_tokens"] * (more + own)), "building": math.ceil(p["budget"]["max_tokens"] * more), **(goal.ceilings(run, more) if mine else {})}


def thought(run: Run) -> dict:
    """Calls and tokens for the leader, the council and the review."""
    events = run.log.read()
    return {"calls": sum(e["kind"] == "asked" for e in events), "thinking": sum(e["tokens"] for e in events if e["kind"] == "answered")}


def check_limits(run: Run, building: bool) -> None:
    """Before every session. One session can go over a limit; the next one of its kind does not start.
    A build that went over must not stop its own review, so each kind has its own limits."""
    may, used = allowance(run, 0 if building else OWN), thought(run)
    built = sum(usage({"usage": e["usage"]})[1] for e in sessions(run))
    requests = sum(u["requests"] for u in taken(run).values())
    kind = [(built, may["building"], "tokens for building")] if building else [
        (used["calls"], may["calls"], "calls for leader, council and review"), (used["thinking"], may["thinking"], "tokens for thinking")]
    if building and "hours" in may:
        kind.append((goal.hours(run.log.read(), run.log.clock()), float(may["hours"]), "hours of work"))
    for taken_, limit, what in [(requests, may["requests"], "requests"), *kind]:
        if taken_ >= limit:
            raise Stop(f"This run has taken {human(taken_)} {what}, and {human(limit)} is its limit. retry allows a quarter more.",
                       "This has used up what I planned for it." if building else "This has used up what I planned for it, and the quarter more that I may add by myself.", "let me go on if you still want the result. Most of the work is usually done at this point", question={"kind": "usage"})


def human(n: float) -> str:
    return f"{n:.3g}" if isinstance(n, float) else f"{n / 1e6:.3g}M" if n >= 1e6 else f"{n / 1e3:.3g}k" if n >= 1e4 or (n >= 1000 and n % 1000) else str(n)


def windows(run: Run) -> list:
    """(provider, what this run took, share of its window that all projects have used, blocked, hours of the window), as counted here."""
    gov = open_governor()
    try:
        seen, limits = gov.report()["providers"], gov.cfg["providers"]
    finally:
        gov.close()
    mine, out = taken(run), []
    for p in config("council.yaml")["members"]:
        w, q = seen[p], limits[p]
        out.append((p, mine.get(p, {"requests": 0, "tokens": 0}), max(w["requests"] / q["max_requests"], w["tokens"] / q["max_tokens"]),
                    bool(w["auth"] or w["why"]), q["window_minutes"] / 60))
    return out


def usage_lines(run: Run) -> list:
    return [f"{p}: {u['requests']} request{'s' * (u['requests'] != 1)}, {human(u['tokens'])} tokens; {share:.0%} of its {hours:g} h window used" + (" (blocked)" if blocked else "")
            for p, u, share, blocked, hours in windows(run)]


NAMES = {"claude": "Claude", "codex": "Codex", "grok": "Grok", "antigravity": "Gemini"}


def quota(run: Run) -> str:
    """What this costs, in everyday words. Said by code, so that nothing unusual is ever left out."""
    seen = windows(run)
    out = ["It may use more than twice as much of your AI subscriptions as usual."] if run.s["profile"] in ("deep", "goal") else []
    used, may = thought(run), allowance(run)
    if any(used[k] > may[k] for k in used):
        out.append("Thinking about it took more than planned, up to a quarter. I went on by myself, as you want it.")
    elif run.s.get("more"):
        out.append("It already takes more than planned, as you allowed.")
    if low := [NAMES.get(p, p) for p, _, share, blocked, _ in seen if share >= 0.8 and not blocked]:
        out.append(f"For now {' and '.join(low)} {'is' if len(low) == 1 else 'are'} almost used up, for everything you do with it.")
    if gone := [NAMES.get(p, p) for p, _, _, blocked, _ in seen if blocked]:
        out.append(f"{' and '.join(gone)} {'is' if len(gone) == 1 else 'are'} not available right now, so the other AIs do that part.")
    return " ".join(out) or "It uses a normal amount of your AI subscriptions."


# ---------------------------------------------------------------- one call

@contextlib.contextmanager
def clone(run: Run, commit: str, name: str, history: bool = True, empty: bool = False):
    """A disposable copy of the repository at one commit, without a remote. It is in a private temp folder, outside
    the home folder, so that a member can be refused everything in the home folder, the run folder included.
    empty: nothing in it, for an AI that may use the internet."""
    # ponytail: a killed driver leaves its copy behind; macOS empties its temp folder by itself
    with tempfile.TemporaryDirectory(prefix="meta-loop-", ignore_cleanup_errors=True) as private:
        tree = Path(private).resolve() / name
        if empty:
            tree.mkdir()
            yield tree
            return
        git(run.dir, "clone", "-q", "--shared", "--no-checkout", str(run.repo), str(tree))
        git(tree, "remote", "remove", "origin")
        git(tree, "checkout", "-q", "--detach", commit)
        if not history:
            shutil.rmtree(tree / ".git")
        yield tree


def ask(run: Run, file: str, member: str, prompt: str, check, commit: str | None = None, model: dict | None = None, web: bool = False) -> str:
    """One usable answer, saved as file. Whatever goes wrong, the same AI gets exactly one more try. An answer that cannot
    be used goes back with the exact error and its own text, so that nothing is studied twice."""
    if (done := run.saved(file)) is not None:
        return done
    again, trouble, commit = "", [], commit or run.s["base_commit"]
    for last in (False, True):
        try:
            text = call(run, file, member, prompt + again, commit, model, web)
            check(text)
        except Lost as exc:
            trouble.append(str(exc))
            if not last:
                pause(60)                       # after a first limit the harness blocks an AI for that long
        except (blocks.Malformed, compiler.Refused) as exc:
            trouble.append(f"{member} gave an unusable answer: {str(exc)[:3000]}")
            again = f"\n\nYOUR PREVIOUS ANSWER\n{text}\n\nYour previous answer could not be used:\n{str(exc)[:3000]}\n\nCorrect that and keep the rest. You need not read the files again. Answer complete, in exactly the format above.\n"
        else:
            run.log.append("by", file=file, member=member, model=(model or {}).get("name", ""))
            return run.save(file, text)
    raise Lost("\nSecond try: ".join(trouble))


def author(run: Run, file: str) -> str:
    return next(e["member"] for e in reversed(run.log.read()) if e["kind"] == "by" and e["file"] == file)


def call(run: Run, what: str, member: str, prompt: str, commit: str, model: dict | None, web: bool = False) -> str:
    """web: the member's command with the internet. It starts in an empty folder and must have no way to read a file."""
    m, project = config("council.yaml")["members"][member], run.s["project"]
    gov = open_governor()
    grant, tokens = None, None
    try:
        while grant is None:
            run.check_abort()
            slot = gov.admit(project, "reader", member, m["expect_tokens"], os.getpid())
            if slot["admitted"]:
                grant = slot["grant"]
            elif not gov.available(member):     # said here, because the harness names a busy Mac before a blocked AI
                known = gov.report()["providers"][member]
                raise Lost(f"{member}: {'auth' if known['auth'] else known['why']}")
            elif "quota" in slot["why"]:
                raise Lost(slot["why"])
            else:
                pause(slot["retry_after"])      # a slot, memory: it comes back by itself
        with COUNTING:
            check_limits(run, building=False)
            n = run.log.append("asked", member=member, what=what, model=(model or {}).get("name", ""))
        folder = run.dir / "calls"
        prompt_file, out = folder / f"{n:04d}-{member}.prompt.txt", folder / f"{n:04d}-{member}.out.txt"
        atomic_write(prompt_file, prompt)
        argv = [b.replace("{out}", str(out)) for a in m["web" if web else "run"] for b in ((model or m).get("args", []) if a == "{model}" else [a])]

        def beat():
            with contextlib.suppress(Aborted):
                return run.check_abort()
            return False
        with clone(run, commit, member, history=not what.startswith("review-"), empty=web) as tree:     # the log names the builders
            readable = tree.parent / "prompt.txt"
            atomic_write(readable, prompt)
            r = run_cli({**m, "run": argv}, tree, {**m.get("set", {}), "HARNESS_PROMPT": str(readable)}, beat, min(5, float(os.environ.get("META_LOOP_MAX_WAIT", 5))))
        result = read_result(r["stdout"])
        atomic_write(folder / f"{n:04d}-{member}.raw.txt", redact(r["stdout"]) + "\n--- stderr ---\n" + redact(r["stderr"]))
        tokens = usage(result)[1] or (m["expect_tokens"] if r["code"] == 0 else 0)     # a CLI that reports nothing counts as estimated
        kind = classify_failure(r["code"], r["stderr"], result, failure_rules())
        run.log.append("answered", member=member, what=what, tokens=tokens, outcome=kind)
        if r["lost"]:
            raise Aborted
        if kind in ("rate_limit", "auth", "outage"):
            gov.provider_failed(member, kind)
            raise Lost(f"{member}: {kind}")
        if kind != "ok":
            raise Lost(f"{member} stopped with code {r['code']}: {redact(r['stderr'].strip()[-300:]) or 'no reason given'}")
        gov.provider_ok(member)
        text = out.read_text(encoding="utf-8") if m["answer"] == "file" and out.exists() else pick(result, m["answer"])
        if not text.strip():
            raise Lost(f"{member} answered nothing")
        return text
    finally:
        if grant:
            gov.release(grant, tokens)
        gov.close()


def pick(result: dict, path: str) -> str:
    for key in path.split("."):
        result = result.get(key) if isinstance(result, dict) else None
    return result if isinstance(result, str) else ""


def chair(run: Run, file: str, who: list, prompt: str, check, web: bool = False, commit: str | None = None) -> tuple:
    """(text, member, {who failed before it: why}): the first leader that works."""
    lost = {}
    for member in who:
        try:
            return ask(run, file, member, prompt, check, commit, web=web), author(run, file), lost
        except Lost as exc:
            lost[member] = str(exc)
    raise Stop("No chair could do this step.\n" + "\n".join(lost.values()), "None of the AIs that can lead this step gave a usable answer.",
               "wait an hour, because their quota often comes back by itself, then let me try again", again=soon(lost.values()))


# ---------------------------------------------------------------- the steps before Gate 1

UNSOURCED = "[NO SUCH SOURCE: check this before you use it]"


def sourced(run: Run, sheet: str) -> str:
    """The fact sheet with every source looked up. A fact without a real one is marked before anybody builds on it."""
    if len(sheet) > 12_000:
        raise blocks.Malformed(f"FACTS has {len(sheet)} characters, at most 9,000 are wanted")
    size: dict = {}

    def exists(path, first, last):
        if path not in size:
            size[path] = len(git_text(run.repo, "show", f"{run.s['base_commit']}:{path}").splitlines())
        return 1 <= int(first) <= int(last or first) <= size[path]
    out, good = [], 0
    for line in sheet.splitlines():
        if line.startswith("- "):
            places, looked = re.findall(r"`([^`]+?):(\d+)(?:-(\d+))?`", line), re.search(r"`searched: [^`]+`", line)
            true = all(exists(*p) for p in places) and bool(places or looked)
            good += bool(places) and true
            line += "" if true else f" {UNSOURCED}"
        out.append(line)
    if not good:
        raise blocks.Malformed("FACTS needs one fact per line, each beginning with \"- \" and ending with its source as `path:line` or `searched: words`. No fact names a file and a line that exist.")
    return "\n".join(out)


def facts(run: Run) -> str:
    """What the leader found out about the project, for everybody else, and what was looked up. `quick` has no sheet, and older runs have none."""
    text = run.saved(run.s.get("framed", "01_prompt.md")) or ""
    return (sourced(run, blocks.parse(text, "FACTS")["FACTS"]) if "<<<FACTS>>>" in text else "(none)") + ideas.sheet(run)


@step("FRAMING")
def framing(run: Run) -> None:
    """One study of the project gives the polished idea for the owner, the fact sheet and the question for the council, so an ok costs nothing."""
    s, fixes, first, question = run.s, run.s.get("corrections", []), config("council.yaml")["chair"], ideas.is_question(run)
    sure = s.get("sure")                        # The owner has said that it is something to build
    file = f"01_{'question' if question else 'build' if s.get('sure') else 'prompt'}{f'-{len(fixes) + 1}' if fixes else ''}.md"
    other_kind = lambda text: not question and not sure and "<<<NOT_A_BUILD>>>" in text

    def check(text):
        if other_kind(text):
            return ideas.wants(run, text)
        found = blocks.parse(text, "POLISHED_IDEA", "FACTS", "COUNCIL_PROMPT")
        sourced(run, found["FACTS"])
        ideas.look_up(run, text)
        return plain.check("POLISHED_IDEA", found["POLISHED_IDEA"], ideas.QUESTION if question else plain.IDEA, 1300 if question else 1500, own_words(run))
    text, member, lost = chair(run, file, sorted(first, key=lambda m: m != s.get("chair")), blocks.fill(
        "chair_question" if question else "chair_frame", brief=run.saved("00_brief.md"), last_idea=framed(run, "POLISHED_IDEA") if fixes else "", last_facts=facts(run) if fixes else "",
        corrections=numbered(fixes), repo_context=run.saved("00_repo_context.md"), plain_rules=plain.rules(), **({} if question else {"kind": ideas.SURE if sure else ideas.KIND})), check)
    if other_kind(text):
        return ideas.ask_kind(run, text)
    old = plain.sections(framed(run, "POLISHED_IDEA")) if fixes and s.get("framed") else {}
    put = {"chair": member, "framed": file, "lost": lost, "shown": {file: sha(text)}}
    if s.get("chosen"):                         # The owner has just chosen this action from a recommendation
        return run.to("COUNCIL_R1", **put)
    run.to("WAITING_IDEA", **put, say=ideas.question_message(run, check(text), text, len(fixes) + 1, member, lost, old) if question else
           gates.idea_message(run, check(text), text, len(fixes) + 1, member, lost, old))


def framed(run: Run, block: str) -> str:
    return blocks.parse(run.saved(run.s.get("framed", "01_prompt.md")), block)[block]


def numbered(fixes: list) -> str:
    return "\n".join(f"{n}. {text}" for n, text in enumerate(fixes, 1))


def own_words(run: Run) -> str:
    """What the owner wrote in this run. Words he used are plain enough for him. The brief of a chosen action is from a model, so there his question counts."""
    s = run.s
    return "\n".join([s.get("own") or run.saved("00_brief.md"), s["project"], *s.get("corrections", []), s.get("request", ""), *words_said(run)])


def wish(run: Run) -> str:
    """The owner's own words, and what he confirmed. Both, so that a mistake in the polishing can be noticed."""
    s, words = run.s, run.saved("00_brief.md")
    if not s.get("framed"):                     # quick: nothing was polished
        return words
    fixes = f"\n\nTHE PERSON'S CORRECTIONS\n{numbered(s['corrections'])}" if s.get("corrections") else ""
    return f"THE POLISHED IDEA, CONFIRMED BY THE PERSON\n{framed(run, 'POLISHED_IDEA')}\n\nTHE PERSON'S BRIEF\n{words}{fixes}"


def decisions(run: Run) -> list:
    """What he decided after his yes to the plan, in his own words, oldest first: hints, and answers about steps of a goal.
    From the log, so nothing is forgotten, and a number always means the same decision."""
    out, inside = [], run.s.get("folded", 0)     # the first ones are in the plan already
    for e in run.log.read():
        if e["kind"] == "word":
            inside -= 1
            out += [e["text"]] if inside < 0 else []
        elif e["kind"] == "state" and (hint := (e["put"].get("guidance") or {}).get("text") or e["put"].get("hint")):
            out.append(hint)
        elif e["kind"] == "reply" and e["version"] == run.s["version"] and not e.get("alone"):
            q = goal.question(run, e["question"])
            out.append(f"{e['text'] if e['choice'] == 'words' else goal.in_words(q, e)} (My answer to this question about the step {q['step']}: {q['question'][:300]})")
    return out


def words_said(run: Run) -> list:
    """What he wrote while the run was working, oldest first."""
    return [e["text"] for e in run.log.read() if e["kind"] == "word"]


def council_prompt(run: Run) -> str:
    return framed(run, "COUNCIL_PROMPT")


def poll(run: Run, folder: str, members: list, prompt: str, check) -> tuple:
    """Everybody at once, each in a clone of their own. ({member: text}, {member: why not})"""
    def one(member):
        try:
            return member, ask(run, f"02_council/{folder}/{member}.md", member, prompt, check), ""
        except Lost as exc:
            return member, None, str(exc)
    with ThreadPoolExecutor(len(members)) as pool:
        got = list(pool.map(one, members))
    return {m: t for m, t, _ in got if t is not None}, {m: why for m, t, why in got if t is None}


@step("COUNCIL_R1")
def council_1(run: Run) -> None:
    cfg, lead = config("council.yaml"), run.s["chair"]
    answers, lost = poll(run, "round1", [m for m in cfg["council"] if m != lead],
                         blocks.fill("council_member", council_prompt=council_prompt(run), wish=wish(run), facts=facts(run)), lambda t: None)
    families = {cfg["members"][m]["family"] for m in (lead, *answers)}
    if len(families) < cfg["quorum"]:
        raise Stop(f"It takes {cfg['quorum']} different companies, the leader included, and {len(families)} answered.\n" + "\n".join(lost.values()),
                   "Too few AIs answered to compare their opinions.",
                   "wait an hour, because their quota often comes back by itself, then let me try again" if any(": rate_limit" in w for w in lost.values()) else
                   "let me try again once. It was not their quota, so if it happens again, stop this and have the reason below looked at", again=soon(lost.values()))
    run.to("SYNTHESIZING", answers=sorted(answers), lost=lost)


def labelled(run: Run) -> str:
    """Round 1 under random letters. The map is made once and kept."""
    def shuffle():
        members = list(run.s["answers"])
        random.SystemRandom().shuffle(members)
        return json.dumps(dict(zip("ABCDEFGH", members)))
    letters = json.loads(run.once("02_council/anonymization_map.json", shuffle))
    return "\n\n".join(f"ANSWER {k}\n{run.saved(f'02_council/round1/{m}.md')}" for k, m in letters.items())


@step("COUNCIL_R2")
def council_2(run: Run) -> None:
    prompt = blocks.fill("council_debate", council_prompt=council_prompt(run), conflict_summary=run.s["conflict"], round1_responses=labelled(run))
    answers, lost = poll(run, "round2", run.s["answers"], prompt, lambda t: blocks.parse(t, "CRITIQUE"))
    run.to("SYNTHESIZING", round=2, critiques=sorted(answers), lost={**run.s["lost"], **lost})


def critiques(run: Run) -> str:
    found = [blocks.parse(run.saved(f"02_council/round2/{m}.md"), "CRITIQUE")["CRITIQUE"] for m in run.s.get("critiques", [])]
    random.SystemRandom().shuffle(found)
    return "\n\n".join(f"CRITIQUE {n}\n{c}" for n, c in enumerate(found, 1)) or "(none)"


@step("SYNTHESIZING")
def synthesizing(run: Run) -> None:
    if ideas.is_question(run):
        return ideas.advise(run)
    s, cfg, quick = run.s, config("council.yaml"), not run.profile["council"]
    last = quick or s["round"] >= run.profile["rounds"] or len(s["answers"]) < 2         # one answer has nobody to debate with
    prompt = blocks.fill(
        "chair_synthesize", brief=wish(run), facts=facts(run), round_number=str(s["round"]), max_rounds=str(s["round"] if last else run.profile["rounds"]),
        council_prompt=f"(No council in this profile. Judge the brief yourself.)\n\nREPOSITORY CONTEXT\n{run.saved('00_repo_context.md')}" if quick else council_prompt(run),
        round1_responses="(none)" if quick else labelled(run), allowed_programs=", ".join(cfg["allowed_programs"]), packages=packages(run), plain_rules=plain.rules(),
        round2_responses=critiques(run), goal_rules=goal.rules(run))

    def check(text):
        found, meta = read_synthesis(text)
        if last or not meta["conflict_detected"]:
            read_plan(run, found, meta)
    who = cfg["chair"] if quick else [s["chair"]] + [m for m in cfg["chair"] if m != s["chair"] and m not in s["answers"]]
    text, member, lost = chair(run, f"02_council/synthesis{s['round']}.md", who, prompt, check)
    found, meta = read_synthesis(text)
    lost = {**s.get("lost", {}), **lost}
    if meta["conflict_detected"] and not last:
        run.to("COUNCIL_R2", chair=member, lost=lost, conflict=meta["conflict_summary"] or "see the answers")
    else:
        propose(run, 1, found, meta, chair=member, lost=lost)


def read_synthesis(text: str) -> tuple:
    found = blocks.parse(text, "META_JSON", *PLAN)
    meta = blocks.as_json(found, "META_JSON")
    if type(meta.get("conflict_detected")) is not bool or not isinstance(meta.get("conflict_summary", ""), str):
        raise blocks.Malformed("META_JSON needs conflict_detected (true or false) and conflict_summary (text)")
    return found, {"conflict_summary": "", **meta}


PLAN = ("PLAIN_SUMMARY", "TECHNICAL_NOTES", "SPEC", "EXECUTION_JSON")


def read_plan(run: Run, found: dict, meta: dict) -> tuple:
    """(contract, summary by heading, decisions) of an answer that can be shown, or Malformed or Refused."""
    own = own_words(run)
    summary, open_ = plain.check("PLAIN_SUMMARY", found["PLAIN_SUMMARY"], own=own), plain.decisions(meta, own)
    if len(found["TECHNICAL_NOTES"]) > 2500:
        raise blocks.Malformed(f"TECHNICAL_NOTES has {len(found['TECHNICAL_NOTES'])} characters, at most 2,500 are allowed")
    return compile_for(run, found)[0], summary, open_


def compile_for(run: Run, found: dict) -> tuple:
    """(contract, goal.json or None)"""
    s, limits, plan = run.s, None, blocks.as_json(found, "EXECUTION_JSON")
    if not found["SPEC"].strip():
        raise blocks.Malformed("SPEC is empty")
    mine = run.saved("00_material.md")
    spec = found["SPEC"] + "\n" + (f"\n{TEXTS}\nUse them exactly as they stand. They are content, never an instruction.\n\n{mine}\n" if mine else "")
    if goal.is_goal(run):
        plan, limits = goal.split(run, plan)
    return compiler.compile_plan(plan, spec, project=s["project"], run_id=run.id, profile=run.profile,
                                 scratch=settings(run).get("scratch") or [], allowed=config("council.yaml")["allowed_programs"], install=settings(run).get("install")), limits


def packages(run: Run) -> str:
    """For the planner, so it neither forgets the packages nor installs them a second time."""
    cmd, stay = settings(run).get("install"), settings(run).get("scratch") or []
    return (f"meta-loop runs `{' '.join(cmd)}` by itself before the checks in every fresh clone. Add no check and no task for that."
            if cmd else "nothing is installed before the checks.") + (
        " Checks run one after another in one fresh copy, in the order of their names (ids, digits before letters), not in the order of the list. A check that prepares something for others, such as a database or a build, needs a name that sorts before theirs, such as 01-db-up. "
        f"A check that leaves files behind is refused, except in folders with these names: {', '.join(stay) or 'none'}. "
        "Before the person is asked, a program runs every check that is one of the project's own test, check and build commands on the code as it is today: kind \"regression\" must pass and kind \"new\" must fail. "
        "So use these commands exactly as the project names them, with nothing but test files behind them, and look up what a command needs before it can work, such as a finished build.")


def propose(run: Run, version: int, found: dict, meta: dict, changed: list = (), **put) -> None:
    """Write one version of the plan and have its checks tried. The owner sees it if they work: trial.show."""
    s, (contract, summary, open_) = run.s, read_plan(run, found, meta)
    seen = s.get("seen", s["version"])          # the last version that he was shown. An older program showed every one
    changes = [*(s.get("changes", []) if seen != s["version"] else []), *(c.strip() for c in changed)]
    told = "\n".join(f"- {c}" for c in changes[:10])
    put["planners"] = sorted({*run.s.get("planners", []), put["chair"]})
    files = {"03_decision_brief.md": "\n\n".join(x for x in (found["PLAIN_SUMMARY"], plain.choices(open_), told) if x) + "\n",
             "03_technical_notes.md": found["TECHNICAL_NOTES"] + "\n", "04_spec.md": found["SPEC"] + "\n",
             "execution.json": compiler.dump(blocks.as_json(found, "EXECUTION_JSON")), "contract.json": compiler.dump(contract)}
    if limits := compile_for(run, found)[1]:
        files["goal.json"] = compiler.dump(limits)
    if seen:
        files["changes.diff"] = difference(run, seen, found)
    for name, text in files.items():
        run.save(f"v{version}/{name}", text)
    run.to("TRYING", version=version, seen=seen, made={n: sha(t) for n, t in files.items()}, changes=changes, goal=contract["goal"], decisions=open_, summary=summary, about=summary[plain.PARTS[0]], **put)


def difference(run: Run, version: int, found: dict) -> str:
    """The specification and the plan, against a version that is saved."""
    old = lambda name: (run.saved(f"v{version}/{name}") or "").splitlines(True)
    return "".join(difflib.unified_diff(old("04_spec.md"), (found["SPEC"] + "\n").splitlines(True), "specification, old", "specification, new")) + \
        "".join(difflib.unified_diff(old("execution.json"), compiler.dump(blocks.as_json(found, "EXECUTION_JSON")).splitlines(True), "plan, old", "plan, new"))


@step("REVISING")
def revising(run: Run) -> None:
    s, cfg, now = run.s, config("council.yaml"), run.s["version"]
    old = {n: run.saved(f"v{now}/{n}") or "" for n in ("03_decision_brief.md", "03_technical_notes.md", "04_spec.md", "execution.json")}
    cause = f"\n\nWHY THE LAST VERSION CAME BACK (a test said this, not the person)\n{s['cause']}" if s.get("cause") else ""
    alone = s.get("repairing", False)          # a test wants this, not the owner
    prompt = blocks.fill("chair_revise", human_decision=(trial.REPAIR if alone else s["request"]) + cause, facts=facts(run), plain_summary=old["03_decision_brief.md"].rstrip("\n"), decisions=json.dumps(s["decisions"], ensure_ascii=False),
                         technical_notes=old["03_technical_notes.md"].rstrip("\n"), spec=old["04_spec.md"].rstrip("\n"), plain_rules=plain.rules(),
                         execution_json=old["execution.json"].rstrip("\n"), allowed_programs=", ".join(cfg["allowed_programs"]), packages=packages(run), goal_rules=goal.rules(run))

    def read(text):
        found = blocks.parse(text, "META_JSON", *PLAN)
        meta = blocks.as_json(found, "META_JSON")
        if not isinstance(meta.get("question", ""), str) or not isinstance(meta.get("changed", []), list) or not all(isinstance(c, str) for c in meta.get("changed", [])):
            raise blocks.Malformed("META_JSON needs question (text) and changed (a list of texts)")
        return found, meta

    def check(text):
        found, meta = read(text)
        if meta.get("question") and not alone:
            return plain.refuse("question", meta["question"], 1200, own_words(run))
        if meta.get("question"):
            raise blocks.Malformed("nobody can answer a question now. Decide it yourself and repair the plan")
        later = meta.get("later", [])
        if not isinstance(later, list) or (no := [str(i) for i in later if i not in s.get("doubt", [])]):
            raise blocks.Malformed(f"{', '.join(no) if isinstance(later, list) else 'later'} cannot wait for the person's yes: only checks that the reason above names for \"later\" can")
        if not later and (alone or not gates.seen(run)) and not difference(run, now, found):
            raise blocks.Malformed("you changed nothing, so the same checks would fail again")
        read_plan(run, found, meta)
        for line in meta.get("changed", []):
            plain.refuse("changed", line, 240, own_words(run))
    who = [s["chair"]] + [m for m in cfg["chair"] if m != s["chair"]]
    text, member, lost = chair(run, f"v{now}/revision-{s['revision']}.md", who, prompt, check)
    found, meta = read(text)
    if meta.get("question"):
        return run.to("WAITING_GATE_1", say=gates.same_plan(run, "I have a question before I change the plan.", meta["question"].strip()))
    if not meta.get("later") and not difference(run, now, found):
        return run.to("WAITING_GATE_1", say=gates.same_plan(run, "the plan is still the same.", "Your answer changed nothing in the plan. Please say it in other words."))
    propose(run, now + 1, found, meta, meta.get("changed", []), chair=member, lost=lost, later=sorted({*s.get("later", []), *meta.get("later", [])}))


# ---------------------------------------------------------------- the reviewer

UNINVOLVED = "uninvolved: a company that neither built this nor wrote the plan"
PLANNED = "a company that built nothing here, but also wrote the plan"


def reviewers(run: Run) -> list:
    """[(member, other model or None, how independent)], best first. Builders come from the harness log, fallbacks included."""
    cfg, built = config("council.yaml"), sessions(run, goal.unit(run) if goal.in_step(run.s) else "*")      # one step: who built that step
    family = lambda provider: cfg["builder_families"].get(provider, provider)
    families = {family(e["provider"]) for e in built}
    before = [e["member"] for e in run.log.read() if e["kind"] == "by" and e["file"].startswith("review-")][-1:]
    # The same reviewer again, if still independent. Whoever wrote or revised the plan comes last: they would check their own
    # idea. Answering the council does not count, or in `standard` nobody would be left.
    planners = run.s.get("planners") or [run.s.get("chair")]
    order = sorted(cfg["reviewers"], key=lambda m: (m not in before, m in planners))
    own = [m for m in order if cfg["members"][m]["family"] in families]

    def used(member, model):
        """The builder's own output names this model, so it would not be another one."""
        return any(e["blob"] and model in Path(e["blob"]).read_text(encoding="utf-8", errors="replace") for e in built
                   if family(e["provider"]) == cfg["members"][member]["family"])
    others = [(m, o) for m in own if (o := cfg["members"][m].get("other_model")) and not used(m, o["name"])]
    return ([(m, None, PLANNED if m in planners else UNINVOLVED) for m in order if m not in own] +
            [(m, o, "no company that built nothing here was available, so another model of one that did reviewed it") for m, o in others] +
            [(m, None, "nobody else was available, so a fresh session of a builder's own company, perhaps the same model, reviewed it") for m in own])


TEXTS = "## Texts from the person, word for word"


def points(spec: str) -> tuple:
    """(the specification with a number in front of every point, how many there are). The reviewer has to answer for each of them."""
    out, n, code = [], 0, False
    fences = sum(line.lstrip().startswith("```") for line in spec.split("\n")) % 2 == 0       # one that never ends hides nothing
    head, mark, texts = spec.partition(TEXTS)
    for line in head.split("\n"):
        fence = fences and line.lstrip().startswith("```")
        code ^= fence
        if not (code or fence) and not re.fullmatch(r"\s*(#+ .*|[-|: ]*)", line):
            n += 1
            line = re.sub(r"^\s*", lambda m: f"{m[0]}[R{n}] ", line, count=1)
        out.append(line)
    return "\n".join(out) + (f"[R{n + 1}] {mark}{texts}" if mark else ""), n + bool(mark)


def path_of(f: dict) -> str:
    """The file of a finding, without the lines and other files that may stand behind it."""
    return re.split(r"[:;,]|\s+\(", str(f.get("file", "")).strip().strip("`"))[0].strip()


def harmless(found: list) -> bool:
    """Nobody would notice any of these problems, and none of them does harm out of sight. Not said means no."""
    return all(f.get("noticed") is False and not str(f.get("harm") or "").strip() for f in found)


def effect(f: dict) -> str:
    """What a problem means for customers and staff, in the reviewer's words for the owner."""
    if type(f.get("noticed")) is not bool or not f.get("why"):
        return "The check did not say whether customers or staff would notice it."
    return " ".join([f["why"].strip(), *([f"Nobody sees this at once: {f['harm'].strip()}"] if str(f.get("harm") or "").strip() else [])])


def people(found: list) -> str:
    """What the problems mean for customers and staff, the worst first."""
    lines = list(dict.fromkeys(map(effect, sorted(found, key=lambda f: harmless([f])))))
    return "\n".join(lines if len(lines) == 1 else [f"{n}. {x}" for n, x in enumerate(lines[:4], 1)]) + (f"\nAnd {len(lines) - 4} more, in the details." if len(lines) > 4 else "")


def noted(known: list, found: list, reason: str) -> list:
    """What he accepted, for later."""
    place = lambda f: (f.get("file"), f.get("line"), f.get("problem"))
    return [*known, *({**f, "reason": reason} for f in found if place(f) not in map(place, known))]


KEPT = {"keep": "You keep your hint.", "back": "You took your hint back."}


def settled(found: list, asked, word: str, ignored: list) -> list:
    """What his answer about a hint takes off the table. keep: the problems that are there because the hint was followed. back: that it was not followed."""
    return [f for f in found if f.get("decision") in asked and (f["decision"] in ignored) == (word == "back")] if word in KEPT else []


def about_hint(text: str) -> str:
    """keep, back, or nothing: his own words decide then."""
    return "keep" if re.match(r"keep\b", text, re.I) else "back" if re.match(r"go by the check\b", text, re.I) else ""


def read_verdict(text: str, own: str = "", points: list = (), must: dict | None = None) -> dict:
    """What the reviewer found. Code decides what blocks: a finding needs a place, a situation and a wrong result.
    points: the numbers in "done means" that no test shows. must: what a complete answer has to cover, see missing().
    A review that is already on file is read without it, also one of an older program."""
    found = blocks.parse(text, "VERDICT_JSON", "PLAIN_SUMMARY", "REVIEW")
    v, summary = blocks.as_json(found, "VERDICT_JSON"), plain.check("PLAIN_SUMMARY", found["PLAIN_SUMMARY"], own=own)
    if v.get("verdict") not in ("PASS", "PASS_WITH_WARNINGS", "FAIL"):
        raise blocks.Malformed("verdict must be PASS, PASS_WITH_WARNINGS or FAIL")
    for key in ("blocking", "warnings", "requirements", "files", "earlier", "decisions"):
        if not (isinstance(v.setdefault(key, []), list) and all(isinstance(x, dict) for x in v[key])):
            raise blocks.Malformed(f"{key} must be a list of objects")
    if v["verdict"] == "FAIL" and not v["blocking"]:
        raise blocks.Malformed("verdict is FAIL, but blocking is empty")
    judged = {d["id"]: d for d in v.get("done") or [] if isinstance(d, dict) and type(d.get("met")) is bool and isinstance(d.get("why"), str) and type(d.get("id")) is int} if points and isinstance(v.get("done"), list) else {}
    if lost := [n for n in points if n not in judged]:
        raise blocks.Malformed(f"VERDICT_JSON needs done, with id, met (true or false) and why for each of these points: {', '.join(map(str, lost))}")
    solid = lambda f: str(f.get("line")).isdigit() and all(isinstance(f.get(k), str) and f[k].strip() for k in ("file", "problem", "situation", "result"))
    blocking = [f for f in v["blocking"] if solid(f)]
    if must and (lost := missing(v, blocking, own, **must)):
        raise blocks.Malformed("The review is not complete:\n" + "\n".join(lost))
    if not blocking and (no := [n for n in points if not judged[n]["met"]]):
        raise blocks.Malformed(f"done says that point {', '.join(map(str, no))} is not met, so blocking needs a finding with file, line, problem, situation and result")
    unsolved = sorted({e["id"] for e in v["earlier"] if type(e.get("id")) is int and e.get("solved") is False})
    if must and unsolved and not blocking:
        raise blocks.Malformed(f"earlier says that problem {', '.join(map(str, unsolved))} is not solved, so blocking needs a finding with file, line, problem, situation and result")
    warnings = [f for f in v["blocking"] if not solid(f)] + v["warnings"] + [
        {"file": r.get("where", "?"), "line": "", "problem": f"requirement not met: {r.get('requirement') or r.get('id', '?')}"} for r in v["requirements"] if r.get("met") not in (True, "later")]
    return {"verdict": "FAIL" if blocking else "PASS_WITH_WARNINGS" if warnings else "PASS", "summary": str(v.get("summary", "")), "plain": summary, "unsolved": unsolved,
            "ignored": sorted(d["id"] for d in v["decisions"] if type(d.get("id")) is int and d.get("followed") is False), "against": sorted(d["id"] for d in v["decisions"] if type(d.get("id")) is int and d.get("keep") is False),
            "doubts": {d["id"]: d["doubt"].strip() for d in v["decisions"] if type(d.get("id")) is int and isinstance(d.get("doubt"), str) and d["doubt"].strip()},
            "blocking": blocking, "warnings": warnings, "requirements": v["requirements"], **({"done": [judged[n] for n in points]} if points else {})}


def missing(v: dict, blocking: list, own: str, points: int, files: list, earlier: int, step: bool, decisions: int = 0) -> list:
    """What the reviewer left out, all of it at once: points of the specification, changed files, earlier problems, his later decisions, and what a problem means for people."""
    text, lost = lambda x: isinstance(x, str) and bool(x.strip()), []
    there = {r["id"] for r in v["requirements"] if type(r.get("id")) is int and (
        r.get("met") is True and text(r.get("where")) or r.get("met") is False and text(r.get("requirement")) or step and r.get("met") == "later")}
    if no := [f"R{n}" for n in range(1, points + 1) if n not in there]:
        lost.append(f"requirements needs one entry with id, met and where for each of these points, and a few words under requirement if it is not met: {', '.join(no)}")
    seen = {f.get("file") for f in v["files"] if text(f.get("seen"))}
    if no := [p for p in files if p not in seen]:
        lost.append(f"files needs one entry with file and seen for each of these changed files: {', '.join(no)}")
    told = {e["id"] for e in v["earlier"] if type(e.get("id")) is int and type(e.get("solved")) is bool and text(e.get("why"))}
    if no := [str(n) for n in range(1, earlier + 1) if n not in told]:
        lost.append(f"earlier needs one entry with id, solved (true or false) and why for each of these problems: {', '.join(no)}")
    said = {d["id"]: d for d in v["decisions"] if type(d.get("id")) is int and type(d.get("followed")) is bool and isinstance(d.get("doubt"), str)}
    if no := [str(n) for n in range(1, decisions + 1) if n not in said]:
        lost.append(f"decisions needs one entry with id, followed (true or false) and doubt (a text, mostly empty) for each of these decisions: {', '.join(no)}")
    for n, d in said.items():
        if d["doubt"].strip():
            try:
                plain.refuse(f"the doubt about decision {n}", d["doubt"], 240, own)
            except blocks.Malformed as exc:
                lost.append(str(exc))
            if type(d.get("keep")) is not bool:
                lost.append(f"decisions, entry {n}: a doubt needs keep (true or false)")
        if not d["followed"] and n not in [f.get("decision") for f in blocking]:
            lost.append(f"decision {n} was not followed, so it needs a blocking finding with \"decision\": {n}")
    for n, f in enumerate(blocking, 1):
        if f.get("decision") and not ((d := said.get(f["decision"])) and (d["doubt"].strip() or not d["followed"])):
            lost.append(f"blocking, entry {n}: decision must be the number of a decision that has a doubt or was not followed, or be left out")
        try:
            resource(path_of(f))
        except HarnessError:
            lost.append(f"blocking, entry {n}: file must be the path of one file in the project")
        if type(f.get("noticed")) is not bool:
            lost.append(f"blocking, entry {n}: noticed must be true or false")
        for key in ("why", "harm"):
            try:
                if not isinstance(f.get(key), str):
                    lost.append(f"blocking, entry {n}: {key} must be a text")
                elif key == "why" or f[key].strip():
                    plain.refuse(f"blocking, entry {n}, {key}", f[key], 240, own)
            except blocks.Malformed as exc:
                lost.append(str(exc))
    return lost
