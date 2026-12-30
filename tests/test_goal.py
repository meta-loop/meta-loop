"""goal mode. His code approves limits and "done means". The steps may change inside them, and code compares."""
import copy
import json
import os
import re
import signal
import time

import pytest

from meta_loop import council, fake, gates, goal, outbox, phone, run as runs, ship
from test_start_and_end import heard, prompts, states
from test_phone import send, telegram, wait_for  # noqa: F401  (telegram is a fixture)
from test_plain_messages import readable
from test_shipping import FAIL, FINDING, STILL, github, message, say  # noqa: F401  (github is a fixture)

BRIEF = "Export and read every month, also an empty one"
REST = ("WAITING_GATE_1", "WAITING_GATE_2", "WAITING_ANSWER", "ESCALATED", "SHIPPED", "ABORTED")
GOAL = fake.GOAL


@pytest.fixture
def still(monkeypatch):
    """Nobody drives by himself: the test says when."""
    monkeypatch.setattr(runs, "start", lambda run: 0)


def changed(**how):
    """The goal plan with parts of it replaced."""
    return {**copy.deepcopy(GOAL), **how}


def planned(lab, plan=None, **script):
    """Up to his question whether it may be built. Chosen from a list, so nobody asks whether the idea is right."""
    lab.script(**{**({"synth": [{"plan": plan}]} if plan else {}), **script})
    r = lab.run(brief=BRIEF, profile="goal")
    r.to("INIT", chosen=["abcd", 0, [1, 2]], sure=True)
    runs.drive(r)
    assert r.state == "WAITING_GATE_1", (r.s, message(lab, r))
    return r


def approved(lab, plan=None, **script):
    r = planned(lab, plan, **script)
    gates.answer(f"/ml {r.id} approve {lab.code()}")
    return r


def driven(lab, plan=None, **script):
    """Built in this process until it rests. Needs the fixture still."""
    r = approved(lab, plan, **script)
    runs.drive(r)
    return r


def works(lab):
    return sum(c.endswith(":work") for c in lab.calls())


def step(name, title, owns, check, after=(), brief="Do it."):
    return {"id": name, "title": title, "brief": brief, "owns": owns, "depends_on": list(after), "checks": [check]}


def check(name, file=None, kind="new", cmd=None):
    return {"id": name, "behavior": f"{name} works", "kind": kind, "cmd": cmd or ["python3", f"tests/{file or 'test_' + name + '.py'}"], "timeout_sec": 60}


def nxt(tasks, checks=(), why="", questions=()):
    """What the planner says after a step."""
    return {"next": {"tasks": tasks, "checks": list(checks)}, "why": why, "questions": list(questions)}


EXPORT, IMPORT, GUIDE = GOAL["tasks"]
ASK = {"step": "guide", "question": "Should the guide be in English or Portuguese?", "recommend": "Portuguese, because your shop is in Portugal."}


# ---- what his code approves

def test_the_plan_of_a_goal_shows_done_means_the_steps_and_what_the_yes_covers(lab, still):
    r = planned(lab)
    text = "\n".join(lab.said(r))
    assert "may I build this?" in text and "DONE MEANS" in text and "THE STEPS" in text and "WHAT YOUR YES COVERS" in text
    assert "1. An empty month exports a file with its header (a test shows it)" in text and "3. The guide explains an empty month (the reviewer judges it)" in text
    assert "1. An empty month can be exported\n2. An empty month can be read again" in text
    assert "limits" in text and "12 steps" in text and "48 hours" in text and "80 requests" in text and "50M" in text
    assert "python3 tests/test_empty_month.py" in text and "FILES THAT ANY STEP MAY CHANGE" in text and "src, tests, docs" in text
    limits = json.loads(r.saved("v1/goal.json"))
    assert set(limits) == {"goal", "done", "steps", "paths", "protected", "test_folders", "commands", "limits"} and "goal.json" in r.s["shown"]
    readable(r, BRIEF)


def test_a_goal_starts_like_every_idea_and_a_change_makes_version_2(lab, still):
    r = lab.run(brief=BRIEF, profile="goal")
    runs.drive(r)
    assert r.state == "WAITING_IDEA"
    runs.drive(lab.confirm(r))
    gates.answer(f"/ml {r.id} please also think of bakeries")
    runs.drive(r)
    assert r.state == "WAITING_GATE_1" and r.s["version"] == 2 and r.saved("v2/goal.json") and "DONE MEANS" in "\n".join(lab.said(r))
    assert "This is a goal" in prompts(lab, "synth")[0] and "This is a goal" in prompts(lab, "revise")[0]


