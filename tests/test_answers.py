"""What the owner ran into in an early run: three answers in his own words were refused, and a yes would have meant the wrong plan."""
import json

import pytest

from meta_loop import bridge, cli, fake, gates, phone, run as runs
from test_start_and_end import idea, prompts
from test_phone import send, telegram, wait_for  # noqa: F401  (telegram is a fixture)
from test_plain_messages import readable
from test_shipping import message

HIS = "approve, except keep the privacy notice as is without revision needed"
ASKS = "May I plan an open version instead? Customers could choose what they share."


@pytest.fixture
def plan(lab):
    r = lab.run(profile="quick")
    runs.drive(r)
    assert r.state == "WAITING_GATE_1"
    return r


@pytest.fixture
def waiting(lab, plan):
    """The owner wanted a change, and the leader asked a question instead of making a new version."""
    lab.script(revise=[{"question": ASKS}, "answer"])
    change(plan, "read their social media in secret")
    assert "I have a question" in message(lab, plan) and plan.s["version"] == 1
    return plan


def change(r, words):
    """An answer that builds nothing, driven until it rests again."""
    said = gates.REPLIES["WAITING_GATE_1"](r, words, None, "model")
    assert r.state == "REVISING", r.s
    runs.drive(r)
    return "\n".join(said)


def approved(r):
    return [str(p.relative_to(r.dir)) for p in r.dir.glob("v*/gate1.json")]


def refused(r, words):
    """Nothing happens, and the answer says what to do."""
    steps = lambda: [e for e in r.log.read() if e["kind"] == "state"]                   # deliveries go on beside it
    before = steps()
    with pytest.raises(gates.Question) as asked:
        gates.answer(f"/ml {r.id} {words}")
    assert steps() == before and not approved(r)
    return str(asked.value)


# ---- 1: approve and a sentence

@pytest.mark.parametrize("words", [HIS, HIS.replace(",", ""), "approve but make it cheaper", "Approve. Leave out the importer!", "approve without research", "approve cheaper", "defaults, and keep the old name",
                                   "approve, except 2 B and keep the privacy notice as it is", "approve version 1 but without the importer", "approved, but smaller please", "approve if it costs nothing"])
def test_approve_with_a_sentence_makes_a_new_version_and_asks_again(lab, plan, words):
    said = change(plan, words)
    assert "you want the plan changed" in said and words in said and "you said yes" not in said
    assert plan.state == "WAITING_GATE_1" and plan.s["version"] == 2 and "may I build this? This is version 2" in message(lab, plan)
    assert words in prompts(lab, "revise")[-1] and not approved(plan) and not [c for c in lab.calls() if c.endswith("work")]


@pytest.mark.parametrize("words", ["approve please", "approve the plan", "approve, except", "approve, except 2", "approve, except 9 B", "approve version 2", "approved", "approve it, thanks"])
def test_an_approval_that_is_not_clear_is_asked_back(lab, plan, words):
    code = lab.code()
    assert "answer one of" in refused(plan, f"{words} {code}") and lab.calls() == ["claude:synth"]
    gates.answer(f"/ml {plan.id} approve {code}")                                       # and the code is still good
    assert approved(plan) == ["v1/gate1.json"]


def test_the_idea_takes_it_as_a_correction_too(lab):
    r = idea(lab)
    with pytest.raises(gates.Question, match="only about the idea"):
        gates.answer(f"/ml {r.id} approve")
    gates.answer(f"/ml {r.id} approve, but only for the bookkeeper")
    assert r.s["corrections"] == ["approve, but only for the bookkeeper"]


# ---- 2: what builds nothing needs no code

def test_a_change_needs_no_code_and_uses_none_up(lab, plan):
    assert "what should be different\n" in message(lab, plan) and "what should be different, then" not in message(lab, plan)
    code = lab.code()
    gates.answer(f"/ml {plan.id} {HIS} {code}")                                         # he is used to adding one
    lab.until(plan, "WAITING_GATE_1", "ESCALATED")
    told = next("\n".join(e["say"]) for e in plan.log.read() if e.get("to") == "REVISING")
    assert plan.s["version"] == 2 and "a change needs no code" in told and code not in json.dumps(plan.log.read()) and code not in prompts(lab, "revise")[-1]
    gates.answer(f"/ml {plan.id} approve {code}")
    assert approved(plan) == ["v2/gate1.json"]


@pytest.mark.parametrize("words", ["{code}\n\nDecisions:\n1. Go with A", "{code} Decisions:\n1. Go with A\n{code}"])
def test_a_code_in_front_goes_to_nobody_either(lab, telegram, plan, words):
    """22:22: the code came first, so it was read as text, and went into the log and to the planner."""
    code = lab.code()
    send(f"/ml {plan.id} {words.format(code=code)}", message="9")
    lab.until(plan, "WAITING_GATE_1", "ESCALATED")
    wait_for(lambda: plan.s["version"] == 2)
    assert code not in json.dumps(plan.log.read()) and code not in prompts(lab, "revise")[-1] and "Go with A" in prompts(lab, "revise")[-1]


