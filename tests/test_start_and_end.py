"""the idea check before the council (3), and the draft pull request that needs no second code (5)."""
import json

import pytest

from meta_loop import council, fake, gates, run as runs, ship
from test_shipping import APP, ASKS_FIRST, DONE, GATE_2, driver, github, message, say  # noqa: F401  (github is a fixture)


def heard(r):
    return [t for e in r.log.read() if e["kind"] == "state" for t in e["say"]]


def states(r):
    return [e["to"] for e in r.log.read() if e["kind"] == "state"]


def prompts(lab, what):
    return [p.read_text() for p in sorted((lab.fake / "prompts").glob(f"*{what}.txt"))]


# ---- 3: the idea check

def idea(lab, **kw):
    r = lab.run(**kw)
    runs.drive(r)
    assert r.state == "WAITING_IDEA" and not runs.is_live(r), r.s
    return r


def test_the_idea_is_shown_before_the_council_and_ok_needs_no_code(lab):
    r = idea(lab, brief="Export the header row for an empty month, for the bookkeeper")
    text = message(lab, r)
    assert lab.calls() == ["claude:frame"] and len(text) < 3500
    assert "An empty month exports a file with the header row." in text and f"ml {r.id} ok" in text and "<code>" not in text
    said = gates.answer(f"ml {r.id} ok")
    assert "Nothing is built" in said
    lab.until(r, "WAITING_GATE_1", "ESCALATED")
    assert r.state == "WAITING_GATE_1", r.s
    assert sorted(lab.calls()) == ["antigravity:council", "claude:frame", "claude:synth", "codex:council", "grok:council"]
    for prompt in [*prompts(lab, "council"), *prompts(lab, "synth")]:       # the polished idea and the owner's own words
        assert "An empty month exports a file with the header row." in prompt and "for the bookkeeper" in prompt


def test_a_correction_makes_a_new_version_and_reaches_the_council_word_by_word(lab):
    r = idea(lab)
    lab.script(frame=[{"idea": fake.IDEA.replace("An empty month exports a file with the header row.", "The second version.")}])
    gates.answer(f"ml {r.id} please stop at 250000")           # no code: these six digits belong to the text
    lab.until(r, "WAITING_IDEA", "ESCALATED")
    assert r.state == "WAITING_IDEA" and "The second version." in message(lab, r) and "version 2" in message(lab, r)
    again = prompts(lab, "frame")[-1]
    assert "please stop at 250000" in again and "An empty month exports a file with the header row." in again
    runs.drive(lab.confirm(r))
    assert r.state == "WAITING_GATE_1" and all("please stop at 250000" in p and "The second version." in p for p in prompts(lab, "council"))
    assert "please stop at 250000" in prompts(lab, "synth")[-1]


def test_after_five_corrections_it_asks_for_a_new_brief(lab):
    r = idea(lab)
    r.to(r.state, corrections=[f"change {n} please" for n in range(5)])
    with pytest.raises(gates.Question, match="new brief"):
        gates.answer(f"ml {r.id} and one more change")
    assert lab.calls() == ["claude:frame"]
    assert "Several AIs" in gates.answer(f"ml {r.id} ok")


def test_ok_counts_only_for_the_idea(lab):
    r = idea(lab)
    for unclear in ("yes", "defaults", ""):
        with pytest.raises(gates.Question, match="ok"):
            gates.answer(f"ml {r.id} {unclear}")
    code = lab.code()
    assert "Several AIs" in gates.answer(f"ml {r.id} OK {code}")
    lab.until(r, "WAITING_GATE_1", "ESCALATED")
    for words in ("ok", f"ok {code}"):
        with pytest.raises(gates.Question):
            gates.answer(f"ml {r.id} {words}")
    assert r.state == "WAITING_GATE_1" and not [c for c in lab.calls() if c.endswith("work")]
    assert "you said yes" in gates.answer(f"ml {r.id} defaults {code}")          # the ok did not use the code up


