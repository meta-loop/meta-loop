"""One thorough review, repairs without a question, and an honest question if one is left."""
import json
import re
import time

import pytest

from meta_loop import blocks, build as building, council, fake, gates, goal, phone, run as runs, ship
from test_start_and_end import prompts
from test_goal import EXPORT, GOAL, GUIDE, IMPORT, REST, approved, changed, driven, still, works  # noqa: F401  (still is a fixture)
from test_shipping import FINDING, GATE_2, at_gate_2, github, message, say  # noqa: F401  (github is a fixture)

QUIET = {"noticed": False, "why": "Neither customers nor staff would see a difference.", "harm": ""}


def no(*found, unsolved=(), warnings=(), doubt=None, against=(), ignored=(), **more):
    """A reviewer who says no. found: changes to the usual finding, one for each problem. doubt: {number of his decision: what is wrong with it}.
    against: decisions that he should take back. ignored: decisions that are not in the work."""
    return {"verdict": {"verdict": "FAIL", "blocking": [{**FINDING, **f} for f in found], "warnings": list(warnings), **more}, "unsolved": list(unsolved), "doubt": doubt or {}, "against": list(against), "ignored": list(ignored)}


def fixes(n, first=2):
    """The first workers build, the others repair: every time another text."""
    return ["answer"] * first + [{"files": {"src/export.py": fake.EDITS["export"]["src/export.py"] + f"# repair {i}\n"}} for i in range(n)]


def ordinary(lab, *review, repairs=16, **script):
    lab.script(review=list(review), work=fixes(repairs), **script)
    return at_gate_2(lab)


def stubborn(first, *more):
    """The same problem is there after every one of the five repairs. Then he is asked."""
    return [no(first, *more), *[no(first, *more, unsolved=[1])] * ship.MOST]


def last_brief(lab, n=-1):
    return prompts(lab, "work")[n]


# ---- 11: everything at once

def test_the_reviewer_gets_every_point_with_a_number_and_every_changed_file(lab):
    at_gate_2(lab)
    [prompt] = prompts(lab, "review")
    assert "[R1] An empty month exports the header row." in prompt and "[R2] No new formats." in prompt and "[R3]" not in prompt.split("APPROVED EXECUTION PLAN")[0].split("[R2]")[1]
    listed = prompt.split("CHANGED FILES")[1].split("\n\n")[0]
    assert all(f"- {p}" in listed for p in ("src/export.py", "src/importer.py", "tests/test_empty_month.py", "tests/test_header_only.py"))
    assert "all problems at once" in prompt


def test_the_points_of_a_specification():
    text, n = council.points("# Title\n\n## 1. Scope\nFirst.\n- Second\n  - Third\n\n| a | b |\n|---|---|\n| c | d |\n```\ncode\n```\n**`x.py`**: fourth\n\n## Texts from the person, word for word\nUse them.\n\none\ntwo\n")
    assert n == 7 and "[R1] First." in text and "[R2] - Second" in text and "  [R3] - Third" in text and "[R5] | c | d |" in text and "\ncode\n" in text and "[R6] **`x.py`**" in text
    assert "[R7] ## Texts from the person" in text and "\none\ntwo" in text and "[R" not in text.split("[R7]")[1]


def verdict_text(**verdict):
    full = {**fake.VERDICT, "requirements": [{"id": 1, "met": True, "where": "a.py:1"}, {"id": 2, "met": True, "where": "a.py:2"}], "files": [{"file": "a.py", "seen": "all of it"}], "earlier": [], **verdict}
    return fake.block("VERDICT_JSON", full) + fake.block("PLAIN_SUMMARY", fake.SUMMARY) + fake.block("REVIEW", "x")


MUST = {"points": 2, "files": ["a.py"], "earlier": 0, "step": False}


def test_a_complete_answer_is_taken():
    assert council.read_verdict(verdict_text(), must=MUST)["verdict"] == "PASS"
    assert council.read_verdict(verdict_text(blocking=[{**FINDING, **QUIET}]), must=MUST)["blocking"][0]["noticed"] is False


@pytest.mark.parametrize("wrong, says", [
    ({"requirements": [{"id": 1, "met": True, "where": "a.py:1"}]}, "R2"),
    ({"requirements": [{"id": 1, "met": True, "where": "a.py:1"}, {"id": 2, "met": "later", "where": ""}]}, "R2"),
    ({"files": []}, "a.py"),
    ({"files": [{"file": "a.py", "seen": ""}]}, "a.py"),
    ({"blocking": [FINDING]}, "noticed"),
    ({"blocking": [{**FINDING, **QUIET, "why": "write_csv() in export.py is wrong"}]}, "does not program"),
    ({"blocking": [{**FINDING, **QUIET, "harm": None}]}, "harm")])