@pytest.mark.parametrize("words", ["approve", "defaults", "approve, except 2 A", "approve version 1"])
def test_every_yes_to_a_plan_still_needs_its_code(lab, plan, words):
    assert "6-digit code" in refused(plan, words) and "wrong" in refused(plan, f"{words} 000000")
    gates.answer(f"/ml {plan.id} {lab.code()} {words}")                                 # in front is fine too
    assert approved(plan) == ["v1/gate1.json"]


# ---- 3: approve while a question waits

@pytest.mark.parametrize("words", ["approve", "defaults", "approve, except 2 A", "Approve!"])
def test_a_plain_approve_does_not_mean_the_older_plan_while_a_question_waits(lab, waiting, words):
    code = lab.code()
    said = refused(waiting, f"{words} {code}")
    assert "Nothing is approved" in said and ASKS in said and "version 1" in said and "read their social media in secret" in said
    assert waiting.s["about"] in said and f"/ml {waiting.id} approve version 1 and your 6-digit code" in said
    bridge.check_code(code)                                                             # not used up


@pytest.mark.parametrize("words", ["yes", "ok", "no", HIS, "approve, the open version"])
def test_the_answer_to_a_question_reaches_the_planner_with_the_question(lab, waiting, words):
    change(waiting, words)
    asked = prompts(lab, "revise")[-1]
    assert waiting.s["version"] == 2 and not approved(waiting)
    assert asked.index("read their social media in secret") < asked.index(ASKS) < asked.index(f"THE PERSON'S ANSWER\n{words}")
    change(waiting, "and a shorter text please")                                        # that question is answered now
    assert ASKS not in prompts(lab, "revise")[-1]
    readable(waiting, words)


def test_the_older_plan_can_be_approved_by_its_name(lab, waiting):
    assert "6-digit code" in refused(waiting, "approve version 1")
    gates.answer(f"/ml {waiting.id} approve version 1 {lab.code()}")
    assert approved(waiting) == ["v1/gate1.json"]


def test_after_a_failed_test_of_the_plan_approve_is_asked_back_too(lab, plan):
    from meta_loop import build
    build.back_to_gate_1(plan, "a check already passes", "One of the tests proves nothing.")
    assert "Whether I repair the plan" in refused(plan, f"approve {lab.code()}")
    assert "repair the plan` and" not in message(lab, plan)                              # a repair of the plan builds nothing
    assert "you want the plan changed" in change(plan, "repair the plan") and plan.s["version"] == 2


# ---- 4: no yes to what was just advised against

YES = "Yes, with everything I recommend"


def test_a_question_does_not_list_the_older_plan_as_recommended(lab, waiting):
    text = message(lab, waiting)
    assert YES not in text and "you can still say yes" not in text and f"`/ml {waiting.id} approve`" not in text
    assert f"`/ml {waiting.id} approve version 1` and your 6-digit code" in text and "Answer" in text
    change(waiting, "yes")
    assert YES in message(lab, waiting)                                                  # the new version is recommended again


def test_a_view_against_the_plan_takes_the_yes_away(lab, plan):
    assert YES in message(lab, plan) and YES in refused(plan, "hm")
    assert cli.main(["resume", plan.id, "--recommend", "Don't say yes yet. Find out first who needs it."]) == 0
    text = message(lab, plan)
    assert YES not in text and f"`/ml {plan.id} approve version 1`" in text
    for words in ("ok", "yes", "hm", f"approve {lab.code()}"):                          # yes to what?
        said = refused(plan, words)
        assert YES not in said and f"/ml {plan.id} approve version 1" in said
    assert "Find out first who needs it" in refused(plan, f"approve {lab.code()}")
    change(plan, "then find that out first")
    assert "Find out first who needs it" in prompts(lab, "revise")[-1] and YES in message(lab, plan)


def test_a_question_from_before_this_change_counts_as_well(lab, plan):
    """A run that was asked by an older version still waits."""
    plan.to("WAITING_GATE_1", say=f"{plan.id} webshop: I have a question before I change the plan.\n\nWHAT YOU DECIDE\n{ASKS}\n\nWHAT HAPPENS NEXT\nNothing until you answer.\n\nHOW YOU ANSWER\n{YES}: `/ml {plan.id} approve` and your 6-digit code")
    assert ASKS in refused(plan, f"approve {lab.code()}")
    change(plan, HIS)
    assert ASKS in prompts(lab, "revise")[-1] and plan.s["version"] == 2


def test_the_same_from_the_phone(lab, telegram, waiting):
    send(f"/ml {waiting.id} approve {lab.code()}", message="1")
    [said] = [text for _, text in telegram() if "Nothing is approved" in text]
    assert ASKS in said and len(said) < 4000
    send(f"/ml {waiting.id} {HIS}", message="2")
    lab.until(waiting, "WAITING_GATE_1", "ESCALATED")
    wait_for(lambda: waiting.s["version"] == 2)
    assert not approved(waiting) and "waits for your answer to the plan" in "\n".join(phone.status(waiting))