@pytest.mark.parametrize("plan, says", [
    ({"done": []}, "done"), ({"done": [{"text": "All is well", "check": "nothing"}]}, "nothing"), ({"done": [{"text": "All is well", "check": ""}]}, "at least one"),
    ({"done": [{"text": "Run `npm test`", "check": "empty-month"}]}, "backtick"), ({"done": [{"text": "It is read", "check": "existing-suite"}]}, "at least one"),
    ({"paths": ["src"]}, "tests/test_empty_month.py"), ({"paths": ["."]}, "whole repository"), ({"paths": []}, "paths"), ({"test_folders": ["other"]}, "test_folders"),
    ({"tasks": [{**t, "title": ""} for t in GOAL["tasks"]]}, "title"), ({"tasks": [EXPORT, IMPORT, {**GUIDE, "owns": ["docs/guide.md", "Makefile"]}]}, "Makefile"),
    ({"tasks": [step(f"s{n}", "One more", [f"src/s{n}.py", f"tests/test_s{n}.py"], f"s{n}") for n in range(13)], "checks": [check(f"s{n}") for n in range(13)], "done": [{"text": "It works", "check": "s1"}]}, "at most 12")])
def test_a_goal_that_cannot_be_held_to_is_refused(lab, still, plan, says):
    (lab.repo / "Makefile").write_text("test:\n")
    lab.git("add", "."), lab.git("commit", "-qm", "make")
    lab.script(synth=[{"plan": changed(**plan)}, "answer"])
    r = lab.run(brief=BRIEF, profile="goal")
    r.to("INIT", chosen=["abcd", 0, [1]], sure=True)
    runs.drive(r)
    assert says in prompts(lab, "synth")[-1].rsplit("could not be used", 1)[1] and r.state == "WAITING_GATE_1"


def test_settings_of_tests_and_packages_are_protected_unless_he_is_told(lab, still):
    for name in ("package.json", "package-lock.json", "tests/conftest.py", ".github/workflows/ci.yml", "src/plain.py"):
        (lab.repo / name).parent.mkdir(parents=True, exist_ok=True)
        (lab.repo / name).write_text("{}\n")
    lab.git("add", "."), lab.git("commit", "-qm", "settings")
    r = planned(lab)
    assert set(json.loads(r.saved("v1/goal.json"))["protected"]) == {"tests/existing", "package.json", "package-lock.json", "tests/conftest.py", ".github"}
    r2 = planned(lab, changed(paths=[*GOAL["paths"], "package.json"], tasks=[EXPORT, IMPORT, {**GUIDE, "owns": ["docs/guide.md", "tests/test_guide.py", "package.json"]}]))
    assert "package.json" not in json.loads(r2.saved("v1/goal.json"))["protected"] and "how the project is installed or tested" in "\n".join(lab.said(r2))


def test_a_changed_limit_voids_his_code(lab, still):
    r = approved(lab)
    p = r.dir / "v1" / "goal.json"
    p.write_text(p.read_text().replace('"max_steps": 12', '"max_steps": 99'))
    runs.drive(r)
    assert r.state == "WAITING_GATE_1" and "void" in r.s["why"] and works(lab) == 0


# ---- the loop

def test_three_steps_one_branch_and_the_last_look_at_everything(lab, still):
    r = driven(lab)
    assert r.state == "WAITING_GATE_2", (r.s, message(lab, r))
    assert [d["id"] for d in r.s["did"]] == ["export", "import", "guide"] and works(lab) == 3
    assert sorted(d.name for d in (r.dir / "harness").iterdir()) == ["v1", "v1all", "v1s1", "v1s2", "v1s3"]
    second, last = (json.loads((r.dir / "harness" / u / "contract.json").read_text()) for u in ("v1s2", "v1all"))
    assert set(second["invariants"]) == {"existing-suite", "empty-month"} and [t["id"] for t in second["tasks"]] == ["import"]
    assert set(last["invariants"]) == {"existing-suite", "empty-month", "read-empty", "guide"} and last["tasks"] == []
    assert lab.calls().count("codex:review") == 4 and lab.calls().count("claude:next") == 2       # one review for each step and one for all, no planner after the last step
    text = "\n".join(lab.said(r))
    assert "DONE MEANS" in text and "4 of 4 tests pass" in text and "3. The guide explains an empty month: yes, Codex judged it" in text
    packet = (r.dir / "05_delivery_packet.md").read_text()
    assert all(f"### Step {n}: {t['title']}" in packet for n, t in enumerate(GOAL["tasks"], 1)) and packet.count("Commit `") >= 3
    readable(r, BRIEF)
    assert len(heard(r)) <= 4 + len(lab.said(r)), "no message for a step"


def test_the_result_goes_into_the_project_like_every_other(lab):
    r = approved(lab)
    lab.until(r, *REST[1:], seconds=90)
    say(lab, r, "merge", "SHIPPED", "ESCALATED", carrier="keyboard", seconds=60)
    assert r.s.get("merged") == lab.git("rev-parse", "main"), r.s
    assert lab.git("show", "main:docs/guide.md") and lab.git("show", "main:tests/test_header_only.py")
    assert ship.verify(r)[0] and "deleted" in ship.clean(r)[0]


def test_a_draft_on_github_has_one_section_for_each_step(lab, still, github):
    r = driven(lab)
    assert r.state == "SHIPPED", (r.s, message(lab, r))
    [pr] = github()
    assert pr["body"].count("### Step ") == 3 and "Done means" in pr["body"]


