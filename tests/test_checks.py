"""What the owner ran into with an early run: he said yes, and then a planned check could not work.
Checks are tried on the untouched project before he is asked, and technical mistakes are repaired without him."""
import copy
import json
import re

import pytest

from meta_loop import build, fake, gates, phone, run as runs, trial

from test_start_and_end import prompts, states
from test_plain_messages import readable
from test_goal import BROKEN, EXPORT, GOAL, GUIDE, IMPORT, driven, still  # noqa: F401  (still is a fixture)
from test_shipping import message

MISSING = "web/dist missing: run build before guardrail scan"
NO_DATABASE = "connect ECONNREFUSED 127.0.0.1:5432"
LEFT_OUT = "One test of the wording was left out, because it needs a finished page."
npm = lambda name, *files: ["npm", "run", name, *(["--", *files] if files else [])]
check = lambda name, kind, cmd: {"id": name, "behavior": f"{name} works", "kind": kind, "cmd": cmd, "timeout_sec": 60}

UNIT = check("unit-suite", "regression", npm("test:unit"))
NEW = check("empty-month", "new", npm("test:unit", "tests/test_empty_month.py"))
WORDS = check("guardrails", "regression", npm("check:words"))
OTHER = check("rows", "regression", ["python3", "tests/existing/test_rows.py"])     # a model wrote this one
DATABASE = check("01-db-up", "regression", npm("db:up"))
API = check("api-suite", "regression", npm("test:api"))


def plan(*checks, **more):
    return {**copy.deepcopy(fake.PLAN), "checks": [NEW, *checks], "tasks": [{**fake.PLAN["tasks"][0], "checks": ["empty-month"]}], **more}


@pytest.fixture
def shop(lab):
    """A project with commands of its own, like webshop: npm, a build that leaves a folder, a scan that needs it, a database."""
    mark = lab.root / "database"
    files = {
        "package.json": json.dumps({"name": "toy", "private": True, "scripts": {
            "test:unit": "python3 scripts/unit.py", "check:words": "python3 scripts/words.py", "build": "python3 scripts/build.py", "db:up": "python3 scripts/db.py", "test:api": "python3 scripts/api.py"}}),
        "scripts/unit.py": 'import glob, runpy, sys\nfor f in sys.argv[1:] or glob.glob("tests/**/test_*.py", recursive=True):\n    runpy.run_path(f)\nprint("all good")\n',
        "scripts/words.py": f'import os, sys\nprint("\\033[32m29 passed\\033[39m")\nif not os.path.exists("web/dist"):\n    print("guardrail failures:\\n{MISSING}")\n    sys.exit(1)\n',
        "scripts/build.py": 'import os\nos.makedirs("web/dist")\nopen("web/dist/index.html", "w").write("built")\n',
        "scripts/db.py": f'open({str(mark)!r}, "a").write("up\\n")\n',
        "scripts/api.py": f'import os, sys\nif not os.path.exists({str(mark)!r}):\n    sys.exit("{NO_DATABASE}")\n'}
    for name, text in files.items():
        (lab.repo / name).parent.mkdir(parents=True, exist_ok=True)
        (lab.repo / name).write_text(text)
    lab.git("add", "."), lab.git("commit", "-qm", "own commands")
    lab.database = mark
    return lab


def setting(lab, line):
    p = lab.paths["home"] / "projects.yaml"
    p.write_text(p.read_text().replace("scratch: []", line))


def planned(lab, first, *revised, **script):
    """Driven until it asks him something. revised: the plans that the repairs bring."""
    lab.script(**{"synth": [{"plan": first}], "revise": [x if isinstance(x, dict) and "plan" in x else {"plan": x, "changed": [LEFT_OUT]} for x in revised] or ["answer"], **script})
    r = lab.run(profile="quick")
    runs.drive(r)
    return r


def refused(r, words):
    before = states(r)
    with pytest.raises(gates.Question) as asked:
        gates.answer(f"/ml {r.id} {words}")
    assert states(r) == before
    return str(asked.value)


def asked(r):
    """How often he was asked whether it may be built."""
    return sum("may I build this?" in t for e in r.log.read() if e["kind"] == "state" for t in e["say"])


def tried(r):
    return json.loads(r.saved(f"v{r.s['version']}/tried.json"))


# ---- which commands may run before his code

