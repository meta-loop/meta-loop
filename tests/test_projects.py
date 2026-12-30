"""a run in another folder (7), Node projects (1), who counts as uninvolved (2)."""
import copy
import json
import re
import shutil
import socket
import subprocess

import pytest

from meta_loop import build as building, cli, compiler, council, fake, gates, run as runs, ship
from test_shipping import DONE, FINDING, GATE_2, message, say

ALLOWED = ["python3", "npm", "node"]


def project(lab, extra):
    p = lab.paths["home"] / "projects.yaml"
    p.write_text(p.read_text().replace("scratch: [], logins: {}", extra + ", logins: {}"))


def heard(r):
    return [t for e in r.log.read() if e["kind"] == "state" for t in e["say"]]


def planned(lab, r):
    runs.drive(r)
    assert r.state == "WAITING_GATE_1", (r.s, heard(r))
    return r


# ---- 7: another folder

def test_a_run_in_another_folder_says_so_and_leaves_the_projects_own_settings_alone(lab, capsys):
    project(lab, "scratch: [], install: [npm, ci], merge_deploys: the live chat bot, deploy: [python3, deploy.py]")
    toy = lab.root / "toy"
    shutil.copytree(lab.repo, toy)
    r = planned(lab, lab.run(profile="quick", repo=str(toy)))
    say(lab, r, "defaults", *GATE_2)
    assert r.state == "WAITING_GATE_2", r.s
    say(lab, r, "merge", *DONE, carrier="keyboard")
    assert r.state == "SHIPPED" and r.s["merged"], r.s
    texts = ["\n".join(e["say"]) for e in r.log.read() if e["kind"] == "state" and e["say"]]
    assert len(texts) >= 4 and all(t.startswith(f"{r.id} toy: ") and f"Folder: {toy}, with the quota of project-a" in t for t in texts), texts
    assert "chat bot" not in "\n".join(texts) and "npm ci" not in "\n".join(texts)
    with pytest.raises(gates.Question, match="not the folder of project-a"):
        gates.answer(f"ml {r.id} deploy {lab.code()}", "keyboard")
    cli.main(["status", r.id])
    out = capsys.readouterr().out
    assert out.startswith(f"{r.id} toy: is done") and f"Folder: {toy}, with the quota of project-a" in out and "SHIPPED" in out


def test_a_run_in_the_projects_own_folder_keeps_the_short_name(lab):
    r = lab.run()
    assert runs.label(r) == "project-a" and runs.settings(r)["scratch"] == []


# ---- 1: Node projects

PLAN = {"goal": "greet can shout", "protected": ["tests/old.mjs"],
        "checks": [{"id": "old", "behavior": "greeting works", "kind": "regression", "cmd": ["node", "tests/old.mjs"], "timeout_sec": 60},
                   {"id": "shout", "behavior": "shouting works", "kind": "new", "cmd": ["node", "tests/shout.mjs"], "timeout_sec": 60}],
        "tasks": [{"id": "shout", "brief": "Add src/shout.mjs and its test.", "owns": ["src/shout.mjs", "tests/shout.mjs"], "depends_on": [], "checks": ["shout"]}]}
TEST = 'import { hi } from "greet";\nif (hi() !== "hi") process.exit(1);\n'


def node_project(lab):
    """A project that needs its packages. The package lies in the repository, so npm needs no network."""
    files = {"package.json": json.dumps({"name": "toy", "version": "1.0.0", "private": True, "engines": {"node": ">=18.1"}, "dependencies": {"greet": "file:greet"}}),
             "greet/package.json": json.dumps({"name": "greet", "version": "1.0.0", "type": "module", "main": "index.js"}),
             "greet/index.js": 'export const hi = () => "hi";\n', "tests/old.mjs": TEST}
    for name, text in files.items():
        (lab.repo / name).parent.mkdir(parents=True, exist_ok=True)
        (lab.repo / name).write_text(text)
    subprocess.run(["npm", "install", "--package-lock-only", "--offline", "--no-audit", "--no-fund"], cwd=lab.repo, check=True, capture_output=True)
    lab.git("add", "."), lab.git("commit", "-qm", "node")
    lab.script(synth=[{"plan": PLAN}], work=[{"files": {"src/shout.mjs": 'export const shout = "HI";\n', "node_modules/left.js": "x",
                                                        "tests/shout.mjs": TEST + 'import { shout } from "../src/shout.mjs";\nif (shout !== "HI") process.exit(1);\n'}}])


def test_without_its_packages_a_node_project_never_reaches_a_worker(lab):
    node_project(lab)
    project(lab, "scratch: [node_modules]")
    r = planned(lab, lab.run(profile="quick"))
    r.to(r.state, repaired=2)                   # he is asked, because two repairs did not help
    say(lab, r, "defaults", *GATE_2)
    assert r.state == "WAITING_GATE_1" and "old" in message(lab, r) and "already fails" in message(lab, r)
    assert not [c for c in lab.calls() if c.endswith(":work")]


def test_the_install_step_runs_first_in_every_clone_and_the_worker_is_told(lab):
    node_project(lab)
    project(lab, "scratch: [node_modules], install: [npm, ci]")
    r = planned(lab, lab.run(profile="quick"))
    assert "00-install (must keep passing): npm ci" in message(lab, r)
    assert "npm ci" in next((lab.fake / "prompts").glob("*synth.txt")).read_text()      # or the planner adds its own
    say(lab, r, "defaults", *GATE_2)
    assert r.state == "WAITING_GATE_2", (r.s, message(lab, r))
    brief = next((lab.fake / "prompts").glob("*work.txt")).read_text()
    assert "First run `npm ci`" in brief
    assert sorted(ship.changed_files(r, r.s["commit"])) == ["src/shout.mjs", "tests/shout.mjs"]
    say(lab, r, "merge", *DONE, carrier="keyboard")
    assert r.state == "SHIPPED" and r.s["merged"], r.s