def test_an_answer_that_leaves_something_out_is_refused(wrong, says):
    with pytest.raises(blocks.Malformed, match=says):
        council.read_verdict(verdict_text(**wrong), must=MUST)


def test_everything_that_is_missing_is_said_at_once():
    with pytest.raises(blocks.Malformed) as e:
        council.read_verdict(verdict_text(requirements=[], files=[], blocking=[FINDING]), must={**MUST, "earlier": 2})
    assert all(x in str(e.value) for x in ("R1, R2", "a.py", "noticed", "1, 2")), e.value


def test_in_a_step_a_point_may_belong_to_another_step():
    later = verdict_text(requirements=[{"id": 1, "met": True, "where": "a.py:1"}, {"id": 2, "met": "later", "where": ""}])
    v = council.read_verdict(later, must={**MUST, "step": True})
    assert v["verdict"] == "PASS" and not v["warnings"]


def test_an_incomplete_review_goes_back_once_with_what_is_missing(lab):
    r = ordinary(lab, {"verdict": {"files": []}}, "answer")
    assert r.state == "WAITING_GATE_2" and lab.calls().count("codex:review") == 2, r.s
    assert "tests/test_header_only.py" in prompts(lab, "review")[1].rsplit("could not be used", 1)[1]


# ---- 12: small points are repaired with the others

SMALL = {"file": "src/importer.py", "line": 3, "problem": "a very small point"}
FAR = {"file": "README.md", "line": 1, "problem": "a small point far away"}


def test_a_repair_gets_the_small_points_too_but_not_those_in_other_files(lab):
    r = ordinary(lab, no({}, warnings=[SMALL, FAR]), {"verdict": {"warnings": [FAR]}})
    assert r.state == "WAITING_GATE_2" and works(lab) == 3, (r.s, message(lab, r))       # one worker for all of it
    brief = last_brief(lab)
    assert "header is wrong" in brief and "a very small point" in brief and "far away" not in brief
    assert '"src/importer.py"' in brief and '"tests/test_empty_month.py"' in brief       # it may change every file of the plan
    assert "a small point far away" in message(lab, r)


def test_small_points_alone_start_no_repair_and_ask_nothing(lab):
    r = ordinary(lab, {"verdict": {"warnings": [SMALL]}})
    assert r.state == "WAITING_GATE_2" and works(lab) == 2 and "a very small point" in message(lab, r)


def test_a_point_that_is_not_met_is_repaired_with_the_others(lab):
    ordinary(lab, no({}, requirements=[{"requirement": "keep the old names", "met": False, "where": "src/export.py:3-9; src/other.py:1"}]), "answer")
    assert "keep the old names" in last_brief(lab)


def test_no_problem_is_cut_out_of_a_long_list(lab):
    many = [{"line": n, "problem": f"problem number {n} " + "x" * 700} for n in range(1, 25)]
    r = ordinary(lab, no(*many), "answer", repairs=9)
    assert r.state == "WAITING_GATE_2", (r.s, message(lab, r))
    repairs = [p for p in prompts(lab, "work") if "independent reviewer" in p]
    assert len(repairs) > 1 and all(sum(f"problem number {n} " in p for p in repairs) == 1 for n in range(1, 25))
    assert lab.calls().count("codex:review") == 2      # one round, however many tasks


# ---- 13: up to five times without a question

A, B, C, D = ({"line": n, "problem": f"trouble {x}"} for n, x in enumerate("ABCD", 2))


def test_three_repairs_without_a_question(lab):
    r = ordinary(lab, no(A), no(B, C), no(D), "answer")
    assert r.state == "WAITING_GATE_2" and works(lab) == 5 and lab.calls().count("codex:review") == 4, (r.s, message(lab, r))
    assert not [t for t in lab.sent(r) if "says no" in t]


def test_after_five_he_is_asked_and_hears_why(lab):
    r = ordinary(lab, no(A), no(B), no(C), no(D), no(A), no(B))
    assert r.state == "ESCALATED" and works(lab) == 7 and r.s["question"]["kind"] == "review", r.s
    assert "5 times" in message(lab, r) and "found something new" in message(lab, r) and "WHAT THIS IS FOR" in message(lab, r)


def test_a_problem_that_is_still_there_is_repaired_again_without_a_question(lab):
    r = ordinary(lab, no(A), no(A, unsolved=[1]), "answer")
    assert r.state == "WAITING_GATE_2" and works(lab) == 4, (r.s, message(lab, r))