PACKAGE = {"app/package.json": json.dumps({"scripts": {k: "x" for k in ("test:unit", "test", "typecheck", "lint", "build", "check:words", "db:up", "testdb", "deploy", "start", "build:deploy", "test:watch", "lint:fix", "verify")}}),
           "pyproject.toml": '[dependency-groups]\ndev = ["pytest"]\n'}


@pytest.mark.parametrize("cmd", [
    "npm --prefix app run test:unit", "npm --prefix app test", "npm --prefix app run typecheck", "npm --prefix app run lint", "npm --prefix app run build", "npm --prefix app run check:words", "npm --prefix app run verify",
    "npm --prefix app run test:unit -- tests/unit/new.test.ts", "npm --prefix app run test:unit -- src/a.spec.ts tests/b.ts", "pnpm --dir app run lint",
    "uv run pytest", "uv run -q pytest -q", "uv run --locked pytest -q tests/test_a.py", "uv run pytest -q tests/test_a.py::test_one", "python3 -m pytest -q tests"])
def test_the_own_test_check_and_build_commands_may_run_before_the_code(cmd):
    assert trial.own(cmd.split(), PACKAGE.get)


@pytest.mark.parametrize("cmd", [
    "npm --prefix app run db:up", "npm --prefix app run testdb", "npm --prefix app run deploy", "npm --prefix app run build:deploy", "npm --prefix app run start", "npm --prefix app run test:watch", "npm --prefix app run lint:fix",
    "npm --prefix app run nothing", "npm --prefix other run test:unit", "npm run test:unit", "npm --prefix ../app run test:unit", "npm --prefix app ci", "npm --prefix app install left-pad", "npm --prefix app exec vitest", "npm --prefix app run",
    "npm --prefix app run test:unit -- --config=evil.ts", "npm --prefix app run test:unit -- /etc/tests/a.test.ts", "npm --prefix app run test:unit -- ../tests/a.test.ts", "npm --prefix app run test:unit -- scripts/deploy.mjs",
    "npm --prefix app run test:unit -- scripts/test-deploy.mjs", "npm --prefix app --script-shell=evil run test:unit",
    "python3 tests/test_a.py", "uv run python tests/test_a.py", "uv run --with left-pad pytest", "uv run pytest -p evil", "uv run pytest --basetemp=/Users", "uv run pytest scripts/deploy.py", "uv run --project ../x pytest", "node --test tests/a.test.ts", "make test", "uv", "npm"])
def test_everything_else_waits_for_the_code(cmd):
    assert not trial.own(cmd.split(), PACKAGE.get)


def test_pytest_is_only_a_command_of_the_project_if_the_project_uses_it():
    assert not trial.own(["uv", "run", "pytest"], {}.get) and not trial.own(["uv", "run", "pytest"], {"pyproject.toml": "[project]\nname = 'x'\n"}.get)


# ---- 1: tried before he is asked

def test_the_planned_checks_are_tried_on_the_untouched_project_before_he_is_asked(shop):
    r = planned(shop, plan(UNIT, OTHER))
    text = message(shop, r)
    assert r.state == "WAITING_GATE_1" and states(r)[-2:] == ["TRYING", "WAITING_GATE_1"] and asked(r) == 1 and r.s["version"] == 1
    assert "WHAT I TRIED BEFORE ASKING" in text and "2 of the 3 planned tests" in text and "after your yes" in text and "This is version" not in text
    assert "unit-suite: works today" in text and "empty-month: fails today, as it must" in text and "rows: waits for your yes" in text
    assert tried(r)["ran"] == {"empty-month": False, "unit-suite": True} and tried(r)["waits"] == ["rows"]
    assert "all good" in tried(r)["output"]["unit-suite"] and not shop.git("status", "--porcelain") and shop.calls() == ["claude:synth"]
    readable(r)


def test_a_check_that_cannot_work_is_repaired_before_he_is_asked(shop):
    """The check for the wording needs a build, and nobody builds."""
    r = planned(shop, plan(UNIT, WORDS), plan(UNIT))
    text = message(shop, r)
    assert r.state == "WAITING_GATE_1" and asked(r) == 1 and r.s["version"] == 2 and "check:words" not in text
    assert "I repaired the plan once" in text and LEFT_OUT in text and "WHAT IS DIFFERENT NOW" not in text
    [prompt] = prompts(shop, "revise")
    assert MISSING in prompt and "guardrails" in prompt and "\033" not in prompt and "The person has not answered" in prompt
    readable(r)
    gates.answer(f"/ml {r.id} approve {shop.code()}")
    assert (r.dir / "v2/gate1.json").exists() and set(json.loads((r.dir / "v2/gate1.json").read_text())["files"]) >= {"contract.json", "04_spec.md"}


