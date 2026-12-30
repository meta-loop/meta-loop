"""what happens when the owner does not answer. And point 14: his own words are read again after every step."""
import re
import time

import pytest

from meta_loop import council, gates, goal, run as runs, ship, waits
from test_start_and_end import heard, prompts
from test_goal import ASK, GUIDE, IMPORT, LOCK, WIDER, driven, nxt, package, still  # noqa: F401  (fixtures)

OPEN = [nxt([IMPORT, {**GUIDE, "depends_on": []}], [], "The language is open.", [ASK]), "answer"]
WIDE = [nxt([IMPORT, WIDER], [], "It needs a package.", [LOCK]), "answer"]


@pytest.fixture
def rule(lab, monkeypatch):
    """Any hour of the day counts, and time can be moved on."""
    real, at = runs.config, {"now": time.time, "decide": 5}
    monkeypatch.setattr(waits, "config", lambda name: {**real(name), "unanswered": {"remind": 3, "decide": at["decide"], "from": 0, "to": 24}})
    monkeypatch.setattr(waits.time, "time", lambda: at["now"]())
    at["later"] = lambda hours: at.update(now=lambda t=time.monotonic(), n=at["now"](): n + hours * 3600 + time.monotonic() - t)
    return at


def reminders(r):
    return [e for e in r.log.read() if e["kind"] == "reminder"]


def test_one_reminder_and_then_silence(lab, still, rule):
    r = lab.run()
    runs.drive(r)
    assert r.state == "WAITING_IDEA"
    runs.tick()
    assert not reminders(r)
    rule["later"](4)
    runs.tick(), runs.tick()
    rule["later"](20)
    runs.tick()
    assert len(reminders(r)) == 1 and "a reminder, and the only one" in reminders(r)[0]["say"][0] and r.state == "WAITING_IDEA"


def test_what_was_left_for_days_gets_none(lab, still, rule):
    r = lab.run()
    runs.drive(r)
    rule["later"](60)
    runs.tick()
    assert not reminders(r)


def test_nothing_rings_at_night(lab, still, rule, monkeypatch):
    r = lab.run()
    runs.drive(r)
    rule["later"](4)
    hour = time.localtime(waits.time.time()).tm_hour
    real = waits.config
    monkeypatch.setattr(waits, "config", lambda name: {**real(name), "unanswered": {"remind": 3, "decide": 5, "from": hour + 1, "to": 24}})
    runs.tick()
    assert not reminders(r)


def test_a_reminder_does_not_change_what_his_yes_means(lab, still, rule):
    r = lab.run(profile="quick")
    runs.drive(r)
    assert r.state == "WAITING_GATE_1"
    before = gates.unsettled(r)
    rule["later"](4)
    runs.tick()
    assert reminders(r) and gates.unsettled(r) == before


def test_switched_on_a_harmless_question_is_settled_as_recommended(lab, still, rule):
    r = driven(lab, next=OPEN)
    assert r.state == "WAITING_ANSWER"
    rule["later"](4)
    runs.tick()
    assert "for another 5 hours, I go on as I recommend" in reminders(r)[0]["say"][0] and r.state == "WAITING_ANSWER"
    rule["later"](0.5)                          # the log keeps the real time, so the reminder counts as sent 4.5 hours ago
    runs.tick()
    assert r.state == "WAITING_ANSWER"
    rule["later"](1)
    runs.tick()
    runs.drive(r)
    assert r.state == "WAITING_GATE_2" and len(r.s["did"]) == 3, r.s
    told = next(e for e in r.log.read() if e["kind"] == "reply")
    assert told["alone"] and "I went on without your answer" in told["say"][0] and ASK["recommend"] in told["say"][0]
    assert any("WHAT I DECIDED WITHOUT YOUR ANSWER" in t for t in heard(r))
    assert goal.alone(r) and not council.decisions(r)                                  # the reviewer is not told that he said it
    assert any("did not answer a question" in x for x in ship.why_not_merge(r, {"accepted": "", "blocking": []}, {}, ["src/x.py"]))


def test_switched_off_nothing_is_settled_without_him(lab, still, rule):
    rule["decide"] = 0
    r = driven(lab, next=OPEN)
    rule["later"](4)
    runs.tick()
    rule["later"](40)
    runs.tick()
    assert r.state == "WAITING_ANSWER" and not goal.alone(r) and "I do not decide this without you" in reminders(r)[0]["say"][0]


def test_a_wider_limit_is_never_given_without_him(lab, still, rule, package):
    r = driven(lab, next=WIDE)
    assert r.state == "WAITING_ANSWER"
    rule["later"](4)
    runs.tick()
    rule["later"](40)
    runs.tick()
    assert r.state == "WAITING_ANSWER" and not goal.alone(r) and "I do not decide this without you" in reminders(r)[0]["say"][0]


@pytest.mark.parametrize("about", ["limits", "review", "stuck"])
def test_only_a_choice_of_words_is_harmless(about):
    assert not waits.harmless({"about": about, "paths": [], "commands": []})
    assert not waits.harmless({"about": "words", "paths": ["package.json"], "commands": []})


def test_an_answer_that_comes_first_wins(lab, still, rule):
    r = driven(lab, next=OPEN)
    gates.answer(f"/ml {r.id} yes {lab.code()}")
    waits.settle(r, goal.question(r, 1))
    assert not goal.alone(r) and len([e for e in r.log.read() if e["kind"] == "reply"]) == 1


def test_his_own_words_are_read_again_after_every_step(lab, still):
    r = driven(lab)
    assert len(prompts(lab, "next")) >= 2
    for p in prompts(lab, "next"):
        part = re.search(r"WHAT THE PERSON ASKED FOR.*?DONE MEANS, fixed", p, re.S)[0]
        assert council.wish(r).strip() in part and r.saved("00_brief.md").strip() in part