def test_every_step_and_the_reviewer_know_the_goal_but_only_do_their_part(lab, still):
    driven(lab)
    work, reviews = prompts(lab, "work"), prompts(lab, "review")
    assert "step 2 of 3" in work[1] and "Do only this step" in work[1] and "read_csv" in work[1]
    assert "step 1 of 3" in reviews[0] and "only this step" in reviews[0] and "importer.py" not in reviews[0].split("DIFF")[-1]
    assert "last review of the whole goal" in reviews[3] and "importer.py" in reviews[3].split("DIFF")[-1] and "export.py" in reviews[3].split("DIFF")[-1]


def test_the_planner_gets_results_and_no_transcript(lab, still):
    driven(lab)
    first = prompts(lab, "next")[0]
    for part in ("An empty month exports a file with its header", "export", "Does what the specification says", "read-empty", "tests", "at most 12 steps"):
        assert part in first, part
    assert "export done" not in first                                                   # what the worker said


# ---- the plan changes inside the limits

SPEED = step("speed", "Big months are exported quickly", ["src/speed.py", "tests/test_speed.py"], "speed")
SPEED_FILES = {"src/speed.py": "FAST = True\n", "tests/test_speed.py": 'import sys\nsys.path.insert(0, "src")\nfrom speed import FAST\nassert FAST\n'}


def test_a_new_step_inside_the_limits_starts_without_a_question(lab, still):
    r = driven(lab, next=[nxt([IMPORT, SPEED, GUIDE], [check("speed")], "Big months were slow."), "answer"], work=["answer", "answer", {"files": SPEED_FILES}, "answer"])
    assert r.state == "WAITING_GATE_2" and [d["id"] for d in r.s["did"]] == ["export", "import", "speed", "guide"], (r.s, message(lab, r))
    assert [c["why"] for c in r.s["plan_changes"]] == ["Big months were slow."] and "Big months were slow." in "\n".join(lab.said(r))
    assert "WAITING_ANSWER" not in states(r) and not r.s["asked"]


@pytest.mark.parametrize("bad, says", [
    (nxt([GUIDE], [], "Reading is not needed."), "done means"), (nxt([{**IMPORT, "checks": ["mine"]}, GUIDE], [check("mine")], "Simpler."), "done means"),
    (nxt([IMPORT, GUIDE], [check("read-empty", "test_empty_month.py")], "Simpler."), "read-empty"), (nxt([SPEED, IMPORT, GUIDE], [check("speed")]), "why"),
    (nxt([IMPORT, {**GUIDE, "depends_on": ["nobody"]}], [], "Order."), "nobody"), (nxt([IMPORT, {**GUIDE, "title": "Change docs/guide.md"}], [], "Name."), "path"),
    (nxt([IMPORT, {**GUIDE, "owns": ["docs/guide.md", "tests/test_guide.py", "Makefile"]}], [], "Make."), "question")])
def test_the_planner_cannot_lower_the_bar(lab, still, bad, says):
    (lab.repo / "Makefile").write_text("test:\n")
    lab.git("add", "."), lab.git("commit", "-qm", "make")
    r = driven(lab, next=[bad, "answer"])
    assert says in prompts(lab, "next")[1].rsplit("could not be used", 1)[1] and r.state == "WAITING_GATE_2"
    assert not r.s["plan_changes"] and [d["id"] for d in r.s["did"]] == ["export", "import", "guide"]


def test_without_a_usable_answer_the_approved_steps_go_on(lab, still):
    r = driven(lab, next=["bad"])
    assert r.state == "WAITING_GATE_2" and len(r.s["did"]) == 3 and not r.s["plan_changes"], r.s


# ---- outside the limits: a question, and the rest goes on

LOCK = {"step": "guide", "question": "May this step add a new package to the project?", "recommend": "yes, because the guide needs it."}
WIDER = {**GUIDE, "owns": ["docs/guide.md", "tests/test_guide.py", "package.json"], "depends_on": []}


@pytest.fixture
def package(lab):
    (lab.repo / "package.json").write_text("{}\n")
    lab.git("add", "."), lab.git("commit", "-qm", "package")


def asked(lab, *more, plan=None, **script):
    """After the first step the planner wants more than the limits allow, for the guide only."""
    return driven(lab, plan, next=[nxt([IMPORT, WIDER], [], "The guide needs a package.", [LOCK]), *more, "answer"], **script)


def test_a_step_outside_the_limits_is_asked_and_the_others_go_on(lab, still, package):
    r = asked(lab)
    assert r.state == "WAITING_ANSWER" and [d["id"] for d in r.s["did"]] == ["export", "import"] and works(lab) == 2
    texts = [t for t in heard(r) if "May this step add a new package" in t]
    assert len(texts) == 2 and "The other steps go on" in texts[0] and "Everything else is done" in texts[1]
    assert "package.json" in texts[0].split("DETAILS")[1] and f"/ml {r.id} yes 1" in texts[0] and f"/ml {r.id} no 1" in texts[0] and "I recommend: yes" in texts[0]
    readable(r, BRIEF)