def test_a_new_check_that_passes_already_is_repaired_too(shop):
    r = planned(shop, plan(UNIT, check("rows-again", "new", npm("test:unit", "tests/existing/test_rows.py")), tasks=[{**fake.PLAN["tasks"][0], "checks": ["empty-month", "rows-again"]}]), plan(UNIT))
    assert r.s["version"] == 2 and "rows-again: this new check already passes" in prompts(shop, "revise")[0] and "all good" in prompts(shop, "revise")[0]


def test_a_program_that_is_not_there_is_a_mistake_of_the_plan(shop, monkeypatch):
    there = trial.shutil.which
    monkeypatch.setattr(trial.shutil, "which", lambda name, *a, **k: None if name == "cargo" else there(name, *a, **k))
    r = planned(shop, plan(UNIT, check("rust", "regression", ["cargo", "test"])), plan(UNIT))
    assert r.s["version"] == 2 and "cargo is not installed" in prompts(shop, "revise")[0]


def test_after_four_repairs_he_is_told_and_the_broken_plan_cannot_be_approved(shop):
    bad = plan(UNIT, WORDS)
    r = planned(shop, bad, *[bad] * 4, plan(UNIT))
    text = message(shop, r)
    assert r.state == "WAITING_GATE_1" and len(prompts(shop, "revise")) == 4 and not asked(r) and r.s["version"] == 5
    assert "I repaired the plan 4 times" in text and MISSING in text and f"`/ml {r.id} repair the plan`" in text and "approve" not in text
    readable(r)
    code = shop.code()
    for words in (f"approve {code}", f"approve version 5 {code}", f"approve, except 2 A {code}"):
        assert "have not seen" in refused(r, words)
    assert not list(r.dir.glob("v*/gate1.json"))
    gates.REPLIES["WAITING_GATE_1"](r, "repair the plan", None, "model")            # tried again first: he may have mended the cause himself
    assert r.state == "TRYING"
    runs.drive(r)
    assert r.state == "WAITING_GATE_1" and asked(r) == 1 and r.s["version"] == 6 and len(prompts(shop, "revise")) == 5
    gates.answer(f"/ml {r.id} approve {code}")                                       # the code was not used up
    assert (r.dir / "v6/gate1.json").exists()


def test_a_plan_he_has_not_seen_can_be_changed_in_his_own_words(shop):
    bad = plan(UNIT, WORDS)
    r = planned(shop, bad, *[bad] * 4, plan(UNIT))
    gates.REPLIES["WAITING_GATE_1"](r, "leave the scan of the wording out", None, "model")
    runs.drive(r)
    assert asked(r) == 1 and "leave the scan of the wording out" in prompts(shop, "revise")[-1] and MISSING in prompts(shop, "revise")[-1]


def test_yes_to_a_question_about_a_plan_he_has_not_seen_is_an_answer(shop):
    """"yes" means "repair" only if the last message was about the repair."""
    bad = plan(UNIT, WORDS)
    r = planned(shop, bad, *[bad] * 4, {"plan": bad, "question": "May the wording go untested?"}, plan(UNIT))
    change = lambda words: (gates.REPLIES["WAITING_GATE_1"](r, words, None, "model"), runs.drive(r))
    change("leave the scan of the wording out")
    text = message(shop, r)
    assert "May the wording go untested?" in text and "repair the plan" not in text and "approve" not in text
    change("yes")
    assert "May the wording go untested?" in prompts(shop, "revise")[-1] and "THE PERSON'S ANSWER\nyes" in prompts(shop, "revise")[-1] and asked(r) == 1


def test_the_difference_is_against_the_version_he_has_seen(shop):
    r = planned(shop, plan(UNIT), {"plan": plan(UNIT, WORDS), "changed": ["The wording is tested too."]}, {"plan": plan(UNIT, OTHER), "changed": [LEFT_OUT]})
    gates.REPLIES["WAITING_GATE_1"](r, "test the wording too please", None, "model")
    runs.drive(r)
    text = message(shop, r)
    assert r.s["version"] == 3 and asked(r) == 2 and "This is version 3." in text and "WHAT IS DIFFERENT NOW" in text and "The wording is tested too." in text and LEFT_OUT in text
    assert "check:words" not in r.saved("v3/changes.diff") and "+" in r.saved("v3/changes.diff") and r.saved("v3/changes.diff").count("Changed as asked.") == 2