def test_a_problem_that_never_goes_away_is_asked_in_the_end(lab):
    r = ordinary(lab, *stubborn(A))
    assert r.state == "ESCALATED" and works(lab) == 7 and "still there" in message(lab, r)


def test_not_solved_without_a_finding_is_no_answer():
    earlier = [{"id": 1, "solved": False, "why": "It is as before."}]
    with pytest.raises(blocks.Malformed, match="1"):
        council.read_verdict(verdict_text(earlier=earlier), must={**MUST, "earlier": 1})
    assert council.read_verdict(verdict_text(earlier=earlier, blocking=[{**FINDING, **QUIET}]), must={**MUST, "earlier": 1})["unsolved"] == [1]


def test_the_next_reviewer_knows_the_problems_but_not_who_was_there(lab):
    ordinary(lab, no(A), "answer")
    first, second = prompts(lab, "review")
    assert "PROBLEM 1:" not in first and "PROBLEM 1:" in second and "trouble A" in second.split("PROBLEM 1:")[1][:200]
    assert "claude" not in second.lower() and "codex" not in second.lower() and "as if this list did not exist" in second


def test_a_file_that_the_plan_did_not_name_is_repaired_too(lab):
    lab.script(review=[no({"file": "README.md", "check_id": "nope"}, A), "answer"], work=["answer", "answer", {"files": {"README.md": "mended\n"}}])
    r = at_gate_2(lab)
    assert r.state == "WAITING_GATE_2" and works(lab) == 3 and '"README.md"' in last_brief(lab) and r.s["opened"] == ["README.md"], (r.s, message(lab, r))


@pytest.mark.parametrize("file", ["tests/existing/test_rows.py", "package.json"])
def test_what_is_protected_or_guarded_is_asked_at_once(lab, file):
    r = ordinary(lab, no({"file": file, "check_id": "nope"}, A))
    assert r.state == "ESCALATED" and works(lab) == 2 and "is protected" in message(lab, r), message(lab, r)


def test_his_hint_allows_five_more_and_the_message_says_so(lab):
    r = ordinary(lab, *stubborn(A), no(B), no(C), "answer")
    text = say(lab, r, "guidance keep the newline", "WAITING_GATE_2", "ESCALATED")
    assert "up to five times without asking you" in text and "('" not in text and r.state == "WAITING_GATE_2" and works(lab) == 10, (r.s, message(lab, r))
    assert all("keep the newline" in last_brief(lab, n) for n in (7, 8, 9)) and "keep the newline" not in last_brief(lab, 6)      # no later repair may undo it


def test_the_limits_stay_and_stop_a_repair(lab):
    p = lab.paths["home"] / "council.yaml"
    p.write_text(p.read_text().replace("quick:    {council: false, rounds: 0, max_requests: 15", "quick:    {council: false, rounds: 0, max_requests: 3"))
    r = ordinary(lab, no(A), no(B), no(C), "answer")
    assert r.state == "ESCALATED" and r.s["question"] == {"kind": "usage"} and r.s["more"] == runs.MORE, r.s
    assert "this takes more than planned" in "\n".join(lab.sent(r))


# ---- 14: an honest question

def asked(lab, *found, **more):
    """He is asked, because the problem is still there after five repairs."""
    r = ordinary(lab, *stubborn(*found), "answer", **more)
    assert r.state == "ESCALATED", r.s
    return r


@pytest.mark.parametrize("review, built", [(stubborn(QUIET), 7), ([no({**QUIET, "file": "tests/existing/test_rows.py"})], 2)])
def test_what_nobody_notices_is_noted_without_a_question(lab, review, built):
    r = ordinary(lab, *review)
    done = message(lab, r)
    assert r.state == "WAITING_GATE_2" and works(lab) == built, (r.s, done)
    assert "I recommend yes." in done              # the same as in the message before
    assert "NOTED FOR LATER" in done and "Neither customers nor staff would see a difference." in done.split("NOTED FOR LATER")[1][:300]
    assert "Noted for later" in (r.dir / "05_delivery_packet.md").read_text() and "header is wrong" in (r.dir / "05_delivery_packet.md").read_text()


def test_what_people_notice_is_recommended_to_be_repaired(lab):
    r = asked(lab, {"noticed": True, "why": "A customer opens an empty file and sees an error.", "harm": ""})
    text = message(lab, r)
    assert "A customer opens an empty file" in text and "I recommend one more repair" in text and "take it as it is." not in text.split("WHAT YOU DECIDE")[1].split("WHAT HAPPENS")[0].split("I recommend")[1]
    assert text.split("HOW YOU ANSWER")[1].index("guidance") < text.split("HOW YOU ANSWER")[1].index("accept")


