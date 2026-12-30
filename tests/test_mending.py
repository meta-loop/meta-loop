"""A test on GitHub fails: the run repairs it by itself."""
import json

import pytest

from meta_loop import ship
from test_start_and_end import built, heard, on_github_later, prompts, states
from test_one_yes import PASSED, allowed, settings  # noqa: F401  (allowed is a fixture)
from test_shipping import APP, ASKS_FIRST, DONE, at_gate_2, github, message, say  # noqa: F401  (github is a fixture)

JOB = {"detailsUrl": "https://github.com/x/y/actions/runs/1/job/22", "workflowName": "ci"}
FAILED = {"statusCheckRollup": [{**APP("COMPLETED", "FAILURE"), **JOB, "startedAt": "2026-12-29T16:00:00Z"}]}
BETTER = {"statusCheckRollup": [{**APP("COMPLETED", "SUCCESS"), **JOB, "startedAt": "2026-12-29T18:00:00Z"}]}
LOG = "\n".join(f"app\tBrowser tests\t2026-12-29T17:32:11.8Z {x}" for x in (
    "  \u2713 1 docs/other.py passes", "  1) tests/test_screen.py:4 shows an empty month", "    Error: leftover text on the page", "    at /home/runner/work/y/y/tests/test_screen.py:4:2", "    at /home/runner/work/y/y/tests/existing/test_rows.py:1", "##[error]Process completed with exit code 1."))
EDIT = {"files": {"src/export.py": "# mended\ndef write_csv(rows):\n    return \"date,amount\\n\" + \"\".join(f\"{d},{a}\\n\" for d, a in rows)\n", "tests/test_screen.py": "# only this point changed\n"}}


@pytest.fixture
def screen(lab):
    """A test that runs only on GitHub. The plan does not list it."""
    (lab.repo / "tests" / "test_screen.py").write_text("# looks at a page\n")
    lab.git("add", "."), lab.git("commit", "-qm", "a test of a page")
    lab.script(work=["answer", "answer", EDIT])


def failing(lab, *drafts):
    (lab.root / "prs.json.failed").write_text(LOG)
    on_github_later(lab, *drafts)


def test_a_failed_test_on_github_is_repaired_and_then_merged(lab, screen, allowed):
    failing(lab, FAILED, FAILED, BETTER)
    r, _ = built(lab)
    lab.until(r, *DONE)
    assert r.state == "SHIPPED" and r.s.get("merged"), (r.s, (r.dir / "driver.log").read_text()[-2000:])
    [pr] = allowed()
    assert pr["headRefOid"] == r.s["commit"] and r.s["mended"] == 1 and r.s["opened"] == ["tests/test_screen.py"]        # not the protected one, not the one that passed
    task = prompts(lab, "work")[-1]
    assert "leftover text on the page" in task and "docs/other.py" not in task
    assert "leftover text on the page" in prompts(lab, "review")[-1]
    texts = "\n".join(heard(r))
    assert "I am repairing it by myself" in texts and "repaired that by myself" in message(lab, r) and "WAITING_GATE_2" not in states(r)


def test_one_retry_repairs_and_merges(lab, screen, allowed):
    """His yes to the merge, then a red test, then retry: the same commit is not tried again, and the repaired one needs no other yes."""
    lab.script(review=[ASKS_FIRST, "answer"], work=["answer", "answer", EDIT])
    r = at_gate_2(lab)
    say(lab, r, "draft", *DONE)
    [pr] = allowed()
    (lab.root / "prs.json").write_text(json.dumps([{**pr, "later": [{**FAILED, "mergeStateStatus": "BLOCKED"}]}]))
    say(lab, r, "merge", *DONE, carrier="direct")               # nobody can read the log: he is asked, as before
    assert r.state == "ESCALATED" and allowed()[0]["isDraft"], r.s
    (lab.root / "prs.json.failed").write_text(LOG)
    [pr] = allowed()
    (lab.root / "prs.json").write_text(json.dumps([{**pr, "drafts": [FAILED, {**BETTER, "mergeStateStatus": "CLEAN"}]}]))
    text = say(lab, r, "retry", *DONE, carrier="direct")
    assert "without asking you again" in text
    assert states(r).count("SHIPPING") >= 3 and r.s["mended"] == 1


def test_after_four_repairs_he_is_asked(lab, screen, allowed):
    lab.script(work=["answer", "answer", *({"files": {"tests/test_screen.py": f"# {n}\n"}} for n in range(9))])
    failing(lab, *[FAILED] * 30)
    r, _ = built(lab)
    lab.until(r, *DONE, seconds=120)
    assert r.state == "SHIPPED" and not r.s.get("merged") and r.s["mended"] == ship.MENDS and "repaired it 4 times" in message(lab, r)


def test_only_the_newest_result_of_a_check_counts():
    old, new = FAILED["statusCheckRollup"][0], BETTER["statusCheckRollup"][0]
    other = {**old, "workflowName": "nightly"}
    assert ship.newest([new, old]) == [new] and ship.failures(ship.newest([old, new, other])) == [other]


def test_a_merge_waits_for_the_new_run_and_not_for_the_old_failure(monkeypatch):
    monkeypatch.setenv("META_LOOP_MAX_WAIT", "0")
    old, new = FAILED["statusCheckRollup"][0], BETTER["statusCheckRollup"][0]
    runs = {**new, "status": "IN_PROGRESS", "conclusion": ""}
    looks = iter([[old], [old], [old, runs], [old, runs], [old, new]])
    assert ship.wait_for_github(lambda: {"state": "OPEN", "mergeStateStatus": "CLEAN", "statusCheckRollup": next(looks)}) == []
    assert ship.wait_for_github(lambda: {"state": "OPEN", "mergeStateStatus": "BLOCKED", "statusCheckRollup": [old]}) == [old]