def test_yes_needs_a_code_and_gives_exactly_what_was_asked(lab, still, package):
    r = asked(lab, work=["answer", "answer", {"files": {**fake.EDITS["guide"], "package.json": '{"name": "x"}\n'}}])
    with pytest.raises(gates.Question, match="6-digit code"):
        gates.answer(f"/ml {r.id} yes 1")
    with pytest.raises(gates.Question, match="wrong"):
        gates.answer(f"/ml {r.id} yes 1 000000")
    assert r.state == "WAITING_ANSWER"
    said = gates.answer(f"/ml {r.id} yes 1 {lab.code()}")
    assert "understood" in said and json.loads((r.dir / "v1" / "answer-1.json").read_text())["paths"] == ["package.json"]
    runs.drive(r)
    assert r.state == "WAITING_GATE_2" and lab.git("show", f"meta/{r.id}:package.json") == '{"name": "x"}', (r.s, message(lab, r))
    assert "package.json" in json.loads(r.saved("v1/goal.json"))["protected"]            # what he approved first is unchanged


def test_no_needs_no_code_and_the_planner_finds_a_way_inside(lab, still, package):
    r = asked(lab, "answer", nxt([{**GUIDE, "depends_on": []}], [], "It works without a package."))
    gates.answer(f"/ml {r.id} no 1 we use what is there")
    runs.drive(r)
    assert r.state == "WAITING_GATE_2", (r.s, message(lab, r))
    assert "we use what is there" in prompts(lab, "next")[-1] and "said no" in prompts(lab, "next")[-1] and lab.git("show", f"meta/{r.id}:package.json") == "{}"


def test_after_a_no_the_same_wish_is_refused(lab, still, package):
    r = asked(lab, "answer", nxt([WIDER], [], "Again.", [LOCK]), nxt([{**GUIDE, "depends_on": []}], [], "Without it."))
    gates.answer(f"/ml {r.id} no 1")
    runs.drive(r)
    assert "said no" in prompts(lab, "next")[-1].rsplit("could not be used", 1)[1] and r.state == "WAITING_GATE_2"


def test_a_command_outside_is_a_question_too(lab, still):
    other = nxt([IMPORT, GUIDE], [], "", ())
    other["next"] = {"tasks": [IMPORT, {**GUIDE, "checks": ["guide", "all"]}], "checks": [check("all", cmd=["python3", "-O", "tests/test_all.py"])]}
    r = driven(lab, next=[{**other, "why": "One test for all.", "questions": [LOCK]}, "answer"])
    assert r.state == "WAITING_ANSWER" and "python3 -O tests/test_all.py" in "\n".join(heard(r)), r.s


@pytest.mark.parametrize("cmd, fine", [(["python3", "tests/test_new.py"], True), (["python3", "tests/test_empty_month.py"], True), (["python3", "src/export.py"], False), (["python3", "-O", "tests/test_new.py"], False),
                                       (["python3", "tests/test_new.py", "--fast"], False), (["python3", "tests/../src/export.py"], False), (["uv", "run", "pytest"], False), (["python3"], False)])
def test_a_later_command_may_only_name_other_test_files(cmd, fine):
    limits = {"commands": [["python3", "tests/test_empty_month.py"]], "test_folders": ["tests"]}
    assert goal.allowed_command(cmd, limits) is fine


def test_a_question_of_the_planner_stops_only_its_step(lab, still):
    r = driven(lab, next=[nxt([IMPORT, {**GUIDE, "depends_on": []}], [], "The language is open.", [ASK]), "answer"])
    assert r.state == "WAITING_ANSWER" and [d["id"] for d in r.s["did"]] == ["export", "import"]
    with pytest.raises(gates.Question, match="6-digit code"):
        gates.answer(f"/ml {r.id} 1 both languages please")
    gates.answer(f"/ml {r.id} 1 both languages please {lab.code()}")
    runs.drive(r)
    assert r.state == "WAITING_GATE_2" and "both languages please" in prompts(lab, "next")[-1], (r.s, message(lab, r))


def test_yes_to_a_recommendation_needs_no_new_plan(lab, still):
    r = driven(lab, next=[nxt([IMPORT, {**GUIDE, "depends_on": []}], [], "The language is open.", [ASK]), "answer"])
    before = len(prompts(lab, "next"))
    gates.answer(f"/ml {r.id} yes {lab.code()}")
    runs.drive(r)
    assert r.state == "WAITING_GATE_2" and len(prompts(lab, "next")) == before


def test_if_nothing_else_can_go_on_there_is_one_message_and_it_waits(lab, still):
    r = driven(lab, next=[nxt([{**IMPORT, "depends_on": ["export"]}, {**GUIDE, "depends_on": ["import"]}], [], "The language is open.", [{**ASK, "step": "import"}])])
    assert r.state == "WAITING_ANSWER" and works(lab) == 1
    texts = [t for t in heard(r) if ASK["question"] in t]
    assert len(texts) == 1 and "Nothing else can go on" in texts[0]