def test_one_noticed_problem_is_enough_for_a_repair(lab):
    assert "I recommend one more repair" in message(lab, asked(lab, QUIET, {"line": 9, "noticed": True, "why": "Staff see an old date.", "harm": ""}))


def test_harm_that_nobody_sees_is_said_and_not_recommended(lab):
    text = message(lab, asked(lab, {**QUIET, "harm": "Private questions of customers could be lost."}))
    assert "Private questions of customers could be lost." in text and "I recommend one more repair" in text


def test_the_same_for_a_file_that_is_protected(lab):
    text = message(lab, ordinary(lab, no({"file": "tests/existing/test_rows.py", "check_id": "nope", "noticed": True, "why": "Customers see an old name.", "harm": ""})))
    assert "start again with a wider brief" in text.split("WHAT YOU DECIDE")[1], text


def test_what_he_accepted_does_not_come_back_as_new(lab):
    r = asked(lab, {})
    say(lab, r, "accept nobody would notice it", *GATE_2[:1])
    old = r.s["commit"]
    lab.git("update-ref", f"refs/heads/meta/{r.id}", lab.git("commit-tree", lab.git("rev-parse", f"{old}^{{tree}}"), "-p", old, "-m", "moved"))
    lab.script(review=["answer"])
    say(lab, r, "merge", carrier="keyboard")
    lab.until(r, *GATE_2)
    while r.s["commit"] == old:
        lab.until(r, *GATE_2)
    known = prompts(lab, "review")[-1].split("KNOWN AND ACCEPTED BY THE PERSON")[1].split("\n\n")[0]
    assert "header is wrong" in known and "header is wrong" in (r.dir / "05_delivery_packet.md").read_text()


def test_the_same_sentence_is_not_repeated_for_every_problem():
    assert ship.later([{**FINDING, "reason": "fine"}, {**FINDING, "line": 9, "reason": "fine"}]).count("did not say") == 1


# ---- 16: his hints are later decisions

DOUBT = "Your hint makes the text on the booking page longer than the plan allows."


def hinted(lab, *review, words="guidance write it more carefully", **more):
    """He gave one hint, and the reviews after it are the ones that are named here."""
    r = ordinary(lab, *stubborn(A), *review, **more)
    assert r.state == "ESCALATED", r.s
    say(lab, r, words, *GATE_2)
    return r


def test_every_later_reviewer_gets_all_his_hints_as_decisions(lab):
    r = hinted(lab, no(B), *[no(B, unsolved=[2])] * 5, "answer")
    assert r.state == "ESCALATED", r.s
    say(lab, r, "guidance and mention the phone", *GATE_2)
    reviews = prompts(lab, "review")
    decisions = lambda p: p.split("LATER DECISIONS OF THE PERSON")[1].split("APPROVED SPECIFICATION")[0]
    assert "DECISION" not in reviews[5] and "DECISION 1: write it more carefully" in decisions(reviews[6]) and "DECISION 2" not in reviews[6]
    assert "DECISION 1: write it more carefully" in decisions(reviews[-1]) and "DECISION 2: and mention the phone" in decisions(reviews[-1])
    assert "count more than the specification" in reviews[6] and "never more than a safety rule or a limit" in reviews[6]


def test_the_reviewer_has_to_answer_for_every_decision():
    must = {**MUST, "decisions": 2}
    entry = lambda n, followed=True, doubt="", **more: {"id": n, "followed": followed, "doubt": doubt, **({"keep": True} if doubt else {}), **more}
    with pytest.raises(blocks.Malformed, match="decisions needs one entry.*: 2"):
        council.read_verdict(verdict_text(decisions=[entry(1)]), must=must)
    with pytest.raises(blocks.Malformed, match="does not program"):
        council.read_verdict(verdict_text(decisions=[entry(1), entry(2, doubt="It breaks write_csv() in export.py")]), must=must)
    for found in ([], [{**FINDING, **QUIET}]):
        with pytest.raises(blocks.Malformed, match="decision 2 was not followed"):
            council.read_verdict(verdict_text(decisions=[entry(1), entry(2, False)], blocking=found), must=must)
    with pytest.raises(blocks.Malformed, match="keep"):
        council.read_verdict(verdict_text(decisions=[entry(1), entry(2, doubt=DOUBT, keep=None)]), must=must)
    assert council.read_verdict(verdict_text(decisions=[entry(1), entry(2, False)], blocking=[{**FINDING, **QUIET, "decision": 2}]), must=must)["ignored"] == [2]
    with pytest.raises(blocks.Malformed, match="doubt"):
        council.read_verdict(verdict_text(decisions=[entry(1), entry(2)], blocking=[{**FINDING, **QUIET, "decision": 2}]), must=must)
    v = council.read_verdict(verdict_text(decisions=[entry(1), entry(2, doubt=DOUBT)], blocking=[{**FINDING, **QUIET, "decision": 2}]), must=must)
    assert v["doubts"] == {2: DOUBT}


