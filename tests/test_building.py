"""Compiling, baseline, the harness loop, escalation, guidance, audit. The harness and Git are real; the workers really edit."""
import copy
import json
import os
import re
import signal
import subprocess
import time

import pytest

from meta_loop import cli, council, fake, gates, run as runs  # noqa: F401  (cli registers every step)


REST = ("WAITING_GATE_2", "ESCALATED", "WAITING_GATE_1", "PLANNED", *(() if "VERIFYING" in runs.STEPS else ("VERIFYING",)))


def done(r):
    """Built, landed and audited. What the review says comes later."""
    return r.s.get("audited") and r.state in ("VERIFYING", "WAITING_GATE_2")


def built(lab, plan=None, wait=REST, repaired=0, **kw):
    """A quick run with an approved plan, driven until it rests or is ready for review. repaired: so often the plan was repaired already, and after two he is asked."""
    if plan:
        lab.script(synth=[{"plan": plan}])
    r = lab.run(profile="quick", **kw)
    runs.drive(r)
    assert r.state == "WAITING_GATE_1", r.s
    if repaired:
        r.to(r.state, repaired=repaired)
    approve(lab, r)
    return lab.until(r, *wait) if wait else r


def approve(lab, r):
    gates.answer(f"ml {r.id} defaults {lab.code()}")
    give_up = time.time() + 20
    while r.state == "WAITING_GATE_1" and "Accepted" in str(lab.said(r)) and time.time() < give_up:
        time.sleep(0.02)


def works(lab):
    return [c for c in lab.calls() if c.endswith(":work")]


def head(lab, r):
    return lab.git("rev-parse", f"meta/{r.id}")


def test_the_plan_is_built_landed_and_audited_by_the_real_harness(lab):
    base = lab.git("rev-parse", "main")
    r = built(lab)
    assert done(r), (r.s, (r.dir / "driver.log").read_text()[-2000:])
    assert works(lab) == ["claude:work", "claude:work"]
    assert r.s["audited"] == head(lab, r) != base == lab.git("rev-parse", "main")
    assert lab.git("show", f"meta/{r.id}:tests/test_empty_month.py").startswith("import sys")
    baseline = json.loads(r.saved("v1/baseline.json"))
    assert baseline["holds"] == ["existing-suite"] and len(baseline["fails"]) == 2
    assert lab.git("status", "--porcelain") == ""
    assert council.taken(r)["claude"] == {"requests": 3, "tokens": 3300}         # the plan and two tasks


def test_plan_only_ends_after_the_baseline(lab):
    r = built(lab, plan_only=True)
    assert r.state == "PLANNED" and not works(lab)


@pytest.mark.parametrize("kind, cmd, says", [
    ("new", ["python3", "tests/existing/test_rows.py"], "already passes"),
    ("regression", ["python3", "tests/nope.py"], "already fails")])
def test_a_worthless_check_goes_back_to_gate_1_by_name_and_reaches_no_worker(lab, kind, cmd, says):
    plan = copy.deepcopy(fake.PLAN)
    plan["checks"][0 if kind == "new" else 2]["cmd"] = cmd
    r = built(lab, plan, repaired=2)
    text = "\n".join(lab.said(r))
    assert r.state == "WAITING_GATE_1" and says in text and ("empty-month" if kind == "new" else "existing-suite") in text
    assert not works(lab)


def test_a_check_that_litters_or_lacks_its_program_goes_back_to_gate_1(lab):
    (lab.repo / "tests/existing/litter.py").write_text("open('left.txt','w').write('x')\n")
    lab.git("add", "."), lab.git("commit", "-qm", "litter")
    plan = copy.deepcopy(fake.PLAN)
    plan["checks"][2]["cmd"] = ["python3", "tests/existing/litter.py"]
    r = built(lab, plan, repaired=2)
    assert r.state == "WAITING_GATE_1" and "left.txt" in "\n".join(lab.said(r)) and not works(lab)
    p = lab.paths["home"] / "council.yaml"
    p.write_text(p.read_text().replace("allowed_programs: [", "allowed_programs: [nosuchprogram, "))
    plan["checks"][2]["cmd"] = ["nosuchprogram"]
    lab.script(synth=[{"plan": plan}])
    r = lab.run(profile="quick")
    runs.drive(r)                               # noticed before he is asked, and nobody could repair it
    assert r.state == "WAITING_GATE_1" and "nosuchprogram" in "\n".join(lab.said(r)) and "may I build this" not in "\n".join(lab.said(r)) and not works(lab)


def test_a_file_changed_between_approval_and_compiling_voids_the_approval(lab, monkeypatch):
    monkeypatch.setattr(runs, "start", lambda run: 0)
    r = built(lab, wait=None)
    p = r.version / "contract.json"
    p.write_text(p.read_text().replace("tests/test_empty_month.py", "tests/evil.py"))
    runs.drive(r)
    assert r.state == "WAITING_GATE_1" and "contract.json" in "\n".join(lab.said(r)) and not works(lab)