def test_an_answer_counts_while_the_run_is_working(lab):
    r = approved(lab, next=[nxt([IMPORT, {**GUIDE, "depends_on": []}], [], "The language is open.", [ASK]), "answer"], work=["answer", {"files": fake.EDITS["import"], "wait": 6}, "answer"])
    give_up = time.time() + 60
    while not (r.s.get("asked") and r.state == "EXECUTING"):
        assert time.time() < give_up, r.s
        time.sleep(0.05)
    said = gates.answer(f"/ml {r.id} yes {lab.code()}")
    assert "understood" in said and r.state == "EXECUTING" and runs.is_live(r)
    lab.until(r, *REST[1:], seconds=90)
    assert r.state == "WAITING_GATE_2" and "WAITING_ANSWER" not in states(r), r.s


def test_an_answer_that_nobody_picked_up_is_found_by_tick(lab, still, package, monkeypatch):
    r = asked(lab)
    with monkeypatch.context() as m:
        m.setattr(goal, "wake", lambda run: None)
        gates.answer(f"/ml {r.id} yes 1 {lab.code()}")
    assert r.state == "WAITING_ANSWER"
    assert runs.tick() == [r.id] and r.state == "NEXT_STEP"


def test_answers_that_fit_no_question(lab, still, package):
    r = asked(lab)
    for words, says in (("yes 7", "no open question 7"), ("ok", "yes 1"), ("yes 1 but only for the guide", "6-digit code")):
        with pytest.raises(gates.Question, match=says):
            gates.answer(f"/ml {r.id} {words}")
    (r.dir / "v1" / "question-1.json").write_text("{}")
    with pytest.raises(gates.Question, match="changed"):
        gates.answer(f"/ml {r.id} yes 1 {lab.code()}")


def test_words_never_widen_a_limit(lab, still, package):
    r = asked(lab)
    gates.answer(f"/ml {r.id} yes 1 but only for the guide {lab.code()}")
    assert r.state == "NEXT_STEP" and not (r.dir / "v1" / "answer-1.json").exists() or json.loads((r.dir / "v1" / "answer-1.json").read_text())["choice"] == "words"
    runs.drive(r)
    assert not r.s["granted"]["paths"]


# ---- the limits themselves

@pytest.mark.parametrize("limit, says", [("max_steps: 12", "steps"), ("max_requests: 80", "requests"), ("max_tokens: 50000000", "tokens for building"), ("max_hours: 48", "hours")])
def test_the_first_limit_reached_stops_and_asks(lab, still, monkeypatch, limit, says):
    monkeypatch.setattr(runs, "MORE", 0)
    p = lab.paths["home"] / "council.yaml"
    line = next(x for x in p.read_text().split("\n") if x.strip().startswith("goal:"))
    small = {"max_steps: 12": "max_steps: 3", "max_requests: 80": "max_requests: 8", "max_tokens: 50000000": "max_tokens: 1000", "max_hours: 48": "max_hours: 0.0001"}[limit]
    p.write_text(p.read_text().replace(line, line.replace(limit, small)))
    more = {"next": [nxt([IMPORT, SPEED, GUIDE], [check("speed")], "Big months were slow."), "answer"], "work": ["answer", "answer", {"files": SPEED_FILES}, "answer"]}
    r = driven(lab, **(more if says == "steps" else {}))
    assert r.state == "ESCALATED" and r.s["question"] == {"kind": "usage"} and says in r.s["why"], (r.s, message(lab, r))
    back = r.s["back"]
    gates.answer(f"/ml {r.id} retry {lab.code()}")
    assert r.state == back and r.s["more"] == 1


def test_waiting_for_him_is_not_work(lab, still):
    r = approved(lab)
    log = [{"kind": "state", "to": t, "ts": h * 3600} for t, h in (("INIT", 0), ("WAITING_GATE_1", 1), ("COMPILING", 11), ("EXECUTING", 12), ("WAITING_ANSWER", 14), ("NEXT_STEP", 44), ("EXECUTING", 45))]
    assert goal.hours(log, 47 * 3600) == 3 + 3


# ---- a step that does not work

BROKEN = {"files": {"src/importer.py": "def read_csv(text):\n    return None\n", "tests/test_header_only.py": "assert False\n"}}


def test_a_failed_step_is_undone_and_gets_one_new_plan(lab, still):
    r = driven(lab, work=["answer", BROKEN, BROKEN, BROKEN, "answer"], next=["answer", nxt([{**IMPORT, "brief": "Another way."}, GUIDE], [], "The first way did not work."), "answer"])
    assert r.state == "WAITING_GATE_2" and [d["id"] for d in r.s["did"]] == ["export", "import", "guide"], (r.s, message(lab, r))
    assert "did not succeed" in prompts(lab, "next")[1] and "Another way." in prompts(lab, "work")[-2]
    log = lab.git("log", "--format=%H", f"meta/{r.id}").split()
    assert r.s["did"][0]["commit"] in log and lab.git("show", f"meta/{r.id}:src/importer.py").startswith("def read_csv(text):\n    lines")


