"""A goal: several steps, one after another, inside limits that the owner approves once.

His code fixes goal.json: "done means", the paths, the commands and the ceilings. A planner may change the steps in between.
Code compares every new step with these limits. Whatever lies outside becomes a question, and only the steps that depend on it wait.

One step is one small harness contract on the same branch. So leases, tries, fallback and landing stay where they are."""
import contextlib
import json
import math
import re
import shutil
import time

from . import blocks, build, compiler, council, gates, plain, run as runs
from .bridge import ROOT, HarnessError, LanderBusy, covers, file_lock, git, land_commit, overlaps, require, resource
from .compiler import INSTALL, Refused, dump
from .plain import CODE
from .run import Run, Stop, config, sha, step

TRIES = 4                                       # of one step, or steps in a row without anything new, before he is asked
EXTRA = {"done": "what done means", "paths": "everything any step may touch", "test_folders": "where later steps may add tests"}
BEFORE = ("WAITING_GATE_1", "REVISING", "TRYING")      # his yes to this version is still missing
# Whoever changes one of these changes what an approved command does.
GUARDED = re.compile(
    r"(^|/)(package\.json|package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml|pnpm-workspace\.yaml|yarn\.lock|bun\.lockb?|\.npmrc|\.yarnrc(\.yml)?|\.nvmrc|\.node-version|"
    r"pyproject\.toml|uv\.(lock|toml)|poetry\.lock|pipfile(\.lock)?|requirements[\w.-]*\.txt|setup\.(py|cfg)|tox\.ini|pytest\.ini|conftest\.py|sitecustomize\.py|usercustomize\.py|\.python-version|"
    r"(gnu)?makefile|[\w.-]+\.mk|cargo\.(toml|lock)|build\.rs|go\.(mod|sum|work)|package\.(swift|resolved)|"
    r"(jest|vitest|vite|playwright|cypress|karma|babel|webpack|rollup|esbuild)\.(config|setup)\.\w+|tsconfig[\w.-]*\.json|\.mocharc[\w.]*|\.git(modules|attributes))$|(^|/)\.(github|cargo|husky)(/|$)", re.I)


def guarded(path: str) -> bool:
    return bool(GUARDED.search(path))


# ---------------------------------------------------------------- the plan that the owner approves

def is_goal(run: Run) -> bool:
    return run.s["profile"] == "goal"


def going(s: dict) -> bool:
    """Its limits are approved, and it works inside them."""
    return bool(s.get("going")) and s["going"] == s["version"]


def rules(run: Run) -> str:
    """What the planner has to add for a goal. Nothing for every other run."""
    return (ROOT / "prompts" / "goal_rules.md").read_text(encoding="utf-8").replace("{{max_steps}}", str(run.profile["max_steps"])) if is_goal(run) else ""


def terms(run: Run) -> dict:
    text = run.saved(f"v{run.s['version']}/goal.json")
    require(text, "goal.json was changed after you approved it")
    return json.loads(text)


def split(run: Run, plan: dict) -> tuple:
    """(the plan as every run has it, goal.json), or every reason why this goal could not be held to."""
    own, most, bad = council.own_words(run), run.profile["max_steps"], []
    if lost := [f"{k} ({what})" for k, what in EXTRA.items() if not (isinstance(plan.get(k), list) and plan[k])]:
        raise Refused(f"a goal needs a list with at least one entry for: {', '.join(lost)}")
    tasks, checks = ([x for x in plan.get(k, []) if isinstance(x, dict)] if isinstance(plan.get(k), list) else [] for k in ("tasks", "checks"))
    if len(tasks) > most:
        bad.append(f"{len(tasks)} steps are too many, at most {most} are allowed")
    plain.refuse("the goal", str(plan.get("goal", "")), 240, own)
    for t in tasks:
        plain.refuse(f"the title of step {t.get('id')}", str(t.get("title", "")), 110, own)
        if len(str(t.get("brief", ""))) > 6000:
            bad.append(f"step {t.get('id')}: brief must have at most 6,000 characters")
    paths = compiler.paths(plan["paths"], "paths", bad)
    folders = compiler.paths(plan["test_folders"], "test_folders", bad)
    bad += [f"test_folders: {f} is outside paths" for f in folders if not covers(paths, f)]
    bad += [f"step {t.get('id')} owns {p}, which is outside paths" for t in tasks for p in t.get("owns") or [] if isinstance(p, str) and not covers(paths, p)] if paths else []
    done, kinds = plan["done"], {c.get("id"): c.get("kind") for c in checks}
    if len(done) > 8 or not all(isinstance(d, dict) and set(d) == {"text", "check"} and all(isinstance(x, str) for x in d.values()) for d in done):
        raise Refused("done needs 1 to 8 entries, each with text and check, and check is the id of a check or an empty text")
    for n, d in enumerate(done, 1):
        plain.refuse(f"done, entry {n}", d["text"], 200, own)
        if d["check"] and d["check"] not in kinds:
            bad.append(f"done, entry {n} names an unknown check: {d['check']}")
    if not any(kinds.get(d["check"]) == "new" for d in done):
        bad.append("done needs at least one entry whose check is of kind new, or nothing would show that the goal is reached")
    if bad:
        raise Refused("\n".join(bad))
    there = [p for p in git(run.repo, "ls-tree", "-r", "--name-only", "-z", run.s["base_commit"]).stdout.split("\0") if guarded(p) and p not in paths]
    folder = lambda p: ".github" if p.startswith(".github/") and not any(x.startswith(".github/") for x in paths) else p
    protected = list(dict.fromkeys([*(plan["protected"] if isinstance(plan.get("protected"), list) else []), *map(folder, there)]))
    rest = {**{k: v for k, v in plan.items() if k not in EXTRA}, "protected": protected, "tasks": [{k: v for k, v in t.items() if k != "title"} if isinstance(t, dict) else t for t in plan["tasks"]] if isinstance(plan.get("tasks"), list) else plan.get("tasks")}
    return rest, {"goal": plan["goal"], "done": [{"id": n, **d} for n, d in enumerate(done, 1)], "steps": [{"id": t.get("id"), "title": t["title"]} for t in tasks], "paths": paths, "protected": protected,
                  "test_folders": folders, "commands": [c.get("cmd") for c in checks], "limits": run.profile}