def test_the_program_says_who_leads_and_the_owner_can_choose(lab):
    """Found with the first real idea from the phone: a model promised "Claude will lead", and nothing made that true."""
    r = idea(lab)
    asked = message(lab, r)
    assert "Claude leads" in asked and "Codex, Grok and Gemini each answer separately" in asked and "Nothing is looked up on the internet" in asked
    assert f"/ml {r.id} ok, codex leads" in asked
    for nobody in ("grok", "owner"):                     # grok is not in the list of those that may lead
        with pytest.raises(gates.Question, match="Claude"):
            gates.answer(f"/ml {r.id} ok, {nobody} leads")
    assert r.state == "WAITING_IDEA"
    assert "Codex leads" in gates.answer(f"/ml {r.id} OK, Codex leads.")
    lab.until(r, "WAITING_GATE_1", "ESCALATED")
    assert r.state == "WAITING_GATE_1" and r.s["planners"] == ["codex"], r.s
    assert sorted(lab.calls()) == ["antigravity:council", "claude:council", "claude:frame", "codex:synth", "grok:council"]


@pytest.mark.parametrize("how, advice, not_this", [("rate_limit", "wait an hour", "not their quota"), ("crash", "not their quota", "wait an hour")])
def test_the_advice_fits_the_reason_why_an_ai_is_missing(lab, how, advice, not_this):
    lab.script(**{f"{m}:council": [how] for m in ("codex", "grok", "antigravity")})
    r = idea(lab)
    gates.answer(f"/ml {r.id} ok")
    lab.until(r, "ESCALATED", "WAITING_GATE_1")
    assert r.state == "ESCALATED" and advice in message(lab, r) and not_this not in message(lab, r), message(lab, r)


def test_a_member_gets_the_switches_of_the_settings(lab):
    known = lab.paths["home"] / "council.yaml"
    known.write_text(known.read_text().replace("  grok:\n", "  grok:\n    set: {GROK_CLAUDE_MCPS_ENABLED: 'false'}\n"))
    r = idea(lab)
    gates.answer(f"/ml {r.id} ok")
    lab.until(r, "WAITING_GATE_1", "ESCALATED")
    given = {x["who"]: x.get("switch") for x in map(json.loads, (lab.fake / "calls.log").read_text().splitlines()) if x["event"] == "start"}
    assert given["grok:council"] == "false" and given["codex:council"] is None


def test_an_idea_that_is_too_long_is_asked_for_again(lab):
    lab.script(frame=[{"idea": "x" * 1501}, "answer"])
    r = idea(lab)
    assert "1,500" in prompts(lab, "frame")[-1] and "An empty month" in message(lab, r)


def test_quick_has_no_idea_check(lab):
    r = lab.run(profile="quick")
    runs.drive(r)
    assert states(r) == ["INIT", "SYNTHESIZING", "TRYING", "WAITING_GATE_1"]


# ---- 5: the draft pull request

def built(lab, **kw):
    r = lab.run(profile="quick", **kw)
    runs.drive(r)
    said = say(lab, r, "defaults", *GATE_2, *DONE)
    return r, said


def on_github_later(lab, *drafts):
    (lab.root / "prs.json.drafts").write_text(json.dumps(drafts))


def test_a_green_uninvolved_review_opens_a_draft_without_asking(lab, github):
    on_github_later(lab, {"statusCheckRollup": []}, {"statusCheckRollup": [APP("IN_PROGRESS")]}, {"statusCheckRollup": [APP("COMPLETED", "SUCCESS")]})
    r, said = built(lab)
    assert r.state == "SHIPPED", (r.s, (r.dir / "driver.log").read_text()[-2000:])
    [pr] = github()
    assert pr["isDraft"] and pr["headRefOid"] == r.s["commit"] and not pr["drafts"] and not r.s.get("merged")
    assert "without asking" in "\n".join(heard(r)[:1]) and "draft pull request" in said
    after = heard(r)[2:]                        # after the plan and its acceptance: one message
    assert len(after) == 1 and all(x in after[0] for x in (pr["url"], "GREEN", "app: passed", "uninvolved", "src/export.py", f"meta-loop merge {r.id}")), after
    assert "WAITING_GATE_2" not in states(r)
    with pytest.raises(gates.Question, match="never passes through a model"):
        gates.answer(f"ml {r.id} merge {lab.code()}")
    say(lab, r, "merge", *DONE, carrier="keyboard")
    assert r.s["merged"] and github()[0]["state"] == "MERGED"