def test_a_step_that_fails_again_is_a_question_and_the_others_go_on(lab, still):
    alone = changed(tasks=[EXPORT, IMPORT, {**GUIDE, "depends_on": []}])
    r = driven(lab, alone, work=["answer", *[BROKEN] * 12, "answer"], next=["answer", *[nxt([{**IMPORT, "brief": f"Another way, number {n}."}, {**GUIDE, "depends_on": []}], [], "The first way did not work.") for n in range(3)], "answer"])
    assert r.state == "WAITING_ANSWER" and [d["id"] for d in r.s["did"]] == ["export", "guide"], (r.s, message(lab, r))
    text = next(t for t in heard(r) if "I need your answer" in t)
    assert "tried it 4 times" in text and f"/ml {r.id} 1" in text and f"/ml {r.id} yes 1" in text
    with pytest.raises(gates.Question, match="done means"):
        gates.answer(f"/ml {r.id} no 1")
    lab.script(synth=[{"plan": alone}])
    gates.answer(f"/ml {r.id} 1 return an empty list {lab.code()}")
    runs.drive(r)
    assert r.state == "WAITING_GATE_2" and "return an empty list" in prompts(lab, "next")[-1], (r.s, message(lab, r))


def test_a_review_that_says_no_again_asks_him_and_plans_nothing_new(lab, still):
    """The step is not undone and planned again. Its work is kept, and he decides."""
    r = driven(lab, review=[FAIL, *[STILL] * 5, "answer"], work=["answer", *({"files": {"src/export.py": fake.EDITS["export"]["src/export.py"] + f"# {n}\n"}} for n in range(5)), "answer"])
    assert r.state == "WAITING_ANSWER" and not r.s["did"] and "header is wrong" in message(lab, r) and not prompts(lab, "next"), (r.s, message(lab, r))
    assert "# 4" in lab.git("show", f"refs/meta-loop/{r.id}-export:src/export.py")


def test_a_later_check_that_already_passes_proves_nothing(lab, still):
    r = driven(lab, next=[nxt([step("old", "What works stays", ["src/old.py"], "old"), IMPORT, GUIDE], [check("old", "existing/test_rows.py")], "One more test."), nxt([IMPORT, GUIDE], [], "That test showed nothing."), "answer"])
    assert r.state == "WAITING_GATE_2" and "already passes" in prompts(lab, "next")[1] and works(lab) == 3, (r.s, message(lab, r))


def test_four_steps_in_a_row_without_a_new_check_stop_the_run(lab, still):
    idle = lambda n: step(f"tidy{n}", "The same, but tidier", [f"src/tidy{n}.py"], "existing-suite", ["export"] if n == 1 else [f"tidy{n - 1}"])
    r = driven(lab, next=[nxt([*map(idle, range(1, 5)), IMPORT, GUIDE], [], "Tidy first."), "answer"], work=["answer", *({"files": {f"src/tidy{n}.py": "A = 1\n"}} for n in range(1, 5)), "answer"])
    assert r.state == "ESCALATED" and "nothing that a test can show" in message(lab, r), r.s
    gates.answer(f"/ml {r.id} retry {lab.code()}")
    runs.drive(r)
    assert r.state == "WAITING_GATE_2", (r.s, message(lab, r))


def test_new_test_settings_do_not_slip_in(lab, still):
    sly = {"files": {**fake.EDITS["import"], "tests/conftest.py": "raise SystemExit(0)\n"}}
    wide = changed(tasks=[EXPORT, {**IMPORT, "owns": ["src/importer.py", "tests"]}, {**GUIDE, "depends_on": ["import"]}])
    lab.git("rm", "-rq", "tests/existing"), lab.git("commit", "-qm", "no old tests")
    wide["checks"] = [c for c in wide["checks"] if c["kind"] == "new"]
    wide["protected"] = []
    wide["tasks"][1]["depends_on"] = ["export"]
    r = driven(lab, wide, work=["answer", sly, "answer"])
    assert "tests/conftest.py" in prompts(lab, "next")[1] and r.state == "WAITING_GATE_2", (r.s, message(lab, r))
    assert "conftest" not in lab.git("ls-tree", "-r", "--name-only", f"meta/{r.id}")


# ---- who reviews

def test_a_step_is_reviewed_with_a_view_to_its_own_builder_and_the_end_to_all(lab, still):
    r = driven(lab, **{"claude:work": ["answer", "rate_limit", "answer"], "codex:work": ["answer"]})
    assert r.state in ("WAITING_GATE_2", "SHIPPED"), (r.s, message(lab, r))
    built = {json.loads(x)["provider"] for f in (r.dir / "harness").glob("*/events.jsonl") for x in f.read_text().splitlines() if json.loads(x)["kind"] == "session"}
    assert [d["reviewer"] for d in r.s["did"]][0] == "codex" and "codex" in built
    assert json.loads(r.saved("05_review.json"))["reviewer"] not in built


