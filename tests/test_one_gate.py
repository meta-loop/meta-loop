"""One gate for a job, routine problems are solved without him, and what he says once is kept."""
import json

import pytest

from meta_loop import blocks, council, fake, gates, goal, ideas, outbox, plain, run as runs, ship, trial, waits
from test_start_and_end import on_github_later, prompts
from test_plain_messages import readable
from test_checks import NEW, OTHER, UNIT, WORDS, check, npm, plan, planned, shop  # noqa: F401  (shop is a fixture)
from test_goal import driven, still  # noqa: F401  (still is a fixture)
from test_one_yes import PASSED, settings
from test_shipping import DONE, GATE_2, github, message, say  # noqa: F401  (github is a fixture)

EASY = [{**d, "matters": False} for d in fake.META["decisions"]]


def again(r):
    return [e for e in r.log.read() if e["kind"] == "again"]


def steps(monkeypatch, r, *outcomes):
    left = list(outcomes)

    def f(run):
        if (e := left.pop(0)) is None:
            return run.to("ABORTED")
        raise e
    monkeypatch.setitem(runs.STEPS, r.state, f)
    monkeypatch.setenv("META_LOOP_MAX_WAIT", "0.01")
    runs.drive(r)
    return left


# ---- routine problems

def test_a_hiccup_is_tried_five_times_with_longer_waits_and_one_short_note(lab, monkeypatch):
    r = lab.run()
    assert not steps(monkeypatch, r, *[runs.Stop("no line", "GitHub did not answer.", again=300)] * 4, None) and r.state == "ABORTED"
    assert [e["wait"] for e in again(r)] == [300, 600, 1200, 2400] and [bool(e["say"]) for e in again(r)] == [True, False, False, False]
    [note] = again(r)[0]["say"]
    assert "I try it again by myself" in note and "You need not do anything" in note and "HOW YOU ANSWER" not in note


def test_after_five_tries_he_is_asked(lab, monkeypatch):
    r = lab.run()
    assert len(steps(monkeypatch, r, *[runs.Stop("no line", again=300)] * 5, None)) == 1
    assert r.state == "ESCALATED" and "5 times by myself" in message(lab, r) and "WHAT THIS IS FOR" in message(lab, r)


def test_an_accident_is_tried_once_more_and_a_mistake_is_not_repeated_for_ever(lab, monkeypatch):
    r = lab.run()
    assert len(steps(monkeypatch, r, ValueError("odd"), ValueError("odd"), None)) == 1 and r.state == "ESCALATED" and len(again(r)) == 1


def test_a_deploy_is_never_repeated(lab, monkeypatch):
    r = lab.run()
    r.to("SHIPPING", ship="deploy")
    assert len(steps(monkeypatch, r, runs.Stop("no line", again=300), None)) == 1 and r.state == "ESCALATED"


def test_a_limit_gives_way_four_times_and_then_he_is_asked(lab, monkeypatch):
    r = lab.run()
    stop = runs.Stop("4 requests", "This takes more than planned.", question={"kind": "usage"})
    assert len(steps(monkeypatch, r, *[stop] * 5, None)) == 1 and r.state == "ESCALATED" and r.s["more"] == runs.MORE == 4
    notes = [t for e in r.log.read() if e.get("say") for t in e["say"] if "and I go on" in t]
    assert len(notes) == 4 and "at most 4" in notes[0]


# ---- ten minutes

@pytest.fixture
def clock(monkeypatch):
    now = {"ahead": 0}
    real = waits.time.time
    monkeypatch.setattr(waits.time, "time", lambda: real() + now["ahead"])
    monkeypatch.setattr(runs, "start", lambda run: None)
    return lambda minutes: now.update(ahead=minutes * 60)


def shown(lab, *checks, decisions=EASY, **kw):
    lab.script(synth=[{"plan": plan(UNIT, *checks, **kw), "meta": {"decisions": decisions}}])
    r = lab.run(profile="quick")
    runs.drive(r)
    assert r.state == "WAITING_GATE_1", r.s
    outbox.deliver(r)
    return r