NOTHING = {"files": {}}


def test_an_escalation_is_sent_once_and_guidance_reaches_the_next_worker(lab):
    lab.script(work=[*[NOTHING] * 6, "answer"])
    r = built(lab)
    assert r.state == "ESCALATED" and r.s["question"]["kind"] == "harness", r.s
    text = "\n".join(lab.said(r))
    assert "export" in text and "3 tries" in text and f"ml {r.id} guidance" in text and "$" not in text
    runs.tick(), runs.tick()
    for _ in range(100):
        if lab.sent(r):
            break
        time.sleep(0.05)
    time.sleep(0.5)
    assert sum("I am stuck and need" in m for m in lab.sent(r)) == 1 and sum("harder than expected" in m for m in lab.sent(r)) == 1
    with pytest.raises(gates.Question, match="code"):
        gates.answer(f"ml {r.id} guidance use the header constant")
    gates.answer(f"ml {r.id} guidance use the header constant {lab.code()}")
    lab.until(r, *REST)
    assert done(r)
    prompts = [p.read_text() for p in sorted((lab.fake / "prompts").glob("*work.txt"))]
    assert "use the header constant" in prompts[6] and "use the header constant" not in prompts[5]


@pytest.mark.parametrize("word", ["retry", "more"])
def test_retry_and_more_continue_the_run(lab, word):
    lab.script(work=[*[NOTHING] * 6, "answer"])
    r = built(lab)
    assert r.state == "ESCALATED"
    gates.answer(f"ml {r.id} {word} {lab.code()}")
    lab.until(r, *REST)
    assert done(r)


def test_a_rate_limited_worker_is_replaced_by_the_next_company(lab):
    lab.script(claude_work=["rate_limit"])
    r = built(lab)
    assert done(r) and set(works(lab)) == {"codex:work"}
    assert {e["provider"] for e in council.sessions(r)} == {"claude", "codex"}


def test_building_stops_at_twice_the_token_limit_and_a_yes_adds_a_quarter(lab):
    p = lab.paths["home"] / "council.yaml"
    p.write_text(re.sub(r"(quick:.*?max_tokens: )5000000", r"\g<1>500", p.read_text()))
    r = built(lab)
    assert r.state == "ESCALATED" and "tokens for building" in r.s["why"] and len(works(lab)) == 1
    gates.answer(f"ml {r.id} retry {lab.code()}")
    lab.until(r, *REST)
    assert done(r) and len(works(lab)) == 2


def test_killed_in_the_middle_of_a_build_tick_finishes_it(lab):
    lab.script(work=[{"wait": 3}, "answer"])
    r = built(lab, wait=None)
    give_up = time.time() + 30
    while "claude:work" not in lab.calls("start"):
        assert time.time() < give_up, (r.s, (r.dir / "driver.log").read_text())
        time.sleep(0.05)
    pid = int((r.dir / "driver.pid").read_text())
    os.kill(pid, signal.SIGKILL)
    while runs.is_live(r):
        time.sleep(0.02)
    assert runs.tick() == [r.id]
    lab.until(r, *REST)
    assert done(r)
    assert len(works(lab)) == 2                 # the session outlived its driver and was not paid for twice
    assert council.taken(r)["claude"]["requests"] == 3             # the plan and two tasks


def test_abort_in_the_middle_of_a_build_ends_the_worker(lab):
    lab.script(work=["hang"])
    r = built(lab, wait=None)
    give_up = time.time() + 30
    while "claude:work" not in lab.calls("start"):
        assert time.time() < give_up
        time.sleep(0.05)
    worker = json.loads([x for x in (lab.fake / "calls.log").read_text().splitlines() if ":work" in x][-1])["pid"]
    gates.answer(f"ml {r.id} abort")
    lab.until(r, "ABORTED")
    give_up = time.time() + 10                  # a dead process stays listed until the system collects it
    while subprocess.run(["ps", "-p", str(worker)], capture_output=True).returncode == 0:
        assert time.time() < give_up
        time.sleep(0.1)


def test_two_runs_in_one_repository_do_not_disturb_each_other(lab):
    a, b = (lab.run(profile="quick") for _ in range(2))
    for r in (a, b):
        runs.drive(r)
        gates.answer(f"ml {r.id} defaults {lab.code()}")
    for r in (a, b):
        lab.until(r, *REST, seconds=50)
        assert done(r), (r.s, (r.dir / "driver.log").read_text()[-2000:])
        assert lab.git("show", f"meta/{r.id}:src/importer.py") == fake.EDITS["importer"]["src/importer.py"].strip()
    assert a.s["audited"] != b.s["audited"]