HARM = {**QUIET, "harm": "Private questions of customers could be lost.", "decision": 1}


def test_harm_from_his_hint_is_one_plain_question_and_no_repair(lab):
    r = hinted(lab, no({**B, **HARM}, doubt={1: DOUBT}, against=[1]))
    text = message(lab, r)
    assert r.state == "ESCALATED" and works(lab) == 8, (r.s, text)
    decide = text.split("WHAT YOU DECIDE")[1].split("WHAT HAPPENS NEXT")[0]
    assert "write it more carefully" in text and DOUBT in text and "question about your hint" in text.split("\n")[0]
    assert "I recommend that I go by the check here" in decide and decide.count("?") == 1 and "WHAT YOU GET" not in text
    answers = text.split("HOW YOU ANSWER")[1]
    assert answers.index(f"`/ml {r.id} keep my hint`") > answers.index(f"`/ml {r.id} guidance go by the check, not by my hint`")
    with pytest.raises(gates.Question, match="6-digit code"):
        gates.answer(f"/ml {r.id} keep my hint")


@pytest.mark.parametrize("against", [(), [1]])
def test_a_doubt_without_harm_is_no_question_because_he_has_said_it(lab, against):
    r = hinted(lab, no({**B, "decision": 1}, doubt={1: DOUBT}, against=against))
    assert r.state == "WAITING_GATE_2" and works(lab) == 8 and lab.calls().count("codex:review") == 7 and DOUBT in message(lab, r), r.s
    assert "NOTED FOR LATER" in message(lab, r) and "keep" in (r.dir / "05_delivery_packet.md").read_text()


def test_keeping_the_hint_repairs_the_rest_and_nobody_asks_again(lab):
    r = hinted(lab, no({**B, **HARM}, C, doubt={1: DOUBT}, against=[1]), no(D, doubt={1: DOUBT}, against=[1]), "answer")
    assert r.state == "ESCALATED" and "I recommend that I go by the check" in message(lab, r), message(lab, r)       # the reviewer advises it
    say(lab, r, "keep my hint", *GATE_2)
    assert r.state == "WAITING_GATE_2" and works(lab) == 10, (r.s, message(lab, r))
    brief = last_brief(lab, 8)
    assert "trouble C" in brief and "trouble B" not in brief and "write it more carefully" in brief and "keep" in brief
    assert "trouble B" in prompts(lab, "review")[-1].split("KNOWN AND ACCEPTED BY THE PERSON")[1].split("\n\n")[0]


def test_going_by_the_check_repairs_it(lab):
    r = hinted(lab, no({**B, **HARM}, doubt={1: DOUBT}, against=[1]), "answer")
    say(lab, r, "guidance go by the check, not by my hint", *GATE_2)
    assert r.state == "WAITING_GATE_2" and "trouble B" in last_brief(lab) and "NOTED FOR LATER" not in message(lab, r), (r.s, message(lab, r))
    assert "DECISION 2: go by the check, not by my hint" in prompts(lab, "review")[-1]


MISSING = {"problem": "the hint is not in the work", "decision": 1}


def test_a_hint_that_was_not_followed_and_is_in_doubt_can_be_taken_back(lab):
    """Then nobody is told to build it, and if nothing else is left, nobody builds at all."""
    r = hinted(lab, no({**HARM, **MISSING}, doubt={1: DOUBT}, against=[1], ignored=[1]))
    assert r.state == "ESCALATED" and works(lab) == 8 and "I recommend that I go by the check" in message(lab, r), (r.s, message(lab, r))
    say(lab, r, "guidance go by the check, not by my hint", *GATE_2)
    assert r.state == "WAITING_GATE_2" and works(lab) == 8 and "You took your hint back" in message(lab, r), (r.s, message(lab, r))


def test_a_hint_that_was_not_followed_is_built_without_a_question(lab):
    r = hinted(lab, no(MISSING, doubt={1: DOUBT}, against=[1], ignored=[1]), "answer")
    assert r.state == "WAITING_GATE_2" and works(lab) == 9 and "the hint is not in the work" in last_brief(lab) and "NOTED FOR LATER" not in message(lab, r), (r.s, message(lab, r))


def test_a_doubt_without_a_problem_waits_for_the_last_message(lab):
    r = hinted(lab, {"doubt": {1: DOUBT}})
    text = message(lab, r)
    assert r.state == "WAITING_GATE_2" and works(lab) == 8 and DOUBT in text and "write it more carefully" in text