def test_a_plan_without_an_answer_begins_after_ten_minutes_on_a_separate_copy(shop, clock):
    r = shown(shop)
    assert "If I hear nothing for 10 minutes, I start building it on a separate copy" in message(shop, r)
    clock(9)
    runs.tick()
    assert r.state == "WAITING_GATE_1"
    before = shop.git("rev-parse", "main")
    clock(11)
    runs.tick()
    gate = json.loads((r.dir / "v1/gate1.json").read_text())
    assert r.state == "COMPILING" and gate["alone"] and gate["answer"] == "nobody answered" and not gate["merge"] and not r.s["auto_pr"]
    assert "I heard nothing, so I start building" in message(shop, r)
    clock(0)
    runs.drive(r)
    assert r.state == "WAITING_GATE_2" and shop.git("rev-parse", "main") == before, (r.s, message(shop, r))
    readable(r)


@pytest.mark.parametrize("checks, decisions, why", [
    ([], fake.META["decisions"], "one of the choices above decides the direction"),
    ([OTHER], EASY, "it needs commands that are not the project's own")])
def test_what_needs_him_waits_as_long_as_it_takes(shop, clock, checks, decisions, why):
    r = shown(shop, *checks, decisions=decisions)
    assert why in message(shop, r) and "If I hear nothing" not in message(shop, r)
    clock(300)
    runs.tick()
    assert r.state == "WAITING_GATE_1" and not (r.dir / "v1/gate1.json").exists()


def test_a_change_of_how_it_is_installed_or_tested_waits(shop, clock):
    r = shown(shop, tasks=[{**fake.PLAN["tasks"][0], "checks": ["empty-month"], "owns": ["src/export.py", "tests/test_empty_month.py", "package.json"]}])
    assert "it changes how the project is installed or tested" in message(shop, r)
    clock(300)
    runs.tick()
    assert r.state == "WAITING_GATE_1"


def test_it_waits_if_the_message_did_not_reach_him_or_something_newer_was_asked(shop, clock, monkeypatch):
    r = shown(shop)
    clock(11)
    with monkeypatch.context() as m:
        m.setattr(outbox, "pending", lambda run: ["a message"])
        runs.tick()
    assert r.state == "WAITING_GATE_1"
    gates.recommend(r, "Look at the plan first please, something is odd.")
    outbox.deliver(r)
    clock(30)
    runs.tick()
    assert r.state == "WAITING_GATE_1"


def test_switched_off_every_plan_waits(shop, clock, monkeypatch):
    monkeypatch.setattr(waits, "minutes", lambda: 0)
    r = shown(shop)
    assert "If I hear nothing" not in message(shop, r)
    clock(300)
    runs.tick()
    assert r.state == "WAITING_GATE_1"


def begun(lab, clock):
    r = shown(lab)
    clock(11)
    runs.tick()
    assert r.state == "COMPILING", r.s
    clock(0)
    return r


def test_one_yes_at_the_end_is_enough(shop, github, clock):
    settings(shop, "auto_merge: true")
    shop.git("push", "-q", "origin", "main")
    on_github_later(shop, PASSED)
    r = begun(shop, clock)
    runs.drive(r)
    text = message(shop, r)
    assert r.state == "WAITING_GATE_2" and "May it go into the project?" in text and "the only yes that I need" in text and f"{r.id} draft" not in text and not github(), (r.s, text)
    with pytest.raises(gates.Question, match="6-digit"):
        gates.answer(f"/ml {r.id} merge", "direct")
    say(shop, r, "merge", carrier="direct")
    runs.drive(r)
    assert r.state == "SHIPPED" and r.s["merged"] and github()[0]["state"] == "MERGED", (r.s, message(shop, r))


def test_a_yes_that_comes_while_it_builds_counts_for_the_whole_job(shop, github, clock):
    settings(shop, "auto_merge: true")
    shop.git("push", "-q", "origin", "main")
    on_github_later(shop, PASSED)
    r = begun(shop, clock)
    with pytest.raises(gates.Question, match="6-digit"):
        gates.answer(f"/ml {r.id} approve")
    assert "already going on" in gates.answer(f"/ml {r.id} approve {shop.code()}")
    runs.drive(r)
    assert r.state == "SHIPPED" and r.s["merged"], (r.s, message(shop, r))


def test_without_a_yes_nothing_leaves_the_mac(shop, github, clock):
    shop.git("push", "-q", "origin", "main")
    r = begun(shop, clock)
    runs.drive(r)
    assert r.state == "WAITING_GATE_2" and not github() and f"{r.id} draft" in message(shop, r), r.s