# ---- what has to run first

def test_a_preparation_waits_for_the_code_and_the_planner_says_what_waits_with_it(shop):
    """The database is started after his yes, so a test that needs it cannot be tried before. The planner sees why it failed."""
    r = planned(shop, plan(DATABASE, API, UNIT), {"plan": plan(DATABASE, API, UNIT), "changed": [], "meta": {"later": ["api-suite"]}})
    text = message(shop, r)
    [prompt] = prompts(shop, "revise")
    assert r.state == "WAITING_GATE_1" and asked(r) == 1 and not shop.database.exists()
    assert NO_DATABASE in prompt and "01-db-up" in prompt.split("could not be tried", 1)[1][:200]
    assert "01-db-up: waits for your yes" in text and "api-suite: waits for your yes, it needs one that waits" in text
    gates.answer(f"/ml {r.id} approve {shop.code()}")
    shop.until(r, "WAITING_GATE_2", "ESCALATED", "WAITING_GATE_1")
    assert r.state == "WAITING_GATE_2" and shop.database.exists()


def test_only_a_check_behind_a_preparation_may_be_put_off(shop):
    r = planned(shop, plan(UNIT, WORDS), {"plan": plan(UNIT, WORDS), "changed": [], "meta": {"later": ["guardrails"]}}, plan(UNIT))
    assert "guardrails cannot wait" in prompts(shop, "revise")[1] and r.s["version"] == 2 and asked(r) == 1


def test_a_repair_that_changes_nothing_is_no_repair(shop):
    same = {"plan": plan(UNIT, WORDS), "changed": [], "spec": fake.SPEC.strip()}
    r = planned(shop, plan(UNIT, WORDS), same, plan(UNIT))
    assert "changed nothing" in prompts(shop, "revise")[1] and r.s["version"] == 2


def test_a_missing_test_database_is_not_a_mistake_of_the_plan(shop):
    setting(shop, "scratch: [], needs: ['127.0.0.1:1']")
    r = planned(shop, plan(UNIT, WORDS))
    assert r.state == "ESCALATED" and not prompts(shop, "revise") and "127.0.0.1:1" in message(shop, r) and f"/ml {r.id} retry" in message(shop, r)
    readable(r)


def test_packages_are_installed_first_and_a_failure_there_is_not_repaired(shop):
    setting(shop, "scratch: [], install: [python3, scripts/nothing.py]")
    r = planned(shop, plan(UNIT))
    assert r.state == "ESCALATED" and not prompts(shop, "revise") and "nothing.py" in message(shop, r)
    readable(r)


def test_without_own_commands_nothing_runs_and_he_is_told(lab):
    r = lab.run(profile="quick")
    runs.drive(r)
    assert "none of the 3 planned tests" in message(lab, r).lower() and tried(r)["ran"] == {} and r.state == "WAITING_GATE_1"
    readable(r)


# ---- after his yes

def test_a_check_that_fails_after_his_yes_is_repaired_and_needs_a_new_yes(shop):
    bad = check("rows", "regression", ["python3", "tests/existing/nothing.py"])
    r = planned(shop, plan(UNIT, bad), plan(UNIT, OTHER))
    code = shop.code()
    gates.answer(f"/ml {r.id} approve {code}")
    shop.until(r, "WAITING_GATE_1", "ESCALATED")
    while r.s["version"] == 1:
        shop.until(r, "WAITING_GATE_1", "ESCALATED")
    text, prompt = message(shop, r), prompts(shop, "revise")[0]
    assert r.state == "WAITING_GATE_1" and r.s["version"] == 2 and asked(r) == 2 and "Nothing was built" in text and "work" not in " ".join(shop.calls())
    assert "nothing.py" in prompt and "No such file" in prompt                         # the real output, from the harness
    assert not (r.dir / "v2/gate1.json").exists() and "wrong" in refused(r, f"approve {code}")
    readable(r)


def test_the_planner_of_a_goal_sees_the_real_output_of_a_failed_step(lab, still):
    alone = [EXPORT, {**IMPORT, "depends_on": []}, {**GUIDE, "depends_on": ["import"]}]
    r = driven(lab, {**copy.deepcopy(GOAL), "tasks": alone}, work=["answer", BROKEN, BROKEN, BROKEN, "answer"])
    happened = re.search(r"WHAT HAS JUST HAPPENED\n(.*?)\nANSWERS OF THE PERSON", prompts(lab, "next")[1], re.S)[1]
    assert r.state == "WAITING_GATE_2" and "did not succeed" in happened and "Traceback" in happened and "read-empty" in happened