def test_a_doubt_does_not_stop_the_draft_but_he_reads_it(lab, github):
    r = ordinary(lab, *stubborn(A), {"doubt": {1: DOUBT}})
    say(lab, r, "guidance write it more carefully", "SHIPPED", *GATE_2)
    assert r.state == "SHIPPED" and github() and DOUBT in message(lab, r), (r.s, message(lab, r))


def test_a_hint_for_a_builder_that_was_stuck_counts_too(lab):
    lab.script(work=[*[{"files": {"src/export.py": "broken(\n"}}] * 6, "answer"])
    r = at_gate_2(lab)
    assert r.state == "ESCALATED" and r.s["question"]["kind"] == "harness", r.s
    say(lab, r, "guidance the header comes first", *GATE_2)
    assert r.state == "WAITING_GATE_2" and "DECISION 1: the header comes first" in prompts(lab, "review")[0], (r.s, message(lab, r))


# ---- a run that began with the program before this one

def as_before(r):
    """The state and the reviews as the old program left them."""
    for f in r.dir.glob("review-*.md"):
        v = json.loads(blocks.parse(f.read_text(), "VERDICT_JSON")["VERDICT_JSON"])
        for k in ("files", "earlier"):
            v.pop(k, None)
        v["requirements"] = fake.VERDICT["requirements"]
        v["blocking"] = [{k: x for k, x in b.items() if k not in QUIET} for b in v["blocking"]]
        text = fake.block("VERDICT_JSON", v) + fake.block("PLAIN_SUMMARY", fake.SUMMARY) + fake.block("REVIEW", "x")
        r.save(f.name, text)
    r.to(r.state, problems=None, freed=None, known=None, question={"kind": "review", "repairable": True}, shown={n: ship.sha((r.dir / n).read_text()) for n in r.s["shown"]}, say=lab_words(r))


def lab_words(r):
    return [e for e in r.log.read() if e["kind"] == "state"][-1]["say"]


@pytest.mark.parametrize("words, state, built", [("accept known and harmless", "WAITING_GATE_2", 7), ("guidance repair what the reviewer found", "WAITING_GATE_2", 8)])
def test_a_run_of_the_old_program_goes_on(lab, words, state, built):
    r = asked(lab, A)
    as_before(r)
    lab.script(review=["answer"], work=fixes(9))
    say(lab, r, words, *GATE_2)
    assert r.state == state and works(lab) == built, (r.s, message(lab, r))
    if built == 8:                              # the reviews of the old program say what was wrong
        assert "trouble A" in prompts(lab, "review")[-1].split("PROBLEM 1:")[1][:200]


# ---- 15: the same in a goal

ALONE = changed(tasks=[EXPORT, {**IMPORT, "depends_on": []}, GUIDE])


def test_a_step_is_repaired_three_times_without_a_question(lab, still):
    r = driven(lab, review=[no(A), no(B), no(C), "answer"], work=[*fixes(3, 1), "answer"])
    assert r.state == "WAITING_GATE_2" and works(lab) == 6 and r.s["n"] == 3 and not r.s["asked"], (r.s, message(lab, r))
    reviews = prompts(lab, "review")
    assert "trouble C" in reviews[3] and "PROBLEM" not in reviews[4] and "PROBLEM" not in reviews[-1]      # every step has its own list, and the last look none


SEEN = {"noticed": True, "why": "A customer sees an error.", "harm": ""}


def test_a_step_that_needs_him_waits_alone_and_what_he_accepts_is_noted(lab, still):
    r = driven(lab, ALONE, review=[*stubborn(SEEN), "answer"], work=[*fixes(5, 1), "answer"])
    assert r.state == "WAITING_ANSWER" and [d["id"] for d in r.s["did"]] == ["import"] and works(lab) == 7, (r.s, message(lab, r))
    text, again = [t for t in ("\n".join(e["say"]) for e in r.log.read() if e.get("say")) if "I need your answer" in t]       # asked at once, and again when nothing else is left
    assert "Everything that does not depend on your answer is done" in again
    assert "An empty month can be exported" in text and "I recommend: repair it once more" in text and "A customer sees an error." in text and "other steps go on" in text
    [status] = phone.status(r)
    assert status.count("\n") <= 5 and f"/ml {r.id} yes 1" in status
    say_ = "\n".join([gates.answer(f"/ml {r.id} 1 accept we fix it in January {lab.code()}")])
    assert "as it is" in say_
    runs.drive(r)
    assert r.state == "WAITING_GATE_2" and [d["id"] for d in r.s["did"]] == ["import", "export", "guide"] and works(lab) == 8, (r.s, message(lab, r))
    assert "NOTED FOR LATER" in message(lab, r) and "header is wrong" in (r.dir / "05_delivery_packet.md").read_text()
    assert "header is wrong" in prompts(lab, "review")[-1].split("KNOWN AND ACCEPTED BY THE PERSON")[1].split("\n\n")[0]