def in_full(g: dict) -> list:
    """What his yes to a goal fixes, point by point. It goes into the file with the details."""
    return [("Done means", "\n".join(f"{d['id']}. {d['text']} ({'a test shows it' if d['check'] else 'the reviewer judges it'})" for d in g["done"])),
            ("The steps", "\n".join(f"{n}. {t['title']}" for n, t in enumerate(g["steps"], 1)))]


def asked_parts(g: dict) -> list:
    """What the owner reads before he says yes."""
    most = g["limits"]
    return [("What your yes covers", f"What \"done\" means, in {len(g['done'])} points, and the limits, not every single step. You find the points and the {len(g['steps'])} steps at the top of the details. Inside the limits I may change, add or drop steps, and I tell you why at the end. I may never change what \"done means\". "
             f"The limits: only the parts of the project that are listed in the details, at most {most['max_steps']} steps and {most['max_hours']} hours of work. If a step needs more than that, I ask you, and the other steps go on."
             + (" This goal also changes how the project is installed or tested." if any(map(guarded, g["paths"])) else ""))]


FRESH = {"repairs": 0, "freed": 0, "problems": []}      # every step and the last look count their own repairs


def begin(run: Run) -> dict:
    """What a goal remembers, from his yes on."""
    plan = json.loads(run.saved(f"v{run.s['version']}/execution.json"))
    return {"going": run.s["version"], "todo": plan["tasks"], "checks": plan["checks"], "did": [], "proven": [], "red": [], "n": 0, "current": "", "final": False, "tip": run.s["base_commit"], "from": None, "undo": "",
            "fails": {}, "barren": 0, "plans": 0, "happened": "", "failed": False, "plan_changes": [], "asked": [], "settled": [], "granted": {"paths": [], "commands": []}, **FRESH, "accepted": None, "guidance": None, "held": {}}


# ---------------------------------------------------------------- which contract is being worked on

def unit(run: Run) -> str:
    """The end of its name in the harness: v1 is the whole plan, v1s2 the second attempt at a step, v1all the last look at everything."""
    s = run.s
    return f"v{s['version']}" + ("" if not going(s) else "all" if s["final"] else f"s{s['n']}" if s["n"] else "")


def place(run: Run) -> str:
    """Where its files are, inside the folder of the run."""
    s = run.s
    return f"v{s['version']}" + ("" if not going(s) else "/all" if s["final"] else f"/step-{s['n']}" if s["n"] else "")


def in_step(s: dict) -> bool:
    return going(s) and bool(s["n"]) and not s["final"]


def now_(s: dict) -> dict:
    return next(t for t in s["todo"] if t["id"] == s["current"])


def closed(run: Run) -> list:
    """Protected for every step. Where he allowed one file in a protected folder, the rest of the folder is listed file by file."""
    granted, out = run.s["granted"]["paths"], []
    for p in terms(run)["protected"]:
        if any(covers([p], x) for x in granted) and not covers(granted, p):
            out += [f for f in git(run.repo, "ls-tree", "-r", "--name-only", "-z", run.s["tip"], "--", p).stdout.split("\0") if f and not covers(granted, f)]
        elif not covers(granted, p):
            out.append(p)
    return out


def contract(run: Run) -> dict:
    """One step with the checks of all finished ones, or at the end every check and no task."""
    s, g, whole = run.s, terms(run), json.loads(run.saved(f"v{run.s['version']}/contract.json"))
    if s["final"]:                              # one after another, so they may share files
        tasks = [{"id": d["id"], "brief": d["title"], "owns": d["owns"], "depends_on": [x["id"] for x in s["did"][n - 1:n]], "checks": d["checks"]} for n, d in enumerate(s["did"])]
    else:
        t = now_(s)
        tasks = [{**{k: v for k, v in t.items() if k != "title"}, "depends_on": [], "brief": f"This is step {len(s['did']) + 1} of {len(s['did']) + len(s['todo'])} of a goal: {t['title']}. Do only this step. The specification "
                  "describes the whole goal. What the finished steps made is already here, and the other steps come later.\n\n" + words_for(run, t["id"]) + t["brief"]}]
    named = {c for t in tasks for c in t["checks"]}
    checks = [{**c, "kind": "regression" if c["id"] in s["proven"] else c["kind"]} for c in s["checks"] if c["kind"] == "regression" or c["id"] in named or c["id"] in s["proven"]]
    out = compiler.compile_plan({"goal": g["goal"], "checks": checks, "tasks": tasks, "protected": closed(run)}, whole["spec"], project=s["project"], run_id=run.id, profile=g["limits"],
                                scratch=whole["scratch"], allowed=config("council.yaml")["allowed_programs"], install=next((a["cmd"] for a in whole["assertions"] if a["id"] == INSTALL), None))
    return {**out, "tasks": [], "invariants": [a["id"] for a in out["assertions"]]} if s["final"] else out


def words_for(run: Run, sid: str) -> str:
    """What the owner answered about this step, for the AI that builds it."""
    said = "\n".join(f"- Question: {q['question']} Answer: {in_words(q, a)}" for q, a in answered(run) if q["step"] == sid and q["about"] != "review")
    return f"What the person answered about this step:\n{said[:1500]}\n\n" if said else ""


# ---------------------------------------------------------------- the steps of the loop

@step("NEXT_STEP")
def next_step(run: Run) -> None:
    """Code chooses. Answers from the owner come first, then the first step that waits for nothing."""
    s = run.s
    if new := [(q, a) for q, a in answered(run) if q["id"] not in s["settled"]]:
        granted = {k: [*s["granted"][k], *(x for _, a in new if a["choice"] == "yes" for x in a[k] if x not in s["granted"][k])] for k in ("paths", "commands")}
        plan = [f"The person answered question {q['id']} about step {q['step']}: {q['question']} Answer: {in_words(q, a)}" for q, a in new if q["about"] != "review" and (a["choice"] != "yes" or q["about"] == "stuck")]
        return run.to("PLANNING" if plan else "NEXT_STEP", "an answer came", **decided(run, [(q, a) for q, a in new if q["about"] == "review"]), settled=[*s["settled"], *(q["id"] for q, _ in new)], granted=granted, **({"happened": "\n".join(plan), "failed": True} if plan else {}))
    if not s["todo"]:
        return run.to("COMPILING", "all steps are done, now everything together", final=True, current="", undo="", **FRESH, **{"from": None})
    can = ready(s, open_steps(run))
    if not can:
        waits = open_questions(run)
        if not waits:
            raise Stop("No remaining step can start, and no question is open.", "The steps that are left wait for each other.")
        alone = {t["id"] for t in s["todo"]} <= open_steps(run)
        return run.to("WAITING_ANSWER", "waits for an answer", say=[x for q in waits for x in question_message(run, q, "Everything else is done." if alone else "Everything that does not depend on your answer is done.")])
    council.check_limits(run, building=True)
    if s["n"] >= (most := council.allowance(run)["steps"]):
        raise Stop(f"This goal has taken {s['n']} steps, attempts included, and {most} is its limit. retry allows a quarter more.", "This took as many steps as I planned for it, and it is not finished.",
                   "let me go on if you still want the result", question={"kind": "usage"})
    run.to("COMPILING", f"step {can[0]['id']}", n=s["n"] + 1, current=can[0]["id"], **FRESH, **{"from": s["tip"]})