# ---- his yes stays

def yes_then(shop, second, **more):
    """He says yes to a plan with a check that cannot work, and this is what the repair brings."""
    bad = check("rows", "regression", ["python3", "tests/existing/nothing.py"])
    r = planned(shop, plan(UNIT, bad), {"plan": second, "changed": ["One test is run in another way."], **more})
    gates.REPLIES["WAITING_GATE_1"](r, "approve", shop.code(), "model")
    runs.drive(r)
    return r


def test_a_repaired_plan_needs_no_second_yes(shop):
    r = yes_then(shop, plan(UNIT))
    gate = json.loads((r.dir / "v2/gate1.json").read_text())
    assert r.state == "WAITING_GATE_2" and r.s["version"] == 2 and gate["answer"] == "carried over from version 1" and gate["files"], (r.s, message(shop, r))
    [note] = [t for e in r.log.read() if e.get("say") for t in e["say"] if "I repaired the plan and go on" in t]
    assert "your yes still counts" in note and "One test is run in another way." in note and "HOW YOU ANSWER" not in note


@pytest.mark.parametrize("second, more", [
    (plan(UNIT, OTHER), {}),                                                    # a command that he has not seen
    (plan(UNIT, goal="Something else entirely"), {}),
    (plan(UNIT, protected=[]), {}),
    (plan(UNIT), {"meta": {"decisions": [{**fake.META["decisions"][0], "default": "B"}]}})])
def test_another_aim_a_new_command_or_a_new_choice_is_asked(shop, second, more):
    r = yes_then(shop, second, **more)
    assert r.state == "WAITING_GATE_1" and r.s["version"] == 2 and not (r.dir / "v2/gate1.json").exists(), r.s


def test_a_change_that_he_wants_takes_the_old_yes_away(shop):
    r = yes_then(shop, plan(UNIT, OTHER))
    shop.script(revise=[{"plan": plan(UNIT)}])
    gates.REPLIES["WAITING_GATE_1"](r, "leave the rows out please", None, "model")
    assert not r.s["yes"]
    runs.drive(r)
    assert r.state == "WAITING_GATE_1" and r.s["version"] == 3


# ---- what he says without being asked

SAID = "please keep the old column names"


def test_what_he_says_before_the_plan_is_in_the_plan(lab):
    r = lab.run(profile="quick")
    r.to("SYNTHESIZING", round=1)
    assert gates.while_working(r, SAID, None, "model") == []        # another AI speaks for nobody
    assert "I have noted that" in "\n".join(gates.while_working(r, SAID, None, "telegram"))
    r.save("00_repo_context.md", "x")
    runs.drive(r)
    assert r.state == "WAITING_GATE_1" and r.s["version"] == 2 and SAID in prompts(lab, "revise")[0] and r.s["folded"] == 1, r.s
    assert not council.decisions(r)                 # it stands in the plan now


def test_what_he_says_while_it_builds_is_a_decision_that_the_reviewer_checks(lab):
    r = lab.run(profile="quick")
    runs.drive(r)
    gates.REPLIES["WAITING_GATE_1"](r, "approve", lab.code(), "model")
    said = gates.while_working(r, SAID, None, "telegram")
    assert "WHAT YOU WROTE" in "\n".join(said) and council.decisions(r) == [SAID]
    runs.drive(r)
    assert r.state == "WAITING_GATE_2" and f"DECISION 1: {SAID}" in prompts(lab, "review")[0], r.s


@pytest.mark.parametrize("words", ["merge", "retry", "approve version 1", "hm", "merge it right now"])
def test_a_command_or_a_sound_is_not_kept(lab, words):
    r = lab.run(profile="quick")
    r.to("EXECUTING", version=1)
    assert gates.while_working(r, words, None, "telegram") == [] and not council.words_said(r)


def test_nothing_is_kept_when_the_last_review_has_begun(lab):
    r = lab.run(profile="quick")
    for state in ("VERIFYING", "SHIPPING", "WATCHING"):
        r.to(state, version=1)
        assert gates.while_working(r, SAID, None, "telegram") == []