def held(lab, *more, who=None, **script):
    """The first step is built, and its reviewer says six times that the same thing is wrong."""
    r = driven(lab, review=[*stubborn({**A, **(who or SEEN)}), *more], work=fixes(8, 1), **script)
    assert r.state == "WAITING_ANSWER" and works(lab) == 6, (r.s, message(lab, r))
    return r


def test_yes_repairs_the_step_where_it_stands(lab, still):
    r = held(lab, "answer")
    assert "I recommend: repair it once more" in message(lab, r) and f"`/ml {r.id} 1 accept`" in message(lab, r)
    lab.script(review=["answer"], work=[*["answer"] * 6, {"files": {"src/export.py": fake.EDITS["export"]["src/export.py"] + "# mended\n"}}, "answer"])
    gates.answer(f"/ml {r.id} yes 1 {lab.code()}")
    runs.drive(r)
    assert r.state == "WAITING_GATE_2" and [d["id"] for d in r.s["did"]] == ["export", "import", "guide"], (r.s, message(lab, r))
    assert "trouble A" in prompts(lab, "work")[6] and "PROBLEM 1:" in prompts(lab, "review")[6] and "trouble A" in prompts(lab, "review")[6]
    assert "# mended" in lab.git("show", f"meta/{r.id}:src/export.py") and lab.calls().count("claude:next") == 2


def test_a_hint_for_the_step_reaches_the_repair(lab, still):
    r = held(lab, "answer")
    lab.script(review=["answer"], work=[*["answer"] * 6, {"files": {"src/export.py": fake.EDITS["export"]["src/export.py"] + "# mended\n"}}, "answer"])
    gates.answer(f"/ml {r.id} 1 write the header first {lab.code()}")
    runs.drive(r)
    assert r.state == "WAITING_GATE_2" and "write the header first" in prompts(lab, "work")[6], (r.s, message(lab, r))


def test_he_may_accept_a_step_against_the_recommendation(lab, still):
    r = held(lab, "answer")
    with pytest.raises(gates.Question, match="6-digit code"):
        gates.answer(f"/ml {r.id} 1 accept we fix it in January")
    lab.script(review=["answer"], work=["answer"])
    gates.answer(f"/ml {r.id} 1 accept we fix it in January {lab.code()}")
    runs.drive(r)
    assert r.state == "WAITING_GATE_2" and works(lab) == 8 and "we fix it in January" in (r.dir / "05_delivery_packet.md").read_text(), (r.s, message(lab, r))


def test_no_is_no_answer_to_this_question(lab, still):
    r = held(lab, "answer")
    with pytest.raises(gates.Question, match="accept"):
        gates.answer(f"/ml {r.id} no 1")
    assert not goal.replies(r)


def test_a_step_may_repair_a_file_inside_the_limits_of_the_goal(lab, still):
    r = driven(lab, review=[no({"file": "src/importer.py"}), "answer"], work=["answer", {"files": {"src/importer.py": fake.REPO["src/importer.py"] + "# mended\n"}}, "answer"])
    assert not r.s["asked"] and r.state == "WAITING_GATE_2" and "src/importer.py" in r.s["did"][0]["owns"], (r.s, message(lab, r))


def test_a_protected_file_is_a_question_and_yes_allows_exactly_that_file(lab, still):
    old = {"file": "tests/existing/test_rows.py"}
    r = driven(lab, review=[no(old), "answer"], work=["answer"])
    assert r.state == "WAITING_ANSWER" and works(lab) == 1 and "File or folder: tests/existing/test_rows.py" in message(lab, r), (r.s, message(lab, r))
    lab.script(review=["answer"], work=["answer", {"files": {"tests/existing/test_rows.py": fake.REPO["tests/existing/test_rows.py"] + "# more\n"}}, "answer"])
    gates.answer(f"/ml {r.id} yes 1 {lab.code()}")
    runs.drive(r)
    assert r.s["granted"]["paths"] == ["tests/existing/test_rows.py"] and r.state == "WAITING_GATE_2", (r.s, message(lab, r))


