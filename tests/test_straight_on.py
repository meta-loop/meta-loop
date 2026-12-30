"""from the ok to an idea straight on to a plan. The code for the plan stays."""
import pytest

from meta_loop import gates, ideas, run as runs
from test_phone import newest
from test_plain_messages import readable
from test_list import LIST, NEED, listed, still  # noqa: F401  (still is a fixture)
from test_ideas import HOW, asked
from test_shipping import message

YOURS = {"actions": [{"title": "Ask eight guests", "who": "you", "brief": "", "needs": []},
                     {"title": "Show three menus", "who": "build", "brief": "Show menus.", "needs": [NEED("what the guests said", 1)]}]}


def straight(lab, actions=LIST, words="ok, build it"):
    lab.script(advise=[{"actions": actions}])
    r = asked(lab)
    said = gates.answer(f"/ml {r.id} {words}")
    runs.drive(r)
    assert r.state == "ADVISED", r.s
    return r, said


@pytest.mark.parametrize("words", ["ok, build it", "ok and then build", "OK build it.", "okay, codex leads, and build it"])
def test_one_ok_leads_to_a_plan_for_everything_that_can_start(lab, still, words):
    r, said = straight(lab, words=words)
    new = newest()
    assert len(runs.all_runs()) == 2 and new.id != r.id
    assert new.s["profile"] == "goal" and new.s["sure"] and new.s["chosen"] == [r.id, 0, [3, 4]]    # not 2: it waits for something only he can do
    assert "Only your yes to that plan" in said
    text = "\n".join(e for x in r.log.read() if x["kind"] == "state" for e in x["say"])
    assert "I now plan numbers 3 and 4 as one goal" in text and "only your yes with a code starts the work" in text
    assert f"/ml {r.id} goal 3" not in text and f"/ml {r.id} build 3" not in text


def test_the_plan_still_waits_for_his_code(lab, still):
    straight(lab)
    new = newest()
    runs.drive(new)
    assert new.state == "WAITING_GATE_1"
    with pytest.raises(gates.Question):
        gates.answer(f"/ml {new.id} approve")
    assert new.state == "WAITING_GATE_1"


def test_a_single_action_is_an_ordinary_run(lab, still):
    straight(lab, {"actions": LIST["actions"][:3]})
    assert newest().s["profile"] == "standard" and newest().s["chosen"][2] == 3


def test_an_ordinary_ok_still_stops_at_the_recommendation(lab, still):
    r = listed(lab)
    assert len(runs.all_runs()) == 1 and "Nothing until you answer" in message(lab, r)


def test_nothing_that_can_be_built_says_so_and_starts_nothing(lab, still):
    r, _ = straight(lab, YOURS)
    assert len(runs.all_runs()) == 1
    assert "nothing here can be built yet. Nothing until you answer" in message(lab, r)
    readable(r, HOW)


def test_a_crash_after_the_start_does_not_start_it_twice(lab, still, monkeypatch):
    real = ideas.build

    def dies(*a):
        real(*a)
        raise KeyboardInterrupt
    lab.script(advise=[{"actions": LIST}])
    r = asked(lab)
    gates.answer(f"/ml {r.id} ok, build it")
    monkeypatch.setattr(ideas, "build", dies)
    with pytest.raises(KeyboardInterrupt):
        runs.drive(r)
    assert r.state == "HANDING_OVER" and len(runs.all_runs()) == 2
    monkeypatch.setattr(ideas, "build", real)
    runs.drive(r)
    assert r.state == "ADVISED" and len(runs.all_runs()) == 2


def test_a_later_correction_does_not_start_another_one(lab, still):
    r, _ = straight(lab)
    lab.script(advise=[{"actions": LIST}])
    gates.answer(f"/ml {r.id} please leave out the paper test")
    runs.drive(r)
    assert r.state == "ADVISED" and len(runs.all_runs()) == 2


def test_an_idea_to_build_takes_the_words_as_a_plain_ok(lab, still):
    r = lab.run()
    runs.drive(r)
    gates.answer(f"/ml {r.id} ok, build it")
    assert r.state == "COUNCIL_R1" and "then_build" not in r.s