def test_the_install_step_is_compiled_by_code_and_its_name_is_reserved():
    profile = {"budget": {"max_cost": 1, "max_tokens": 1}, "limits": {"max_cost": 1, "max_seconds": 1}}
    build = lambda plan, install: compiler.compile_plan(plan, "# Spec\n", project="p", run_id="abcd", profile=profile, scratch=[], allowed=ALLOWED, install=install)
    c, plain = build(PLAN, ["npm", "ci"]), build(PLAN, None)
    assert c["assertions"][0]["cmd"] == ["npm", "ci"] and c["invariants"] == ["00-install", "old"] and min(a["id"] for a in c["assertions"]) == "00-install"
    assert "00-install" not in json.dumps(plain) and "First run" not in json.dumps(plain)
    [repair] = building.repairs(1, c, ["src/shout.mjs"], [{**FINDING, "check_id": "shout"}], "")
    assert repair["brief"].startswith("First run `npm ci`") and len(repair["brief"]) <= 8000
    assert not building.repairs(1, plain, ["src/shout.mjs"], [FINDING], "")[0]["brief"].startswith("First run")
    taken = copy.deepcopy(PLAN)
    taken["checks"][0]["id"] = "00-install"
    with pytest.raises(compiler.Refused, match="00-install"):
        build(taken, ["npm", "ci"])


def test_a_wrong_install_line_stops_before_a_model_is_asked(lab):
    project(lab, "scratch: [], install: npm ci")
    with pytest.raises(runs.HarnessError, match="install"):
        lab.run()
    assert not lab.calls("start")


def test_doctor_checks_node_and_what_the_tests_need(lab, capsys):
    node_project(lab)
    door = socket.create_server(("127.0.0.1", 0))
    port = door.getsockname()[1]
    project(lab, f"scratch: [], install: [npm, ci], needs: ['127.0.0.1:{port}']")
    doctor = lambda: (cli.main(["doctor", "--project", "project-a"]), [x for x in capsys.readouterr().out.splitlines() if "project-a" in x])[1]
    lines = "\n".join(doctor())
    assert re.search(r"ok +project-a node: .*18\.1", lines) and re.search(rf"ok +project-a needs 127.0.0.1:{port}", lines), lines
    door.close()
    p = lab.repo / "package.json"
    p.write_text(p.read_text().replace(">=18.1", ">=99.2"))
    lab.git("commit", "-qam", "newer node")
    lines = "\n".join(doctor())
    assert re.search(r"PROBLEM +project-a node: .*99\.2", lines) and re.search(rf"PROBLEM +project-a needs 127.0.0.1:{port}", lines), lines


def test_the_example_project_file_installs_packages_and_finds_the_right_node():
    known = runs.load_yaml((runs.ROOT / "config" / "projects.yaml").read_text())
    assert known["path"].index("/opt/homebrew/bin") < known["path"].index("~/.local/bin")
    for name in known["projects"]:
        p = known["projects"][name]
        assert not compiler.command_problems(p["install"], ALLOWED) and "ci" in p["install"] and "node_modules" in p["scratch"]


# ---- 2: who counts as uninvolved

def test_the_levels_of_a_reviewer(lab, monkeypatch):
    r = lab.run()
    built = lambda *names: monkeypatch.setattr(council, "sessions", lambda run, part="*": [{"provider": n, "usage": {}, "blob": ""} for n in names])
    levels = lambda: [(m, level) for m, _, level in council.reviewers(r)]
    built("claude")
    r.to(r.state, planners=["antigravity"])
    assert levels()[:3] == [("codex", council.UNINVOLVED), ("grok", council.UNINVOLVED), ("antigravity", council.PLANNED)]
    r.to(r.state, planners=["codex", "antigravity"])           # one wrote the plan, the other revised it
    assert levels()[:3] == [("grok", council.UNINVOLVED), ("codex", council.PLANNED), ("antigravity", council.PLANNED)]
    assert all(level not in (council.UNINVOLVED, council.PLANNED) for _, level in levels()[3:])


def test_the_delivery_says_when_the_reviewer_also_wrote_the_plan(lab):
    lab.script(claude_synth=["crash"], antigravity_review=["crash"], grok_review=["crash"])
    r = planned(lab, lab.run(profile="quick"))
    assert r.s["planners"] == ["codex"]
    say(lab, r, "defaults", *GATE_2)
    text = message(lab, r)
    assert r.state == "WAITING_GATE_2" and "Reviewed by codex" in text and "also wrote the plan" in text and "uninvolved" not in text, text
    assert "WEAKER" not in text and "also wrote the plan" in (r.dir / "05_delivery_packet.md").read_text()


def test_an_uninvolved_reviewer_is_called_that(lab):
    r = planned(lab, lab.run(profile="quick"))
    say(lab, r, "defaults", *GATE_2)
    assert r.s["planners"] == ["claude"] and "Reviewed by codex, uninvolved" in message(lab, r)


def test_a_revision_by_another_company_makes_it_a_planner_too(lab):
    lab.script(claude_revise=["crash"])
    r = planned(lab, lab.run(profile="quick"))
    say(lab, r, "please also cover february", "WAITING_GATE_1")
    lab.until(r, "WAITING_GATE_1")
    assert r.s["version"] == 2 and r.s["planners"] == ["claude", "codex"], r.s