def test_a_doubt_about_an_answer_in_a_goal_waits_only_for_this_step(lab, still):
    review = [*stubborn(A), "answer", no({**B, **HARM}, doubt={1: DOUBT}, against=[1]), "answer"]
    r = driven(lab, ALONE, review=review, work=[*fixes(5, 1), "answer", fixes(6, 0)[5], "answer"])
    assert r.state == "WAITING_ANSWER" and works(lab) == 7, (r.s, message(lab, r))
    gates.answer(f"/ml {r.id} 1 write it more carefully {lab.code()}")
    runs.drive(r)
    text = message(lab, r)
    assert r.state == "WAITING_ANSWER" and works(lab) == 8 and DOUBT in text and "write it more carefully" in text and "I recommend: go by the check here" in text, (r.s, text)
    gates.answer(f"/ml {r.id} 2 keep my hint {lab.code()}")
    runs.drive(r)
    assert r.state == "WAITING_GATE_2" and works(lab) == 9 and "NOTED FOR LATER" in message(lab, r), (r.s, message(lab, r))
    assert "write it more carefully" in prompts(lab, "review")[-1].split("LATER DECISIONS OF THE PERSON")[1].split("APPROVED SPECIFICATION")[0]


def test_taking_a_hint_back_in_a_goal_builds_nothing(lab, still):
    r = held(lab, no({**HARM, **MISSING}, doubt={1: DOUBT}, against=[1], ignored=[1]), "answer")
    gates.answer(f"/ml {r.id} 1 write it more carefully {lab.code()}")
    lab.script(review=[*["answer"] * 6, no({**HARM, **MISSING}, doubt={1: DOUBT}, against=[1], ignored=[1]), "answer"], work=[*["answer"] * 6, fixes(1, 0)[0] | {"files": {"src/export.py": fake.EDITS["export"]["src/export.py"] + "# mended\n"}}, "answer"])
    runs.drive(r)
    assert r.state == "WAITING_ANSWER" and works(lab) == 7 and "I recommend: go by the check here, not by your hint." in message(lab, r), (r.s, message(lab, r))
    gates.answer(f"/ml {r.id} yes 2 {lab.code()}")
    runs.drive(r)
    assert r.state == "WAITING_GATE_2" and works(lab) == 9 and "You took your hint back" in message(lab, r), (r.s, message(lab, r))


def test_his_longest_answer_fits_into_the_repair_whole(lab, still):
    """The question may be long, his words are never left out."""
    who = {"noticed": True, "why": "A customer sees an error. " + "And it is confusing. " * 9, "harm": ""}
    r = held(lab, "answer", who=who)
    words = "write the header first " + "and check every page " * 90 + "to the end"
    lab.script(review=["answer"], work=[*["answer"] * 6, {"files": {"src/export.py": fake.EDITS["export"]["src/export.py"] + "# mended\n"}}, "answer"])
    gates.answer(f"/ml {r.id} 1 {words} {lab.code()}")
    assert council.decisions(r)[0].startswith(words)
    [task] = building.repairs(1, {"assertions": [{"id": "a", "cmd": ["true"]}]}, ["src"], [{**FINDING, "problem": "x" * 4400}], council.decisions(r))
    assert words in task["brief"] and "x" * 4400 in task["brief"] and len(task["brief"]) <= 8000


def test_the_last_look_repairs_five_times_and_notes_what_nobody_notices(lab, still):
    guide = [{"files": {"docs/guide.md": f"An empty month has a header. {n}\n"}} for n in range(5)]
    wrong = [no({"file": "docs/guide.md", "check_id": "guide", "problem": f"trouble {n}", **QUIET}) for n in range(6)]
    r = driven(lab, review=["answer"] * 3 + wrong, work=["answer"] * 3 + guide)
    assert r.state == "WAITING_GATE_2" and works(lab) == 8 and "NOTED FOR LATER" in message(lab, r)


@pytest.mark.parametrize("when", ["start", "end"])
def test_killed_at_every_state_repairs_are_not_paid_twice(lab, still, when):
    from test_shipping import KILLS, driver
    kinds = ["COMPILING", "EXECUTING", "VERIFYING", "NEXT_STEP"]
    r = held(lab, "answer")
    lab.script(review=["answer"], work=[*["answer"] * 6, {"files": {"src/export.py": fake.EDITS["export"]["src/export.py"] + "# mended\n"}}, "answer"])
    gates.answer(f"/ml {r.id} yes 1 {lab.code()}")
    before, kills, give_up = (works(lab), lab.calls().count("codex:review")), 0, time.time() + 110
    while r.state != "WAITING_GATE_2":
        assert time.time() < give_up and r.state not in ("ESCALATED", "WAITING_ANSWER"), (r.s, kills)
        kills += driver(lab, r, KILLS.format(states=kinds, root=lab.root, when=when)) == -9
    assert kills == len(kinds) and works(lab) == before[0] + 3 and lab.calls().count("codex:review") == before[1] + 4