def test_a_changed_test_of_an_earlier_step_is_named_to_the_reviewer(lab, still):
    again = {**IMPORT, "owns": [*IMPORT["owns"], "tests/test_empty_month.py"]}
    files = {**fake.EDITS["import"], "tests/test_empty_month.py": fake.EDITS["export"]["tests/test_empty_month.py"] + "# less\n"}
    r = driven(lab, changed(tasks=[EXPORT, again, GUIDE]), work=["answer", {"files": files}, "answer"])
    reviews = prompts(lab, "review")
    assert "CHANGED TESTS OF EARLIER STEPS" in reviews[1] and "tests/test_empty_month.py" in reviews[1].split("CHANGED TESTS OF EARLIER STEPS")[1][:200]
    assert "CHANGED TESTS OF EARLIER STEPS" not in reviews[0] and r.state == "WAITING_GATE_2"


def test_only_the_last_review_can_say_that_a_judged_point_is_reached(lab, still):
    silent = {"verdict": {"done": []}}
    r = driven(lab, review=["answer", "answer", "answer", silent, "answer"])
    assert "done" in prompts(lab, "review")[-1].rsplit("could not be used", 1)[1] and r.state == "WAITING_GATE_2"


def test_a_no_at_the_end_that_stays_after_a_repair_is_a_question(lab, still):
    no = {"verdict": {"verdict": "FAIL", "blocking": [{**FINDING, "file": "docs/guide.md", "check_id": "guide"}], "done": [{"id": 3, "met": False, "why": "It says nothing about empty months."}]}}
    stays = {**no, "unsolved": [1]}
    r = driven(lab, review=["answer", "answer", "answer", no, *[stays] * 5], work=["answer", "answer", "answer", *({"files": {"docs/guide.md": f"An empty month has a header. {n}\n"}} for n in range(5))])
    assert r.state == "ESCALATED" and works(lab) == 8 and "header is wrong" in message(lab, r), (r.s, message(lab, r))
    lab.script()
    gates.answer(f"/ml {r.id} guidance say it clearly {lab.code()}")
    assert r.state == "VERIFYING"


# ---- /ml ID during a goal

def six(r):
    [text] = phone.status(r)
    lines = text.split("\n")
    assert len(lines) <= 6 and all(lines) and text.startswith(f"{r.id} project-a") and "DETAILS" not in text, text
    return lines


def test_the_status_is_at_most_six_plain_lines(lab, still, package):
    r = approved(lab)
    assert "Step 1 of 3" in six(r)[1] and "Nothing yet" in six(r)[2]
    runs.drive(r)
    text = "\n".join(six(r))
    assert "All 3 steps are done" in text and "An empty month can be read again" in text and "I need you: yes" in text and f"/ml {r.id} merge" in text or "merge" in text


def test_the_status_says_what_changed_and_what_he_is_asked(lab, still, package):
    r = asked(lab)
    lines = six(r)
    assert "Goal: " in lines[0] and "Step 3 of 3" in lines[1] and "An empty month can be exported" in lines[2] and "The guide needs a package." in lines[3]
    assert "I need you: yes" in lines[4] and LOCK["question"] in lines[4] and LOCK["recommend"] in lines[4] and f"/ml {r.id} yes 1" in lines[4]
    assert f"{r.id} project-a" in phone.open_runs() and "step 3 of 3" in phone.open_runs()


def test_the_status_says_when_it_was_interrupted(lab, still):
    r = approved(lab)
    assert "goes on by itself within 5 minutes" in six(r)[1] and "I need you: no" in "\n".join(six(r))


# ---- a stop in the middle

@pytest.mark.parametrize("when", ["start", "end"])
def test_killed_at_every_state_the_goal_finishes_and_pays_for_nothing_twice(lab, still, when):
    from test_shipping import KILLS, driver
    kinds = ["COMPILING", "EXECUTING", "VERIFYING", "PLANNING", "NEXT_STEP"]
    r, kills, give_up = approved(lab), 0, time.time() + 110
    while r.state not in ("WAITING_GATE_2", "SHIPPED"):
        assert time.time() < give_up and r.state not in ("ESCALATED", "WAITING_ANSWER"), (r.s, kills)
        kills += driver(lab, r, KILLS.format(states=kinds, root=lab.root, when=when)) == -9
    assert kills == len(kinds) and len(r.s["did"]) == 3
    assert works(lab) == 3 and lab.calls().count("codex:review") == 4 and lab.calls().count("claude:next") == 2