# ---- 2 and 3: what the planner is told

def test_a_long_output_keeps_its_end_and_no_colours():
    text = trial.tail("\033[32mfine\033[39m\n" + "x" * 9000 + f"\n{MISSING}\n")
    assert len(text) < 2600 and text.endswith(MISSING) and "\033" not in text


def test_the_planner_knows_the_order_of_checks_and_what_may_be_left_behind(shop):
    setting(shop, "scratch: [node_modules, dist]")
    planned(shop, plan(UNIT, WORDS), plan(UNIT))
    for prompt in (prompts(shop, "synth")[0], prompts(shop, "revise")[0]):
        assert "order of their names" in prompt and "01-db-up" in prompt and "node_modules, dist" in prompt and "own test, check and build commands" in prompt


def test_the_planner_of_later_steps_knows_it_too(lab, still):
    driven(lab)
    assert "order of their names" in prompts(lab, "next")[0]


def test_what_a_build_leaves_behind_is_only_fine_in_scratch(shop):
    built = plan(UNIT, check("02-build", "regression", npm("build")), WORDS)
    r = planned(shop, built, plan(UNIT))
    assert r.s["version"] == 2 and "web/dist" in prompts(shop, "revise")[0] and "left" in prompts(shop, "revise")[0]
    setting(shop, "scratch: [dist]")
    r = lab_again = planned(shop, built)
    assert r.s["version"] == 1 and tried(lab_again)["ran"] == {"02-build": True, "empty-month": False, "guardrails": True, "unit-suite": True}


# ---- 4: short answers

@pytest.mark.parametrize("words", ["repair", "Repair it", "yes, repair", "yes repair it!", "please repair the plan", "yes"])
def test_repair_means_repair_the_plan(shop, words):
    bad = check("rows", "regression", ["python3", "tests/existing/nothing.py"])
    r = planned(shop, plan(UNIT, bad), plan(UNIT, bad), plan(UNIT, bad), plan(UNIT, OTHER))
    r.to("WAITING_GATE_1", "rows: it already fails", repaired=2)
    build.back_to_gate_1(r, "rows: it already fails", "A test could not work.")
    gates.answer(f"/ml {r.id} {words}")
    assert "REVISING" in states(r)[-6:]
    shop.until(r, "WAITING_GATE_1", "ESCALATED")


def test_a_short_answer_never_builds_and_never_guesses(lab):
    r = lab.run(profile="quick")
    runs.drive(r)
    code = lab.code()
    for words in ("repair", f"build it {code}", f"yes {code}", "differently", "recommend", "hm"):
        assert "answer one of" in refused(r, words)
    assert gates.answer(f"/ml {r.id} stop it").startswith(f"{r.id} stop") and r.state == "ABORTED"


def test_a_different_choice_asks_for_no_code(lab):
    r = lab.run(profile="quick")
    runs.drive(r)
    text = message(lab, r)
    line = next(x for x in text.splitlines() if "approve, except" in x)
    assert "code" not in line and "6-digit code" in next(x for x in text.splitlines() if x.endswith("approve` and your 6-digit code"))
    said = gates.REPLIES["WAITING_GATE_1"](r, "approve, except 1 B", None, "model")
    assert r.state == "REVISING" and "code" not in "\n".join(said)


def test_a_run_from_before_this_change_goes_on(lab):
    """Older runs wait at a plan that the older program showed."""
    r = lab.run(profile="quick")
    runs.drive(r)
    old = {k: v for k, v in r.s.items() if k not in ("seen", "repaired", "changes", "made")}
    log = [json.loads(x) for x in (r.dir / "events.jsonl").read_text().splitlines() if x]
    for e in log:
        if e["kind"] == "state":
            e["put"] = {k: v for k, v in e["put"].items() if k in old}
    (r.dir / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in log))
    gates.answer(f"/ml {r.id} approve {lab.code()}")
    assert (r.dir / "v1/gate1.json").exists()


def test_the_status_says_what_it_does(lab):
    r = lab.run(profile="quick")
    r.to("TRYING")
    assert "trying the planned tests" in "\n".join(phone.status(r)) and "TRYING" not in runs.RESTING
