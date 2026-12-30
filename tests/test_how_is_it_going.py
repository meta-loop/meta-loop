""""sitrep plz" is a question about the progress, whatever the run is doing, and never a change of a plan."""
import pytest

from meta_loop import gates, goal, phone, run as runs
from test_phone import send, telegram  # noqa: F401  (telegram is a fixture)
from test_goal import planned, still  # noqa: F401  (still is a fixture)


@pytest.mark.parametrize("words", ["sitrep plz", "sitrep and progress update", "status?", "progress", "any updates?", "how is it going", "How's it going?", "how far are you", "where are we", "what's happening right now",
                                   "are you done yet?", "is it still running?", "ETA?", "how long will it take", "give me a quick update please", "進度？", "how are things going"])
def test_a_question_about_the_progress_is_understood(words):
    assert phone.asks(words)


@pytest.mark.parametrize("words", ["update the opening hours", "add a status page", "show the progress of an order", "update it", "approve", "ok", "yes 1", "abort", "status 123456", "please use Chinese", "report the errors to staff",
                                   "make the update faster", "is it done with the old store name? change that", "build it", "what I need is a news page for customers"])
def test_a_wish_or_an_answer_is_not_taken_for_one(words):
    assert not phone.asks(words)


@pytest.fixture
def replies(monkeypatch):
    """Only what answers his message, without the messages of the run that arrive at the same time."""
    out = []
    monkeypatch.setattr(phone, "reply", lambda text, to: out.append(text))
    return out


def test_while_it_works_he_hears_how_far_it_is(lab, still, telegram, replies, monkeypatch):
    r = planned(lab)
    gates.answer(f"/ml {r.id} approve {lab.code()}")
    assert r.state == "COMPILING"
    send(f"/ml {r.id} sitrep plz")
    assert "Step 1 of 3" in replies[-1] and "I need you" in replies[-1] and "Answer again" not in replies[-1]

    def busy(*a):
        raise gates.NotNow("busy")
    monkeypatch.setattr(gates, "answer", busy)              # any other words, while it works
    send(f"/ml {r.id} hmm that is taking ages", message="2")
    texts = replies[-2:]
    assert "Step 1 of 3" in texts[0] and "I did not use your message" in texts[1] and f"/ml {r.id} abort" in texts[1]


def test_a_plan_does_not_take_the_question_as_a_change(lab, still, telegram):
    r = planned(lab)
    send(f"/ml {r.id} sitrep and progress update")
    assert r.state == "WAITING_GATE_1" and r.s["version"] == 1 and not [e for e in r.log.read() if e["kind"] == "heard"]


@pytest.mark.parametrize("words", ["sitrep", "progress update", "how is project-a doing", "status of project-a"])
def test_without_the_name_of_a_run_the_one_that_works_answers(lab, still, telegram, replies, words):
    r = planned(lab)
    gates.answer(f"/ml {r.id} approve {lab.code()}")
    send(f"/ml {words}")
    assert r.id in replies[-1] and "Step 1 of 3" in replies[-1] and "There is no run" not in replies[-1]


def test_a_question_that_is_open_stays_open(lab, still, telegram, monkeypatch):
    r = planned(lab)
    monkeypatch.setattr(goal, "takes", lambda *a: pytest.fail("not an answer"))
    send(f"/ml {r.id} how far are you?")
    assert r.state == "WAITING_GATE_1"