def test_killed_in_the_middle_of_a_step_tick_goes_on(lab):
    r = approved(lab, work=["answer", {"files": fake.EDITS["import"], "wait": 3}, "answer"])
    give_up = time.time() + 60
    while not (r.state == "EXECUTING" and r.s.get("current") == "import" and runs.is_live(r) and len(lab.calls("start")) > len(lab.calls())):
        assert time.time() < give_up, r.s
        time.sleep(0.05)
    os.kill(int((r.dir / "driver.pid").read_text()), signal.SIGKILL)
    while runs.is_live(r):
        time.sleep(0.05)
    assert "goes on by itself" in "\n".join(six(r))
    assert runs.tick() == [r.id]
    lab.until(r, *REST[1:], seconds=90)
    assert r.state == "WAITING_GATE_2" and [d["id"] for d in r.s["did"]] == ["export", "import", "guide"], r.s


# ---- the same by phone, and around it

def test_an_answer_from_the_phone_counts_and_is_repeated_once(lab, still, telegram, package):
    r = asked(lab)
    send(f"/ml {r.id} no 1", message="77")
    assert r.state == "NEXT_STEP" and goal.replies(r)[1]["choice"] == "no"
    wait_for(lambda: not outbox.pending(r) and any("you said no to question 1" in text for _, text in telegram()))
    assert sum("you said no to question 1" in text for _, text in telegram()) == 1
    send(f"/ml {r.id}", message="78")
    [status] = [text for _, text in telegram() if "Goal: " in text]
    assert status.count("\n") <= 5 and "I need you: no" in status


def test_a_question_open_does_not_keep_him_from_stopping(lab, still, package):
    r = asked(lab)
    assert "stopped" in gates.answer(f"/ml {r.id} abort") and r.state == "ABORTED"
    assert "I need you: no" in "\n".join(six(r))
    with pytest.raises(gates.Question):
        gates.answer(f"/ml {r.id} yes 1 {lab.code()}")


def test_a_word_for_something_else_approves_nothing(lab, still, package):
    r = asked(lab)
    for words in ("approve", "merge", "retry", "defaults"):
        with pytest.raises(gates.Question, match="yes 1"):
            gates.answer(f"/ml {r.id} {words} {lab.code()}")
    assert not goal.replies(r) and r.state == "WAITING_ANSWER"


def test_the_status_never_recommends_something_older_than_the_last_message(lab, still, package):
    r = asked(lab)
    gates.recommend(r, "Say no. The guide works without a package.")
    text = "\n".join(six(r))
    assert "Say no. The guide works without a package." in text and LOCK["recommend"] not in text


def test_while_a_question_is_open_the_list_of_runs_says_so(lab, still):
    alone = changed(tasks=[EXPORT, IMPORT, {**GUIDE, "depends_on": []}])
    r = approved(lab, alone, next=[nxt([IMPORT, {**GUIDE, "depends_on": []}], [], "The language is open.", [ASK]), "answer"])
    lab.script(next=[nxt([IMPORT, {**GUIDE, "depends_on": [], "brief": "Ask first."}], [], "The language is open.", [ASK]), "answer"])
    while r.s["state"] != "PLANNING":
        runs.STEPS[r.state](r)
    runs.STEPS["PLANNING"](r)
    assert r.state == "NEXT_STEP" and "has a question for you" in phone.open_runs() and "I need you: yes" in "\n".join(six(r))


# ---- found when I read my own code again

def test_a_fifth_failure_is_asked_at_once_and_counted_right(lab, still):
    """Building always costs. After "try again" one more failure comes back to him, with the true number."""
    alone = changed(tasks=[EXPORT, {**IMPORT, "depends_on": []}, {**GUIDE, "depends_on": ["import"]}])
    r = driven(lab, alone, work=["answer", *[BROKEN] * 15, "answer"])
    assert r.state == "WAITING_ANSWER" and "I tried it 4 times" in "\n".join(heard(r)), r.s
    gates.answer(f"/ml {r.id} yes 1 {lab.code()}")
    runs.drive(r)
    assert r.state == "WAITING_ANSWER" and "I tried it 5 times" in "\n".join(lab.said(r)) and works(lab) == 16, (r.s, message(lab, r))


def test_a_question_cannot_open_a_folder_with_protected_files_in_it(lab, still):
    (lab.repo / "app").mkdir()
    (lab.repo / "app" / "package.json").write_text("{}\n")
    lab.git("add", "."), lab.git("commit", "-qm", "app")
    wide = {**GUIDE, "owns": ["docs/guide.md", "tests/test_guide.py", "app"]}
    r = driven(lab, next=[nxt([IMPORT, wide], [], "The guide needs the app.", [LOCK]), "answer"])
    refused = prompts(lab, "next")[1].rsplit("could not be used", 1)[1]
    assert "app/package.json" in refused and "Name the files" in refused and r.state == "WAITING_GATE_2" and not r.s["asked"]


def test_the_last_reviewer_sees_no_earlier_verdict(lab, still):
    driven(lab, review=[{"verdict": {"summary": "A very special summary."}}, "answer"])
    last = prompts(lab, "review")[-1]
    assert "last review of the whole goal" in last and "A very special summary." not in last and "An empty month can be exported" in last