def test_the_planner_of_a_goal_reads_it_too(lab, still):
    r = driven(lab)
    r.log.append("word", text=SAID, carrier="telegram", say=[])
    assert council.decisions(r)[-1] == SAID


# ---- only what changed, and what it is about

def test_a_new_version_shows_only_what_changed(lab):
    r = lab.run(profile="quick")
    runs.drive(r)
    first = message(lab, r)
    lab.script(revise=[{"summary": fake.SUMMARY.replace("Somebody may take an empty file for a mistake.", "Nothing that I know of."), "changed": ["The risk is gone."]}])
    gates.REPLIES["WAITING_GATE_1"](r, "there is no risk in that", None, "model")
    runs.drive(r)
    top, details = message(lab, r).split("\nDETAILS\n")
    assert "WHAT YOU GET" in first and "WHAT YOU GET" not in top and "Nothing that I know of." in top and "The risk is gone." in top and plain.REST in top
    assert "WHAT YOU GET" in details and "An empty month gives them a file they can open." in details and "THE FULL PLAN" in details and "An empty month exports the header row." in details


def test_a_corrected_idea_shows_only_what_changed(lab):
    r = lab.run()
    runs.drive(r)
    lab.script(frame=["answer", {"idea": fake.IDEA.replace("Importers expect a header.", "The bookkeeper reads it.")}])
    gates.REPLIES["WAITING_IDEA"](r, "the bookkeeper reads it", None, "model")
    runs.drive(r)
    top = message(lab, r).split("\nDETAILS\n")[0]
    assert "The bookkeeper reads it." in top and "WHAT YOU GET" not in top and plain.REST in top


# ---- the internet

def test_a_build_looks_up_what_it_needs_and_he_sees_the_searches_first(lab):
    lab.script(frame=[{"look_up": fake.LOOK_UP}])
    r = lab.run()
    runs.drive(r)
    assert "WHAT I LOOK UP ON THE INTERNET" in message(lab, r) and fake.LOOK_UP["look_up"][0] in message(lab, r)
    runs.drive(lab.confirm(r))
    assert r.state == "WAITING_GATE_1" and "LOOKED UP ON THE INTERNET" in prompts(lab, "synth")[0] and "US$250" in prompts(lab, "council")[0], r.s


def test_a_build_goes_on_without_the_internet_and_says_what_is_missing(lab):
    lab.script(frame=[{"look_up": fake.LOOK_UP}], search=["bad"])
    r = lab.run()
    runs.drive(r)
    runs.drive(lab.confirm(r))
    assert r.state == "WAITING_GATE_1" and "nobody could look this up" in prompts(lab, "synth")[0], r.s


def test_a_build_that_would_give_something_away_is_refused(lab):
    lab.script(frame=[{"look_up": {"look_up": ["Who is owner@example.com?"], "ask": []}}, "answer"])
    r = lab.run()
    runs.drive(r)
    assert r.state == "WAITING_IDEA" and "owner@example.com" not in message(lab, r)


def test_sources_of_one_kind_need_a_reason():
    one = {**fake.WEB, "facts": [fake.WEB["facts"][0] | {"sources": [fake.SOURCE("a-tool.com")]}]}
    read = lambda **more: ideas.varied(ideas.read_web(fake.block("WEB_JSON", {**one, **more})))
    with pytest.raises(blocks.Malformed, match="three kinds"):
        read()
    read(narrow="I looked for studies and news and found none.")
    ideas.varied(ideas.read_web(fake.block("WEB_JSON", fake.WEB)))
    with pytest.raises(blocks.Malformed, match="needs kind"):
        ideas.varied(ideas.read_web(fake.block("WEB_JSON", {**one, "facts": [one["facts"][0] | {"sources": [{**fake.SOURCE("a-tool.com"), "kind": "blog"}]}]})))


def test_a_failure_that_eats_the_limit_is_named_instead_of_the_limit(lab, monkeypatch):
    r = lab.run()
    broken, limit = runs.Stop("codex: crash", "Codex does not start.", "look at Codex first", again=300), runs.Stop("4 requests", question={"kind": "usage"})
    assert len(steps(monkeypatch, r, broken, broken, limit, None)) == 1 and r.state == "ESCALATED" and not r.s.get("more")
    assert "Codex does not start." in message(lab, r) and "look at Codex first" in message(lab, r) and r.s["question"] is None