def ready(s: dict, waiting: set) -> list:
    done = {d["id"] for d in s["did"]}
    return [t for t in s["todo"] if t["id"] not in waiting and set(t["depends_on"]) <= done]


def compiling(run: Run) -> None:
    """COMPILING for one step or for the last look. The approval itself was checked before."""
    s, c, ref = run.s, contract(run), f"refs/heads/{build.branch(run)}"
    t = {} if s["final"] else now_(s)
    run.save(f"{place(run)}/contract.json", dump(c))
    run.save(f"{place(run)}/execution.json", dump({"goal": c["goal"], "done": terms(run)["done"], "steps": [{k: d[k] for k in ("id", "title", "owns", "checks")} for d in s["did"]], "checks": s["checks"]} if s["final"] else
                                                  {"goal": c["goal"], "tasks": [t], "checks": [x for x in s["checks"] if x["id"] in t["checks"]]}))
    head = git(run.repo, "rev-parse", "--verify", "--quiet", ref, check=False).stdout.strip()
    if head != s["tip"]:
        if not head or head != s["undo"]:       # only what a failed step left behind is taken back
            raise Stop(f"The branch {build.branch(run)} is at {head[:12] or 'nothing'}, and it should be at {s['tip'][:12]}.", "Somebody else changed the place where I build.", "stop this run and start again")
        git(run.repo, "update-ref", ref, s["tip"], head)
    if s["final"]:
        build.prepare(run)
        ids = [a["id"] for a in c["assertions"]]
        run.save(f"{place(run)}/baseline.json", dump({"holds": [i for i in ids if i not in s["red"]], "fails": [i for i in ids if i in s["red"]], "problem": ""}))
        return run.to("EXECUTING")
    if lost := sorted({a["cmd"][0] for a in c["assertions"] if not shutil.which(a["cmd"][0])}):
        return failed(run, f"These programs are not installed: {', '.join(lost)}")
    build.prepare(run)
    seen = build.baseline(run)
    red, kinds = sorted({*s["red"], *seen["fails"]}), {x["id"]: x["kind"] for x in s["checks"]}
    if seen["problem"]:
        return failed(run, f"Its checks cannot be trusted on the code before the step: {seen['problem'][:1000]}")
    if broken := [i for i in seen["fails"] if i in c["invariants"]]:
        raise Stop(f"These checks passed after the last step and fail now, although nothing changed: {', '.join(broken)}", "A test passed a moment ago and fails now, although nothing was changed.", again=120)       # a busy Mac makes tests too slow
    new = [i for i in t["checks"] if kinds[i] == "new" and i not in s["proven"]]
    holds = [i for i in new if i in seen["holds"]]
    if worthless := [i for i in holds if i not in s["red"]]:
        return run.to("PLANNING", "a new check proves nothing", red=red, failed=True, barren=s["barren"] + 1, current="",
                      happened=f"Step {t['id']} was not started. This new check already passes on the code as it is, so it proves nothing: {', '.join(worthless)}")
    if new and holds == new:
        return run.to("PLANNING", "its checks already pass", red=red, failed=False, barren=0, current="", proven=[*s["proven"], *new],
                      happened=f"Step {t['id']} was not started. Its checks failed at the beginning, and since the steps before it they pass: {', '.join(new)}. Drop this step if nothing in it is left to do, and keep it otherwise.")
    run.to("EXECUTING", red=red)


def finished(run: Run, v: dict, commit: str, files: list) -> None:
    """Built, tested and reviewed. From here on nobody may break it."""
    s, t = run.s, now_(run.s)
    new = [c["id"] for c in s["checks"] if c["id"] in t["checks"] and c["kind"] == "new" and c["id"] not in s["proven"]]
    left = [x for x in s["todo"] if x["id"] != t["id"]]
    entry = {"id": t["id"], "title": t["title"], "owns": t["owns"], "checks": t["checks"], "n": s["n"], "commit": commit, "files": files, "reviewer": v["reviewer"], "level": v["level"], "summary": v["summary"][:600],
             "warnings": [f"{w.get('file', '?')}: {w.get('problem', '')}"[:300] for w in v["warnings"][:5]]}
    run.to("PLANNING" if left else "NEXT_STEP", f"step {t['id']} is done", did=[*s["did"], entry], todo=left, proven=[*s["proven"], *new], tip=commit, undo="", current="", failed=False, held=without(s, t["id"]),
           barren=0 if new else s["barren"] + 1, happened=f"Step {t['id']} succeeded: {t['title']}. All its checks pass.\nThe reviewer says: {entry['summary']}" + "".join(f"\nWarning: {w}" for w in entry["warnings"]))