KEY = "sk-" + "a1B2" * 6


@pytest.mark.parametrize("script, why", [
    (dict(claude_synth=["crash"], antigravity_review=["crash"], grok_review=["crash"]), "had a part in it"),
    (dict(review=[ASKS_FIRST]), "everything you asked for"),
    (dict(work=[{"files": {**fake.EDITS["export"], "src/export.py": fake.EDITS["export"]["src/export.py"] + f"# {KEY}\n"}}, "answer"]), "secret key"),
])
def test_otherwise_it_asks_first_and_says_why(lab, github, script, why):
    lab.script(**script)
    r, _ = built(lab)
    text = message(lab, r)
    assert r.state == "WAITING_GATE_2" and why in text and f"/ml {r.id} draft" in text, (r.s, text)
    assert not github() and KEY not in text and not lab.git("ls-remote", "origin", f"refs/heads/meta/{r.id}")


def test_an_approval_that_did_not_mention_it_does_not_cover_it(lab, github):
    r = lab.run(profile="quick")
    runs.drive(r)
    gates.REPLIES["WAITING_GATE_1"](r, "defaults", lab.code(), "model")
    r.to(r.state, auto_pr=False)
    runs.drive(r)
    assert r.state == "WAITING_GATE_2" and "did not cover" in message(lab, r) and not github()


def test_a_warning_does_not_stop_it_but_is_listed(lab, github):
    lab.script(review=[{"verdict": {"warnings": [{"file": "src/export.py", "line": 3, "problem": "a long line"}]}}])
    r, _ = built(lab)
    assert r.state == "SHIPPED" and "a long line" in message(lab, r) and "a long line" in github()[0]["body"]


def test_a_red_check_is_reported_and_not_repaired(lab, github):
    on_github_later(lab, {"statusCheckRollup": [APP("COMPLETED", "FAILURE")]})
    r, _ = built(lab)
    assert r.state == "SHIPPED" and "app: FAILED" in message(lab, r) and "a test on GitHub failed" in message(lab, r).split("\n")[0]
    assert sum(c.endswith("work") for c in lab.calls()) == 2


def test_a_project_without_checks_on_github_says_so(lab, github):
    r, _ = built(lab)
    assert r.state == "SHIPPED" and "no checks" in message(lab, r)


def test_a_refused_draft_never_becomes_an_ordinary_pull_request(lab, github, monkeypatch):
    monkeypatch.setenv("FAKE_GH_NO_DRAFTS", "1")
    r, _ = built(lab)
    assert r.state == "ESCALATED" and "not supported" in message(lab, r) and not github()
    monkeypatch.delenv("FAKE_GH_NO_DRAFTS")
    say(lab, r, "retry", *DONE)
    assert r.state == "SHIPPED" and len(github()) == 1


def test_a_crash_while_watching_github_gives_one_pull_request_and_one_message(lab, github, monkeypatch):
    on_github_later(lab, {"statusCheckRollup": [APP("IN_PROGRESS")]}, {"statusCheckRollup": [APP("COMPLETED", "SUCCESS")]})
    r = lab.run(profile="quick")
    runs.drive(r)
    gates.REPLIES["WAITING_GATE_1"](r, "defaults", lab.code(), "model")
    assert driver(lab, r, "ship.pause = die") == -9 and r.state == "WATCHING", r.s
    runs.drive(r)
    assert r.state == "SHIPPED" and len(github()) == 1 and "app: passed" in message(lab, r) and len(heard(r)) == 3


def test_without_a_remote_nothing_changes(lab):
    r, said = built(lab)
    assert r.state == "WAITING_GATE_2" and "draft" not in "\n".join(heard(r)) and "draft" not in said
    assert f"meta-loop merge {r.id}" in message(lab, r) and council.UNINVOLVED in message(lab, r) and not ship.has_remote(r)
