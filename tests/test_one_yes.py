"""One yes for the whole job: his code for the plan covers the merge, where he allowed it and everything passed."""
import pytest

from meta_loop import council, fake, gates, run as runs, ship
from test_start_and_end import built, heard, on_github_later, states
from test_shipping import APP, ASKS_FIRST, DONE, GATE_2, driver, github, message, say  # noqa: F401  (github is a fixture)

PASSED = {"statusCheckRollup": [APP("COMPLETED", "SUCCESS")]}


@pytest.fixture
def allowed(lab, github):
    settings(lab, "auto_merge: true")
    return github


def settings(lab, words):
    p = lab.paths["home"] / "projects.yaml"
    p.write_text(p.read_text().replace("logins: {}", f"logins: {{}}, {words}"))


def test_one_yes_goes_all_the_way_into_the_project(lab, allowed):
    on_github_later(lab, {"statusCheckRollup": [APP("IN_PROGRESS")]}, PASSED)
    r, said = built(lab)
    lab.until(r, *DONE)
    [pr] = allowed()
    assert r.state == "SHIPPED" and r.s["merged"] and pr["state"] == "MERGED" and pr["headRefOid"] == r.s["commit"], (r.s, (r.dir / "driver.log").read_text()[-2000:])
    texts = heard(r)
    assert "into the project without asking you again" in texts[0] and "into the project without asking you again" in said
    assert "WAITING_GATE_2" not in states(r)
    last = "\n".join(lab.said(r))
    assert all(x in last for x in ("done. It is now part of the project", "WHY I DID NOT ASK", "tests pass", "GREEN", "src/export.py", "Nothing went live", "To take it back")), last


@pytest.mark.parametrize("github_says, why", [
    ({"statusCheckRollup": [APP("COMPLETED", "FAILURE")]}, "Not every test"),
    ({"statusCheckRollup": [APP("COMPLETED", "SUCCESS"), APP("COMPLETED", "CANCELLED")]}, "Not every test"),
    ({"state": "CLOSED"}, "not open any more")])
def test_it_asks_when_github_is_not_all_green(lab, allowed, github_says, why):
    on_github_later(lab, github_says)
    r, _ = built(lab)
    assert r.state == "SHIPPED" and not r.s.get("merged") and why in message(lab, r) and "WHY I ASK FIRST" in message(lab, r), message(lab, r)
    assert "pr merge" not in (lab.root / "prs.json.log").read_text()


def test_a_review_in_doubt_still_asks_before_anything_leaves_the_mac(lab, allowed):
    lab.script(review=[ASKS_FIRST])
    r, _ = built(lab)
    assert r.state == "WAITING_GATE_2" and not allowed()
    on_github_later(lab, PASSED)
    say(lab, r, "draft", *DONE)
    assert r.state == "SHIPPED" and not r.s.get("merged")          # a yes to the draft is not a yes to the merge


def test_without_tests_on_github_only_onto_the_version_it_was_built_from(lab, allowed, monkeypatch):
    r = lab.run(profile="quick")
    runs.drive(r)
    lab.git("push", "-q", "origin", f"{lab.git('commit-tree', 'main^{tree}', '-p', 'main', '-m', 'somebody else')}:refs/heads/main")
    say(lab, r, "defaults", *GATE_2, *DONE)
    assert not r.s.get("merged") and "The project has changed since I began" in message(lab, r)


def test_without_tests_on_github_and_nothing_changed_it_merges(lab, allowed):
    r, _ = built(lab)
    assert r.s.get("merged"), message(lab, r)


def test_tests_that_should_have_started_and_did_not(lab, allowed):
    wf = lab.repo / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text("on: pull_request\n")
    lab.git("add", ".github"), lab.git("commit", "-q", "-m", "ci"), lab.git("push", "-q", "origin", "main")
    r, _ = built(lab)
    assert not r.s.get("merged") and "did not start" in message(lab, r)


def test_never_where_a_merge_goes_live(lab, github):
    settings(lab, "auto_merge: true, merge_deploys: the live chat bot")
    on_github_later(lab, PASSED)
    r, _ = built(lab)
    assert r.state == "SHIPPED" and not r.s.get("merged") and "into the project without asking" not in heard(r)[0]


def test_a_plan_that_did_not_say_so_is_not_covered(lab, github):
    """Approved before this existed. And a plan that was shown before the setting was switched on."""
    on_github_later(lab, PASSED)
    r = lab.run(profile="quick")
    runs.drive(r)
    settings(lab, "auto_merge: true")
    say(lab, r, "defaults", *GATE_2, *DONE)
    assert r.state == "SHIPPED" and not r.s.get("merged") and not r.s["auto_merge"]


def test_switching_it_off_during_the_run_counts(lab, allowed):
    on_github_later(lab, PASSED)
    r = lab.run(profile="quick")
    runs.drive(r)
    p = lab.paths["home"] / "projects.yaml"
    gates.REPLIES["WAITING_GATE_1"](r, "defaults", lab.code(), "model")
    p.write_text(p.read_text().replace("auto_merge: true", "auto_merge: false"))
    runs.drive(r)
    assert r.state == "SHIPPED" and not r.s.get("merged") and "not one of those" in message(lab, r)


def test_a_crash_before_the_merge_gives_one_merge(lab, allowed):
    on_github_later(lab, PASSED)
    r = lab.run(profile="quick")
    runs.drive(r)
    gates.REPLIES["WAITING_GATE_1"](r, "defaults", lab.code(), "model")
    assert driver(lab, r, "ship.wait_for_github = die") == -9 and r.state == "SHIPPING", r.s
    runs.drive(r)
    assert r.state == "SHIPPED" and r.s["merged"] and (lab.root / "prs.json.log").read_text().count("pr merge") == 1


@pytest.mark.parametrize("put, files", [({"heard": [1]}, ["src/export.py"]), ({"known": [{"file": "a", "reason": "x"}]}, ["src/export.py"]), ({}, ["docs/plan.md"])])
def test_what_he_has_decided_or_a_text_is_no_reason_to_ask_again(lab, allowed, put, files):
    """The owner asked for this.."""
    r, _ = built(lab)
    r.to(r.state, **put)
    assert not ship.why_not_merge(r, {"accepted": "", "blocking": []}, {"state": "OPEN", **PASSED}, files)