def failed(run: Run, why: str) -> None:
    """Its work is undone. The first time a new plan follows. If that does not help either, only the owner can."""
    s, t = run.s, now_(run.s)
    if printed := build.outputs(run, [c["id"] for c in s["checks"] if f"'{c['id']}'" in why]):
        why = f"{why[:1500]}\n\n{printed}"
    keys = [f"step {t['id']}", *(f"check {c['id']}" for c in s["checks"] if c["id"] in t["checks"] and c["kind"] == "new" and c["id"] not in s["proven"])]
    times = max(s["fails"].get(k, 0) for k in keys) + 1
    head = git(run.repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{build.branch(run)}", check=False).stdout.strip()
    put = {"fails": {**s["fails"], **{k: times for k in keys}}, "undo": head, "current": "", "failed": True, "held": without(s, t["id"]), "happened": f"Step {t['id']}, \"{t['title']}\", did not succeed. Its work was undone. The reason:\n{why[:8000]}"}
    if times < TRIES and s["barren"] < TRIES - 1:
        return run.to("PLANNING", f"step {t['id']} failed", barren=s["barren"] + 1, **put)
    ask_person(run, [{"about": "stuck", "step": t["id"], "question": f"This step does not work: {t['title']}. " + (f"I tried it {times} times, each time in another way." if times > 1 else "The steps before it did not work either.") + " What should I do?", "recommend": "yes, I try it once more in a new way. A hint from you helps more than that.", "paths": [], "commands": [], "why": why[:2000]}], barren=0, **put)


# ---------------------------------------------------------------- a finished step that waits for his word about the review

def without(s: dict, sid: str) -> dict:
    return {k: v for k, v in (s.get("held") or {}).items() if k != sid}


def hold(run: Run, v: dict, file: str, why: str, work: list, stuck: list, doubts: dict, problems: list, **put) -> None:
    """The reviewer says no, and no repair may start without him. The work stays in reach under a name of its own, and only this step waits."""
    s, t, found = run.s, now_(run.s), v["blocking"]
    git(run.repo, "update-ref", f"refs/meta-loop/{run.id}-{t['id']}", v["commit"])
    take, loud = council.harmless(found), not council.harmless(stuck)
    wide = list(dict.fromkeys(map(council.path_of, stuck))) if loud and not doubts else []
    q = {"about": "review", "step": t["id"], "take": take and not doubts, "doubt": sorted(doubts), "repairable": len(stuck) < len(found), "paths": wide, "commands": [], "why": "\n".join(map(build.finding, found))}
    if doubts:
        told = council.decisions(run)
        q |= {"keep": not set(doubts) & set(v["against"]) or not q["repairable"], "question": " ".join(["You said:", *(f"\"{told[n - 1][:400]}\"" for n in doubts), "The AI that checked this step says:", *doubts.values(), "Does your hint stay?"])}
        q["recommend"] = "keep your hint." if q["keep"] else "go by the check here, not by your hint."
    else:
        q |= {"question": f"This step is built, but the AI that checked it says no. {why} {council.people(found)} Shall I repair it, or do you take it as it is?",
              "recommend": "take it as it is. I note it for later." if take else "yes, I may also change what is listed in the details, and I repair it there." if wide else "repair it once more."}
    entry = {"commit": v["commit"], "file": file, "found": found, "ignored": v["ignored"], "work": [*work, *(f for f in stuck if f not in work)], "problems": problems, "answer": ""}
    ask_person(run, [q], held={**without(s, t["id"]), t["id"]: entry}, undo=v["commit"], current="", failed=False, **put)


def wants(q: dict, a: dict) -> str:
    """His answer to a question about a review: take, keep or back (his hint), or repair."""
    if a["choice"] == "yes":
        return "take" if q["take"] else "repair" if not q["doubt"] else "keep" if q["keep"] else "back"
    return "take" if re.match(r"accept\b", a["text"], re.I) else q["doubt"] and council.about_hint(a["text"]) or "repair"


def decided(run: Run, new: list) -> dict:
    """What his answers about reviews mean for the steps that wait."""
    s = run.s
    held, known, heard, dropped, todo = dict(s.get("held") or {}), s.get("known") or [], set(s.get("heard") or []), set(s.get("dropped") or []), s["todo"]
    for q, a in new:
        h, want = held[q["step"]], wants(q, a)
        gone = h["found"] if want == "take" else council.settled(h["found"], q["doubt"], want, h["ignored"])
        reason = council.KEPT.get(want) or re.sub(r"^accept\b[\s,.:;-]*", "", a["text"], flags=re.I) or "Nobody would notice it."
        known, heard, dropped = council.noted(known, gone, reason), heard | set(q["doubt"]), dropped | set(q["doubt"] if want == "back" else [])
        held[q["step"]] = {**h, "answer": "take" if len(gone) == len(h["found"]) else "repair", "reason": reason, "work": [f for f in h["work"] if f not in gone]}
        todo = [{**t, "owns": list(dict.fromkeys([*t["owns"], *a["paths"]]))} if t["id"] == q["step"] else t for t in todo]
    return {"held": held, "known": known, "heard": sorted(heard), "dropped": sorted(dropped), "todo": todo} if new else {}


def put_back(run: Run) -> bool:
    """The finished work of a step that waited: landed and tested again without a worker, then repaired if he wants that. True if the run went on."""
    s = run.s
    h = (s.get("held") or {}).get(s["current"])
    if not h or s["repairs"]:                   # its repair is already on its way
        return False
    while (out := land_commit(build.harness_name(run), s["current"], h["commit"]))["status"] != "landed":
        if out["status"] not in ("busy", "retry"):
            failed(run, f"It was finished and waited for an answer. Now it no longer fits with what was built in the meantime: {out['detail'][:1000]}")
            return True
        run.check_abort()
        runs.pause(30)
    work = [f for f in h["work"] if inside(run, council.path_of(f)) or council.path_of(f) in (s.get("opened") or [])]
    if h["answer"] == "take" or not work:
        return False
    build.repair(run, json.loads(run.saved(f"{place(run)}/contract.json")), now_(s)["owns"], work, problems=h["problems"])
    return True


def taken(run: Run, commit: str) -> dict:
    """He took this step as it is, and it is still exactly that work: its review counts, with his reason."""
    h = (run.s.get("held") or {}).get(run.s["current"]) if in_step(run.s) else None
    same = lambda c: git(run.repo, "rev-parse", f"{c}^{{tree}}").stdout
    return {"file": h["file"], "reason": h["reason"]} if h and h["answer"] == "take" and same(h["commit"]) == same(commit) else {}


# ---------------------------------------------------------------- the planner

@step("PLANNING")
def planning(run: Run) -> None:
    s = run.s
    if s["barren"] >= TRIES:
        raise Stop(f"{TRIES} steps in a row brought no new check to pass.", f"The last {TRIES} steps brought nothing that a test can show, so the goal came no closer.",
                   "let me go on once. If this happens again, stop it and say the goal in other words", barren=0)
    g, file = terms(run), f"v{s['version']}/next-{s['plans'] + 1}.md"
    old = {"tasks": s["todo"], "checks": [c for c in s["checks"] if any(c["id"] in t["checks"] for t in s["todo"])]}
    waits, most = open_questions(run), council.allowance(run)["steps"]
    kept = [f"The step {i} is built and has its answer. Return it exactly as it is." for i in s.get("held") or {} if i not in open_steps(run)]
    prompt = blocks.fill(
        "chair_next", goal=g["goal"], wish=council.wish(run), done="\n".join(f"{d['id']}. {d['text']} " + ("(the last reviewer judges it)" if not d["check"] else f"(check {d['check']}, {'reached' if d['check'] in s['proven'] else 'not reached yet'})") for d in g["done"]),
        limits=limits_text(run, g, most), spec=json.loads(run.saved(f"v{s['version']}/contract.json"))["spec"], facts=council.facts(run), happened=s["happened"], remaining=dump(old).rstrip("\n"), max_steps=str(most),
        finished="\n".join(f"{n}. {d['id']}: {d['title']}. Checks: {', '.join(d['checks'])}. Files: {', '.join(d['files'][:20])}. The reviewer says: {d['summary']}" for n, d in enumerate(s["did"], 1)) or "(none)",
        answers="\n".join([*(f"{q['id']}. About step {q['step']}: {q['question']} Answer: {in_words(q, a)}" for q, a in answered(run)), *(f"Said without a question: {' '.join(x.split())}" for x in council.words_said(run)[s.get("folded", 0):])]) or "(none)",
        open="\n".join([*(f"{q['id']}. About step {q['step']}: {q['question']}" for q in waits), *kept]) or "(none)", plain_rules=plain.rules(), allowed_programs=", ".join(config("council.yaml")["allowed_programs"]), packages=council.packages(run))
    first = config("council.yaml")["chair"]
    try:
        text, member, _ = council.chair(run, file, sorted(first, key=lambda m: m != s["chair"]), prompt, lambda t: read_steps(run, t), commit=s["tip"])
    except Stop as e:
        if e.data.get("question") or s["failed"]:       # a limit, or the old steps are known not to work
            raise
        return run.to("NEXT_STEP", "no usable answer, so the approved steps go on", plans=s["plans"] + 1)
    new = read_steps(run, text)
    put = {"plans": s["plans"] + 1, "todo": new["tasks"], "checks": new["checks"]}
    if new["why"]:
        put["plan_changes"] = [*s["plan_changes"], {"after": len(s["did"]), "why": new["why"]}]
        put["planners"] = sorted({*s.get("planners", []), member})      # they would check their own idea later
    if new["questions"]:
        return ask_person(run, new["questions"], **put)
    run.to("NEXT_STEP", new["why"], **put)


def limits_text(run: Run, g: dict, most: int) -> str:
    s = run.s
    no = refused(run)
    return "\n".join(x for x in (
        f"A step may change: {', '.join([*g['paths'], *s['granted']['paths']])}", f"Protected, no step may change it: {', '.join(closed(run)) or 'nothing'}. New files of that kind are not allowed either, such as settings of tests or packages.",
        f"The person said no to: {', '.join(no)}" if no else "",
        f"A check runs one of these commands, or one of them with other test files from {', '.join(g['test_folders'])}:", *(f"- {gates.shown(c)}" for c in [*g["commands"], *s["granted"]["commands"]]),
        f"There are at most {most} steps in all, attempts included. {s['n']} are used.") if x)


def allowed_command(cmd: list, limits: dict) -> bool:
    """An approved command, or one with other test files behind it. Never another option."""
    def is_test(arg):
        with contextlib.suppress(HarnessError):
            return not arg.startswith("-") and bool(resource(arg.split("::")[0])) and covers(limits["test_folders"], arg.split("::")[0])
        return False

    def head(c):
        n = len(c)
        while n > 1 and is_test(c[n - 1]):
            n -= 1
        return c[:n]
    return cmd in limits["commands"] or (len(head(cmd)) < len(cmd) and head(cmd) in [head(c) for c in limits["commands"]])


def outside(t: dict, checks: dict, g: dict, granted: dict) -> dict:
    """What this step needs beyond the limits. Empty lists: nothing."""
    may, shut = [*g["paths"], *granted["paths"]], [p for p in g["protected"] if not covers(granted["paths"], p)]
    return {"paths": [p for p in t["owns"] if not covers(may, p) or (overlaps([p], shut) and not covers(granted["paths"], p)) or (guarded(p) and p not in may)],
            "commands": [checks[c]["cmd"] for c in t["checks"] if checks[c]["cmd"] not in granted["commands"] and not allowed_command(checks[c]["cmd"], g)]}


def inside(run: Run, path: str) -> bool:
    """May a repair change this file without a new question?"""
    with contextlib.suppress(HarnessError):
        return bool(resource(path)) and not outside({"owns": [path], "checks": []}, {}, terms(run), run.s["granted"])["paths"]
    return False


def widen(run: Run, owns: list) -> dict:
    """The step that is being worked on may change these files too."""
    return {"todo": [{**t, "owns": owns} if t["id"] == run.s["current"] else t for t in run.s["todo"]]}


def refused(run: Run) -> list:
    """What the owner said no to, as he saw it."""
    return [x for q, a in answered(run) if a["choice"] == "no" for x in (*q["paths"], *map(gates.shown, q["commands"]))]


def read_steps(run: Run, text: str) -> dict:
    """The steps that are left, compared with everything the owner fixed. Malformed or Refused says exactly what is wrong."""
    s, g, own, found = run.s, terms(run), council.own_words(run), blocks.parse(text, "META_JSON", "STEPS_JSON")
    meta, data = blocks.as_json(found, "META_JSON"), blocks.as_json(found, "STEPS_JSON")
    texts = lambda x: isinstance(x, list) and all(isinstance(i, str) for i in x)
    tasks, new, wishes = data.get("tasks"), data.get("checks", []), meta.get("questions", [])
    if not (isinstance(tasks, list) and all(isinstance(t, dict) and all(isinstance(t.get(k), str) for k in ("id", "title", "brief")) and all(texts(t.get(k)) for k in ("owns", "depends_on", "checks")) for t in tasks)):
        raise blocks.Malformed("STEPS_JSON needs tasks, and every step needs id, title, brief, owns, depends_on and checks")
    if not (isinstance(new, list) and all(isinstance(c, dict) and isinstance(c.get("id"), str) for c in new)):
        raise blocks.Malformed("checks must be a list of checks, each with an id")
    if not (isinstance(meta.get("why", ""), str) and isinstance(wishes, list) and all(isinstance(q, dict) and all(isinstance(q.get(k), str) for k in ("step", "question", "recommend")) for q in wishes)):
        raise blocks.Malformed("META_JSON needs why (text) and questions, each with step, question and recommend")

    known, done, bad = {c["id"]: c for c in s["checks"]}, {d["id"] for d in s["did"]}, []
    new = [c for c in new if c != known.get(c["id"])]
    bad += [f"check {c['id']} is already listed and cannot be changed. Another check needs another id" for c in new if c["id"] in known]
    bad += [f"check {c['id']}: a check that you add must be of kind new" for c in new if c.get("kind") != "new"]
    bad += [f"step {t['id']} is finished and cannot be used again" for t in tasks if t["id"] in done]
    bad += [f"step {t['id']}: brief must have at most 6,000 characters" for t in tasks if len(t["brief"]) > 6000]
    proves = {c for t in tasks for c in t["checks"]} | set(s["proven"])
    bad += [f"\"done means\" is fixed by the person, and no step names check {d['check']} any more ({d['text']})" for d in g["done"] if d["check"] and known[d["check"]]["kind"] == "new" and d["check"] not in proves]
    old = {t["id"]: t for t in s["todo"]}
    waiting = open_steps(run) | set(s.get("held") or {})
    bad += [f"step {i} waits for an answer of the person, or is built already. Return it exactly as it is" for i in sorted(waiting) if next((t for t in tasks if t["id"] == i), None) != old[i]]
    if bad:
        raise Refused("\n".join(bad))
    checks = {**known, **{c["id"]: c for c in new}}
    if tasks:                                   # the same rules as for the first plan. Limits are compared below, so nothing is protected here
        used = [{**c, "kind": "regression" if c["id"] in s["proven"] else c["kind"]} for c in checks.values() if c["kind"] == "regression" or c["id"] in proves or c in new]
        compiler.compile_plan({"goal": g["goal"], "checks": used, "protected": [], "tasks": [{**{k: v for k, v in t.items() if k != "title"}, "depends_on": [d for d in t["depends_on"] if d not in done]} for t in tasks]}, "-",
                              project=s["project"], run_id=run.id, profile=g["limits"], scratch=[], allowed=config("council.yaml")["allowed_programs"])
    differs = tasks != s["todo"] or bool(new)
    for t in tasks:
        plain.refuse(f"the title of step {t['id']}", t["title"], 110, own)
    why = plain.refuse("why", meta.get("why", ""), 240, own) if differs else ""
    ask, no = {}, refused(run)
    for q in wishes:
        if q["step"] not in {t["id"] for t in tasks} or q["step"] in waiting or q["step"] in ask:
            bad.append(f"a question about step {q['step']} is not possible: it is not left, or it already has a question")
        ask[q["step"]] = {"step": q["step"], "question": plain.refuse("question", q["question"], 600, own), "recommend": plain.refuse("recommend", q["recommend"], 240, own)}
    for t in tasks:
        more = outside(t, checks, g, s["granted"])
        names = [*more["paths"], *map(gates.shown, more["commands"])]
        for p in more["paths"]:
            if inside := [x for x in g["protected"] if x != p and covers([p], x)]:
                bad.append(f"step {t['id']}: {p} has protected files in it: {', '.join(inside[:5])}. Name the files that the step needs, not the folder")
        if t["id"] in ask:
            ask[t["id"]] |= {**more, "about": "limits" if names else "words"}
        if again := [x for x in names if x in no]:
            bad.append(f"step {t['id']}: the person said no to {', '.join(again)}. Plan it without that")
        elif names and t["id"] not in ask and t["id"] not in waiting:
            bad.append(f"step {t['id']} goes outside the limits with {', '.join(names)}. Plan it inside, or add a question about it for the person")
    if bad:
        raise Refused("\n".join(bad))
    return {"tasks": tasks, "checks": list(checks.values()), "why": why, "questions": list(ask.values())}


# ---------------------------------------------------------------- questions to the owner

def replies(run: Run) -> dict:
    """His answers, by question. They are in the log on their own, because he may answer while the run is working."""
    return {e["question"]: e for e in run.log.read() if e["kind"] == "reply" and e["version"] == run.s["version"]}


def question(run: Run, n: int) -> dict:
    text = run.saved(f"v{run.s['version']}/question-{n}.json")
    require(text, f"question-{n}.json was changed after I showed it to you")
    return json.loads(text)


def answered(run: Run) -> list:
    got = replies(run)
    return [(question(run, n), got[n]) for n in run.s.get("asked", []) if n in got]


def open_questions(run: Run) -> list:
    got = replies(run)
    return [question(run, n) for n in run.s.get("asked", []) if n not in got]


def alone(run: Run) -> list:
    """The questions that were settled without him."""
    return [q for q, a in answered(run) if a.get("alone")] if going(run.s) else []


def open_steps(run: Run) -> set:
    return {q["step"] for q in open_questions(run)}


def in_words(q: dict, a: dict) -> str:
    if a.get("alone"):
        return f"the person did not answer in time, so your recommendation counts: {q['recommend']}"
    return {"yes": f"yes, as recommended: {q['recommend']}", "no": "the person said no" + (f" to {', '.join([*q['paths'], *map(gates.shown, q['commands'])])}" if q["paths"] or q["commands"] else "") + (f". {a['text']}" if a["text"] else ""),
            "words": f"in the person's own words: {a['text']}"}[a["choice"]]


def ask_person(run: Run, found: list, **put) -> None:
    """Save the questions, send them, and go on with whatever does not depend on them."""
    s = {**run.s, **put}
    new = [{"id": len(s["asked"]) + n, "why": "", **q} for n, q in enumerate(found, 1)]
    for q in new:
        run.save(f"v{s['version']}/question-{q['id']}.json", dump(q))
    can = ready(s, open_steps(run) | {q["step"] for q in new})
    run.to("NEXT_STEP" if can else "WAITING_ANSWER", "asked a question", **{**put, "asked": [*s["asked"], *(q["id"] for q in new)]},
           say=[x for q in new for x in question_message(run, q, "The other steps go on in the meantime." if can else "Nothing else can go on until then.", s)])


def question_message(run: Run, q: dict, rest: str, s: dict | None = None) -> list:
    title = next((t["title"] for t in (s or run.s)["todo"] if t["id"] == q["step"]), q["step"])
    more = [*(f"File or folder: {p}" for p in q["paths"]), *(f"Command: {gates.shown(c)}" for c in q["commands"])]
    return plain.message(run, "I need your answer to a question.", [
        plain.about(run), ("Which part it is about", "" if q["about"] == "stuck" else title), ("What you decide", f"{q['question']} I recommend: {q['recommend']}"),
        ("What it changes", " ".join(["Your yes allows exactly what is listed in the details, for this goal only.", *(["It changes how the project is installed or tested."] if any(map(guarded, q["paths"])) else [])]) if more else ""),
        ("What happens next", f"{rest} Nothing goes live by your answer.")], ways(run, q), [f"Question {q['id']}, step {q['step']}", *more, *([q["why"]] if q["why"] else [])])


def ways(run: Run, q: dict) -> list:
    if q["about"] == "review":
        n, own = f"/ml {run.id} {q['id']}", ("Repair it with a hint from you", f"/ml {run.id} {q['id']}", f"your hint, then {CODE}")
        other = [("Keep my hint", f"{n} keep my hint", CODE)] if q["doubt"] and not q["keep"] else [("Go by the check", f"{n} go by the check, not by my hint", CODE)] if q["doubt"] and q["repairable"] else []
        return [("Yes, as I recommend", f"/ml {run.id} yes {q['id']}", CODE), *other, *([own] if q["repairable"] else []), *([] if q["take"] else [("Take it as it is", f"{n} accept", f"your reason, then {CODE}")]), ("Stop everything", f"/ml {run.id} abort", "")]
    return [("Yes, as I recommend", f"/ml {run.id} yes {q['id']}", CODE), *([("No, find another way", f"/ml {run.id} no {q['id']}", "")] if q["about"] != "stuck" else []),
            ("Answer in your own words", f"/ml {run.id} {q['id']}", f"your answer, then {CODE}"), ("Stop everything", f"/ml {run.id} abort", "")]


def takes(run: Run, words: str) -> bool:
    """Is this an answer to an open question? Then it counts at once, also while the run is working."""
    s = run.s
    return going(s) and s["state"] not in runs.FINISHED and bool(set(s["asked"]) - set(replies(run))) and (s["state"] != "ESCALATED" or bool(re.match(r"(?:yes|no|\d{1,2})\b", words.strip(), re.I)))


def reply(run: Run, words: str, code: str | None) -> list:
    """yes gives exactly what was asked. no allows nothing, so it needs no code. Own words need one, because a step is built with them, and they never widen a limit."""
    with file_lock(run.dir / "answers.lock", 10):
        got = replies(run)
        still = [n for n in run.s["asked"] if n not in got]
        m = re.fullmatch(r"(?:(yes|no)\b)?[\s,.:;-]*(?:(\d{1,2})\b)?[\s,.:;-]*(.*?)", words.strip(), re.S | re.I)
        word, number, rest = (m[1] or "").lower(), int(m[2]) if m[2] else None, m[3].strip()
        if number is not None and number not in still:
            raise gates.Question(f"There is no open question {number}. Open: {', '.join(map(str, still)) or 'none'}.")
        text = run.saved(f"v{run.s['version']}/question-{number or still[0]}.json") if number or len(still) == 1 else ""
        if text is None:
            raise gates.Question(f"Something was changed after I showed it to you, so nothing is approved. I recommend that you stop this run: /ml {run.id} abort")
        help_ = "\n\n".join(f"{q['question']}\n{gates.typed(ways(run, q))}" for q in ([json.loads(text)] if text else map(lambda n: question(run, n), still)))
        if not text or (not word and len(rest.split()) < (1 if number else 2)):
            raise gates.Question(f"I am not sure what \"{words[:60]}\" means here. Please answer one of:\n\n{help_}")
        q = json.loads(text)
        if set(re.findall(r"\w+", rest.lower())) <= gates.FILLER:
            rest = rest if not word else ""
        choice = "no" if word == "no" else "yes" if word == "yes" and not rest else "words"
        if len(rest) > 2000:
            raise gates.Question("An answer may have at most 2,000 characters.")
        if choice == "no" and q["about"] == "stuck":
            raise gates.Question(f"I cannot leave this step out, because your code fixed what \"done means\". Let me try again, give me a hint, or stop it:\n{gates.typed(ways(run, q))}")
        if q["about"] == "review" and (choice == "no" or choice == "words" and (rest.lower() == "accept" or not q["repairable"] and wants(q, {"choice": choice, "text": rest}) == "repair")):
            raise gates.Question(f"The step is built, and a plain no does not tell me what to do with it. Taking it as it is needs your reason. Please answer one of:\n{gates.typed(ways(run, q))}" if q["repairable"] else
                                 f"I may not repair this, because it is in a part that you did not say yes to. Please answer one of:\n{gates.typed(ways(run, q))}")
        if choice != "no":
            gates.use_code(code)
        said = f"{word}, {rest}" if choice == "words" and word else rest
        data = {"choice": choice, "text": said, "paths": q["paths"] if choice == "yes" else [], "commands": q["commands"] if choice == "yes" else []}
        gates.record(run, f"v{run.s['version']}/answer-{q['id']}.json", {"question": q["id"], "sha256": sha(text), **data})
        will = {"take": "I take this step as it is, note the problem for later and test it once more together with the rest.", "keep": f"Your hint stays. What the check had against it is noted for later. {gates.ON_MY_OWN}",
                "back": f"I go by the check. If something is left to repair, I repair it, and everything is tested and checked again. {gates.ON_MY_OWN}",
                "repair": f"I repair it, and everything is tested and checked again. {gates.ON_MY_OWN}"}[wants(q, data)] if q["about"] == "review" else ""
        say = gates.accepted(run, {"yes": f"you said yes to question {q['id']}.", "no": f"you said no to question {q['id']}.", "words": f"I use your answer to question {q['id']}."}[choice],
                             will or {"yes": "I go on with this step as I recommended.", "no": "I look for another way inside the limits. If there is none, I ask you again.", "words": "I plan this step again with your words. They allow nothing outside the limits."}[choice],
                             [("What you wrote", rest)] if rest else [], [*(f"Allowed: {x}" for x in (*data["paths"], *map(gates.shown, data["commands"])))])
        run.log.append("reply", question=q["id"], version=run.s["version"], say=say, **data)
        return say


def wake(run: Run) -> None:
    """An answer is there, and the run waits for it."""
    with contextlib.suppress(LanderBusy), file_lock(run.dir / "driver.lock", 3):
        if run.state == "WAITING_ANSWER" and set(replies(run)) - set(run.s["settled"]):
            run.to("NEXT_STEP", "an answer came")


# ---------------------------------------------------------------- limits

def hours(events: list, now: float) -> float:
    """Hours of work since his yes. The time in which everything waits for him does not count."""
    # ponytail: a Mac that is switched off in the middle of a step counts as working
    total, since, begun = 0.0, None, False
    for e in events:
        if e["kind"] == "state":
            total += e["ts"] - since if since is not None else 0
            begun = begun or e["to"] == "COMPILING"
            since = e["ts"] if begun and e["to"] not in runs.RESTING else None
    return (total + (now - since if since is not None else 0)) / 3600


def ceilings(run: Run, more: float) -> dict:
    p = terms(run)["limits"]
    return {"steps": math.ceil(p["max_steps"] * more), "hours": p["max_hours"] * more}


# ---------------------------------------------------------------- for the reviewer

def scope(run: Run, files: list) -> str:
    """What this review is about. Nothing for a run that is no goal."""
    s = run.s
    if not going(s):
        return ""
    if s["final"]:
        points = [f"POINT {d['id']}: {d['text']}" for d in terms(run)["done"] if not d["check"]]
        return "This is the last review of the whole goal. All steps are in the difference above, and each was reviewed on its own before. Judge whether they reach the goal together.\n" + (
            "The person fixed what \"done means\". No test shows the following points, so you judge them. Add to VERDICT_JSON: \"done\": [{\"id\": 3, \"met\": true, \"why\": \"one sentence\"}], with one entry for each point. "
            "A point that is not met needs a blocking finding.\n" + "\n".join(points) + "\n" if points else "")
    t = now_(s)
    old = [(d, p) for d in s["did"] for p in d["files"] if p in files and re.search(r"(^|[/_.-])(tests?|specs?)([/_.-]|$)", p, re.I)]
    return (f"This is step {len(s['did']) + 1} of {len(s['did']) + len(s['todo'])} of a goal: {t['title']}. Judge only this step. What the specification says about other steps is not missing: it comes later or is already there. "
            "For a point that belongs to another step write \"met\": \"later\" under requirements.\n" + (
                "\nCHANGED TESTS OF EARLIER STEPS\n" + "\n".join(f"- {p} (from the step \"{d['title']}\")" for d, p in old) + "\nSay for each of them whether it still proves as much as before. A test that proves less is a blocking finding.\n" if old else ""))


def judged(run: Run) -> list:
    """The numbers in "done means" that only the last reviewer can answer."""
    s = run.s
    return [d["id"] for d in terms(run)["done"] if not d["check"]] if going(s) and s["final"] else []


# ---------------------------------------------------------------- what the owner gets at the end, and in between

def reached(run: Run, v: dict) -> list:
    who, met = council.NAMES.get(v["reviewer"], v["reviewer"]), {d["id"]: d["met"] for d in v.get("done", [])}
    return [f"{d['id']}. {d['text']}: " + ("yes, a test shows it" if d["check"] else f"yes, {who} judged it" if met.get(d["id"]) else f"no, {who} does not see it") for d in terms(run)["done"]]


def result_parts(run: Run, v: dict) -> list:
    return [("Done means", "\n".join(reached(run, v))), ("What changed in the plan", "\n".join(f"- {c['why']}" for c in run.s["plan_changes"])),
            ("What I decided without your answer", "\n".join(f"- {q['question']} {q['recommend']}" for q in alone(run)))] if going(run.s) else []


def packet(run: Run, v: dict) -> list:
    """For the pull request: one section for each step."""
    s = run.s
    if not going(s):
        return []
    return ["## Done means", *reached(run, v), "", "## Steps", *(x for n, d in enumerate(s["did"], 1) for x in (
        f"### Step {n}: {d['title']}", "", f"Commit `{d['commit'][:12]}`, reviewed by {d['reviewer']} ({d['level']}). Checks: {', '.join(d['checks'])}.", "", d["summary"], *(f"- Warning: {w}" for w in d["warnings"]), "")),
        *(["## What changed in the plan", *(f"- After step {c['after']}: {c['why']}" for c in s["plan_changes"]), ""] if s["plan_changes"] else [])]


def where(run: Run) -> str:
    """For the list of all runs."""
    s = run.s
    if not going(s) or s["state"] in BEFORE or not s["todo"]:
        return ""
    return f", step {len(s['did']) + 1} of {len(s['did']) + len(s['todo'])}" + (", and has a question for you" if s["state"] != "WAITING_ANSWER" and open_steps(run) else "")


def shows(s: dict) -> bool:
    """Is it a goal on its way? Before his yes it looks like every other plan."""
    return going(s) and s["state"] not in BEFORE and not (s["state"] == "ESCALATED" and s.get("back") in BEFORE)


def status(run: Run, line: str) -> list:
    """At most six plain lines: the goal, which step of how many, what works, what changed and why, whether he is needed."""
    s, waits, flat = run.s, open_questions(run), lambda x: " ".join(x.split())
    total, left = len(s["did"]) + len(s["todo"]), s["todo"]
    step_ = next((t for t in left if t["id"] == s["current"]), None) or (ready(s, open_steps(run)) or left or [None])[0]
    need = "no."
    if waits and s["state"] not in runs.FINISHED:
        q, told = waits[0], gates.advice(run)
        newer = bool(told) and told[0] == "What I recommend"            # said after the question was asked
        no = newer and q["about"] not in ("stuck", "review")
        need = f"yes. {q['question']} I recommend: {told[1] if newer else q['recommend']} Answer: /ml {run.id} yes {q['id']} and {CODE}{f', or /ml {run.id} no {q['id']}' if no else ''}." + (f" {len(waits) - 1} more after that." if len(waits) > 1 else "")
    elif told := gates.advice(run):
        ask = s.get("question") or {}
        _, command, then = gates.ways_out(run, "review", ask["repairable"], q=ask)[0] if ask.get("kind") == "review" and s["state"] == "ESCALATED" else ("", f"/ml {run.id} retry" if s["state"] == "ESCALATED" else gates.next_word(run), CODE)
        need = f"yes. {told[1]} Answer: {command} and {then}."
    return ["\n".join(map(flat, (
        f"{run.id} {runs.label(run)}: Goal: {s['goal']}",
        f"Step {len(s['did']) + 1} of {total}: {step_['title']}. It {line}." if left else f"All {total} steps are done. It {line}.",
        "Works now: " + ("; ".join(d["title"] for d in s["did"]) or "Nothing yet") + ".",
        f"Plan: changed after step {s['plan_changes'][-1]['after']}. {s['plan_changes'][-1]['why']}" if s["plan_changes"] else "Plan: not changed.",
        f"I need you: {need}")))]
