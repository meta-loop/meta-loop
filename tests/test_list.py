"""what an action still needs, what counts as a second source, texts from the owner, and a goal from the list."""
import json
import re
import shutil

import pytest

from meta_loop import blocks, bridge, fake, gates, ideas, phone, run as runs
from test_start_and_end import heard, prompts
from test_phone import newest, send, telegram, wait_for  # noqa: F401  (telegram is a fixture)
from test_plain_messages import readable
from test_ideas import HOW, advised, asked
from test_shipping import message

NEED = lambda what, by, text=False: {"what": what, "action": by, "text": text}
LIST = {"actions": [
    {"title": "Try the menus on paper with eight guests", "who": "you", "brief": "", "needs": []},
    {"title": "Show three menus for one evening", "who": "build", "brief": "Show menus.", "needs": [NEED("the result of the test on paper", 1), NEED("the menu ideas of your chef", 1, True)]},
    {"title": "Let an empty month export its header", "who": "build", "brief": "write_csv returns the header [W2].", "needs": []},
    {"title": "Let an empty month be read again", "who": "build", "brief": "read_csv returns nothing for an empty month.", "needs": [NEED("the header of an empty month", 3)]}]}


def listed(lab, actions=LIST, **kw):
    lab.script(advise=[{"actions": actions}])
    return advised(lab, **kw)


def folder(lab, r):
    return lab.root / "material" / r.id


@pytest.fixture
def still(monkeypatch):
    """Nobody drives: only what the answer itself does counts."""
    monkeypatch.setattr(runs, "start", lambda run: 0)


# ---- 4: what an action still needs

def test_every_action_says_what_it_still_needs(lab):
    r = listed(lab)
    text = message(lab, r)
    assert "1. Try the menus on paper with eight guests (for you)" in text
    assert "2. Show three menus for one evening (I can build this, but it still needs: the result of the test on paper, the menu ideas of your chef; see number 1)" in text
    assert "3. Let an empty month export its header (I can build this)" in text
    assert f"/ml {r.id} build 3" in text and f"/ml {r.id} build 2" not in text and f"/ml {r.id} done 1" in text
    readable(r, HOW)


@pytest.mark.parametrize("words", ["build 2", "goal 2", "goal 2 3"])
def test_build_and_goal_start_nothing_while_something_is_missing(lab, still, words):
    r = listed(lab)
    with pytest.raises(gates.Question) as q:
        gates.answer(f"/ml {r.id} {words}")
    text = str(q.value)
    assert "Nothing was started" in text and "the result of the test on paper" in text and "the menu ideas of your chef" in text
    assert f"/ml {r.id} done 1" in text and str(folder(lab, r)) in text and f"/ml {r.id} material" in text
    assert len(runs.all_runs()) == 1 and r.state == "ADVISED"


def test_done_counts_and_can_be_taken_back_without_a_code(lab, still):
    r = listed(lab)
    folder(lab, r).joinpath("menus.txt").write_text("Green salad, lunch: tomato soup, bread.")
    said = gates.answer(f"/ml {r.id} done 1")
    assert "2. Show three menus for one evening (I can build this)" in said
    gates.answer(f"/ml {r.id} not done 1")
    with pytest.raises(gates.Question, match="the result of the test on paper"):
        gates.answer(f"/ml {r.id} build 2")
    with pytest.raises(gates.Question, match="no number 9"):
        gates.answer(f"/ml {r.id} done 9")


def test_done_without_the_texts_is_not_enough(lab, still):
    r = listed(lab)
    said = gates.answer(f"/ml {r.id} done 1")
    assert "it still needs: the menu ideas of your chef" in said and "the result of the test on paper" not in said.split("Show three menus")[1].split("\n")[0]
    with pytest.raises(gates.Question, match="the menu ideas of your chef"):
        gates.answer(f"/ml {r.id} build 2")


def test_an_action_that_needs_another_one_can_be_built_together_with_it(lab, still):
    r = listed(lab)
    with pytest.raises(gates.Question, match="the header of an empty month"):
        gates.answer(f"/ml {r.id} build 4")
    gates.answer(f"/ml {r.id} goal 3 4")
    assert newest().s["profile"] == "goal"


def test_a_precondition_in_a_brief_has_to_be_in_the_list(lab):
    """Seen in an earlier run: the brief said "Precondition: the owner has tested the idea on paper", and the message offered "build 4"."""
    hidden = {"actions": [LIST["actions"][0], {**LIST["actions"][1], "brief": "Show menus.\n\nPrecondition: the owner has tested the idea on paper.", "needs": []}]}
    lab.script(advise=[{"actions": hidden}, {"actions": LIST}])
    r = advised(lab)
    assert "names a precondition" in prompts(lab, "advise")[-1].rsplit("could not be used", 1)[1] and "it still needs" in message(lab, r)


@pytest.mark.parametrize("needs, says", [
    (None, "needs"), ([{"what": "x"}], "needs"), ([NEED("a test", 9)], "earlier"), ([NEED("a test", 2)], "earlier"), ([NEED("a test", 0)], "earlier"), ([NEED("run `npm test`", 1)], "backtick")])
def test_a_need_that_leads_nowhere_is_refused(lab, needs, says):
    bad = {"actions": [LIST["actions"][0], {k: v for k, v in {**LIST["actions"][1], "needs": needs}.items() if v is not None}]}
    lab.script(advise=[{"actions": bad}, {"actions": LIST}])
    advised(lab)
    assert says in prompts(lab, "advise")[-1].rsplit("could not be used", 1)[1]


def old_list(lab):
    """What an earlier run has: no entry says what an action needs. Only the text of version 1 names it."""
    r = listed(lab)
    old = [{k: v for k, v in a.items() if k != "needs"} for a in LIST["actions"]]
    old[1]["brief"] = "Purpose: help.\n\nPrecondition: the owner has tested the idea on paper."
    old[2]["brief"] = "If no set approved by a chef exists, prepare a small draft set, mark it as draft and keep the help switched off until the owner approves it."
    r.to("ADVISED", actions=old)
    return r


def test_a_list_from_before_without_a_precondition_can_start(lab, still):
    """Version 2 of an earlier run: action 5 makes the drafts itself."""
    r = old_list(lab)
    assert "3. Let an empty month export its header (I can build this)" in "\n".join(phone.status(r))
    gates.answer(f"/ml {r.id} goal 3 plus the drafts also come as a page I can print")
    assert newest().s["profile"] == "goal"


def test_a_list_from_before_with_a_precondition_starts_nothing(lab, still):
    r = old_list(lab)
    with pytest.raises(gates.Question) as q:
        gates.answer(f"/ml {r.id} build 2")
    assert "the owner has tested the idea on paper" in str(q.value) and f"/ml {r.id} say for each action what it still needs" in str(q.value)
    assert len(runs.all_runs()) == 1
    gates.answer(f"/ml {r.id} say for each action what it still needs")
    assert r.state == "SYNTHESIZING"


def test_the_status_shows_the_list_as_it_is_now(lab, still):
    r = listed(lab)
    folder(lab, r).joinpath("menus.txt").write_text("Green salad, lunch: tomato soup.")
    gates.answer(f"/ml {r.id} done 1")
    text = "\n".join(phone.status(r))
    assert "2. Show three menus for one evening (I can build this)" in text and "still needs: the result" not in text


# ---- 6: texts from the owner

def test_his_texts_reach_everybody_who_plans_builds_and_reviews_word_for_word(lab):
    r = listed(lab)
    menus = "青菜沙拉，午餐：番茄湯、麵包。\nGreen salad, dinner: rice, beans."
    folder(lab, r).joinpath("menus.txt").write_text(menus)
    gates.answer(f"/ml {r.id} done 1")
    said = gates.answer(f"/ml {r.id} build 2")
    assert "menus.txt" in "\n".join(heard(newest())) and newest().id in said
    folder(lab, r).joinpath("menus.txt").write_text("changed later")
    new = lab.until(newest(), "WAITING_GATE_1", "ESCALATED")
    contract = json.loads(new.saved("v1/contract.json"))
    assert menus in contract["spec"] and contract["spec"].startswith("# Specification") and "menus.txt" in message(lab, new)
    assert menus in prompts(lab, "synth")[-1] and menus in prompts(lab, "council")[-1] and "changed later" not in contract["spec"]
    assert not any(menus in p for p in prompts(lab, "search"))
    readable(new, HOW)


def test_a_text_can_come_from_the_phone(lab, telegram):
    r = listed(lab)
    send(f"/ml {r.id} material Green salad, lunch: tomato soup.", message="7")
    send(f"/ml {r.id} material Rice bowl, dinner: miso soup.", message="8")
    texts = [f.read_text() for f in sorted(folder(lab, r).iterdir())]
    assert texts == ["Green salad, lunch: tomato soup.\n", "Rice bowl, dinner: miso soup.\n"] and r.state == "ADVISED"
    wait_for(lambda: any("2 texts" in t for _, t in telegram()))


@pytest.mark.skipif(not shutil.which("textutil"), reason="Word files are read with textutil, a part of macOS")
def test_a_word_file_is_read_and_a_picture_is_named(lab, still):
    r = listed(lab)
    f = folder(lab, r)
    (f / "menus.rtf").write_text(r"{\rtf1\ansi Green salad with tomato soup.}")
    assert ideas.texts(r)[0] == [("menus.rtf", "Green salad with tomato soup.")]
    (f / "scan.pdf").write_bytes(b"%PDF-1.4"), (f / ".DS_Store").write_bytes(b"x")
    gates.answer(f"/ml {r.id} done 1")
    with pytest.raises(gates.Question, match="cannot read scan.pdf"):
        gates.answer(f"/ml {r.id} build 2")


@pytest.mark.parametrize("old", [True, False])
def test_texts_for_an_older_list_are_used_too(lab, still, old):
    """This list is from before the rule that names what an action needs, so nothing in it says that number 5 uses the chef's menus."""
    action = {k: v for k, v in LIST["actions"][2].items() if k != "needs" or not old}
    r = listed(lab)
    r.to("ADVISED", actions=[LIST["actions"][0], action])
    folder(lab, r).mkdir(parents=True, exist_ok=True)
    (folder(lab, r) / "menus.txt").write_text("Green salad with tomato soup.")
    gates.answer(f"/ml {r.id} goal 2")
    [new] = [x for x in runs.all_runs() if x.id != r.id]
    assert ("Green salad with tomato soup." in new.saved("00_brief.md")) is old and (new.saved("00_material.md") is not None) is old


def test_a_password_or_too_much_text_does_not_go_into_a_plan(lab, still):
    r = listed(lab)
    gates.answer(f"/ml {r.id} done 1")
    f = folder(lab, r) / "menus.txt"
    f.write_text("api_key=sk-" + "a1B2" * 10)
    with pytest.raises(gates.Question, match="password"):
        gates.answer(f"/ml {r.id} build 2")
    f.write_text("shirt " * 6000)
    with pytest.raises(gates.Question, match="30,000"):
        gates.answer(f"/ml {r.id} build 2")


def test_texts_never_get_into_git():
    assert "material/" in (bridge.ROOT / ".gitignore").read_text().split("\n")


# ---- 1: several actions become one goal

def test_several_actions_become_one_goal(lab, still):
    r = listed(lab)
    said = gates.answer(f"/ml {r.id} goal 3, 4")
    new = newest()
    brief = new.saved("00_brief.md")
    assert new.s["profile"] == "goal" and new.s["sure"] and new.s["chosen"] == [r.id, 0, [3, 4]] and new.id in said and r.state == "ADVISED"
    assert "write_csv returns the header" in brief and "read_csv returns nothing" in brief and "Show menus" not in brief and "[W" not in brief
    assert "one goal" in message(lab, new) and "Let an empty month export its header" in message(lab, new) and "your code" in message(lab, new)
    with pytest.raises(gates.Question, match="already on it"):
        gates.answer(f"/ml {r.id} goal 4 and 3")
    assert len(runs.all_runs()) == 2
    readable(new, HOW)


@pytest.mark.parametrize("words, says", [("goal", "Which ones"), ("goal 1", "for you, I cannot build it"), ("goal 3 9", "no number 9"), ("build 3 4", "goal 3 4"), ("build", "Which one")])
def test_an_unclear_choice_is_asked_back(lab, still, words, says):
    r = listed(lab)
    with pytest.raises(gates.Question, match=says):
        gates.answer(f"/ml {r.id} {words}")
    assert len(runs.all_runs()) == 1


@pytest.mark.parametrize("words", ["goal 3 plus {}", "goal 3: {}", "goal 3, and also {}", "build 3 plus {}"])
def test_his_own_words_can_be_added(lab, still, words):
    r, extra = listed(lab), "The drafts must come as a page in Portuguese that I can print."
    gates.answer(f"/ml {r.id} {words.format(extra)}")
    new = newest()
    brief = new.saved("00_brief.md")
    assert brief.index("write_csv returns the header") < brief.index("WHAT THE PERSON ADDED") < brief.index(extra) < brief.index("THE RECOMMENDATION")
    assert extra in message(lab, new) and extra in new.s["own"] and new.s["profile"] == ("goal" if words.startswith("goal") else "standard")


def test_words_behind_a_number_that_add_nothing_clearly_are_asked_back(lab, still):
    r = listed(lab)
    with pytest.raises(gates.Question, match="goal 3 plus"):
        gates.answer(f"/ml {r.id} goal 3 is too big for me, make it smaller")
    assert len(runs.all_runs()) == 1 and r.state == "ADVISED"


def test_a_sentence_that_begins_with_goal_is_a_correction(lab, still):
    r = listed(lab)
    gates.answer(f"/ml {r.id} goal is more visits to the store, not more sales")
    assert r.state == "SYNTHESIZING" and len(runs.all_runs()) == 1


def test_a_goal_can_start_from_an_idea_on_the_phone(lab, telegram, still):
    send("/ml goal export and read every month without errors")
    r = newest()
    assert r.s["profile"] == "goal" and r.s["reply_to"] and not r.s.get("sure")
    send("/ml", message="2")
    assert "`/ml goal`" in telegram()[-1][1]


# ---- 5: what counts as a second source

def fact(*sources, who="one blogger", where="Portugal"):
    with pytest.MonkeyPatch.context() as m:
        m.setenv("META_LOOP_OFFLINE", "1")
        return ideas.sources_checked({"facts": [{"fact": "x", "who": who, "where": where, "sources": list(sources)}], "not_found": []})["facts"][0]["independent"]


def test_a_source_about_other_people_or_another_place_does_not_count():
    s = lambda host, who="one blogger", where="Portugal", whole=True: {**fake.SOURCE(host), "who": who, "where": where, "whole": whole}
    assert fact(s("blog.pt"), s("paper.pt", " One  Blogger ", "portugal")) == 2
    assert fact(s("blog.pt"), s("vogue.sg", "a model from Los Angeles", "USA")) == 1
    assert fact(s("blog.pt"), s("vogue.sg", where="Singapore")) == 1
    assert fact(s("blog.pt"), s("leeds.ac.uk", whole=False)) == 1                      # it says a part of the sentence


EARLIER = {"web": {"facts": [
    {"number": "W2", "agrees": True, "fact": "A model from Los Angeles says that sizes do not fit.", "who": "a model", "where": "USA", "sources": [{**fake.SOURCE("vogue.sg"), "who": "a model", "where": "USA", "whole": True}]},
    {"number": "W2", "agrees": True, "fact": "Heavier cotton lasts longer.", "who": "47 T-shirts", "where": "United Kingdom", "sources": [{**fake.SOURCE("leeds.ac.uk"), "who": "47 T-shirts", "where": "United Kingdom", "whole": False}]}], "not_found": []}}


def test_the_second_search_of_an_earlier_run_confirms_nothing_any_more(lab):
    lab.script(check=[EARLIER])
    r = advised(lab)
    text, report = message(lab, r), (r.dir / "report.md").read_text()
    assert "by hand (not confirmed, 2024)" in text and "contradicts" not in report
    assert "so it does not count" in next(x for x in report.split("\n") if x.startswith("- vogue.sg"))
    asked_ = prompts(lab, "check")[0]
    assert "small shops" in asked_ and "Portugal" in asked_                           # it knows whom and which place the fact is about


def test_a_page_about_somewhere_else_is_no_contradiction_either(lab):
    other = json.loads(json.dumps(EARLIER))
    other["web"]["facts"][0]["agrees"] = False
    lab.script(check=[other])
    r = advised(lab)
    assert "contradicts" not in (r.dir / "report.md").read_text() and len(prompts(lab, "advise")) == 1


def test_second_sources_from_before_this_change_do_not_count(lab):
    r = advised(lab)
    first = json.loads(r.saved("02_council/web.json"))
    old = lambda s: {k: v for k, v in s.items() if k not in ("who", "where", "whole")}
    first["facts"] = [{**old(f), "sources": [old(s) for s in f["sources"]]} for f in first["facts"]]
    r.save("02_council/web.json", json.dumps(first))
    twice = json.loads(json.dumps(first))
    twice["facts"][1]["sources"].append({**old(fake.SOURCE("vogue.sg")), "state": "seen"})
    twice["facts"][1]["independent"] = 2
    r.save(ideas.TWICE, json.dumps(twice))
    assert [f["independent"] for f in ideas.web(r)["facts"]] == [2, 1]


@pytest.mark.parametrize("bad", ["who", "where", "whole"])
def test_a_source_says_whom_and_which_place_it_speaks_about(bad):
    f = json.loads(json.dumps(fake.WEB["facts"][0]))
    del f["sources"][0][bad]
    with pytest.raises(blocks.Malformed, match=bad):
        ideas.read_web(fake.block("WEB_JSON", {"facts": [f], "not_found": []}))


@pytest.mark.parametrize("text, spoken", [
    ("The problems are from one blogger [W2] [W1]. Test first.", "The problems are from one blogger (not confirmed, 2026). Test first."),
    ("Others charge money [W1], and most work by hand [W2].", "Others charge money, and most work by hand (not confirmed, 2026)."),
    ("Others charge money [W1]. Most work by hand [W2].", "Others charge money (2 sources, 2026). Most work by hand (not confirmed, 2024)."),
    ("It costs approx. 250 dollars [W1], e.g. in shops [W1].", "It costs approx. 250 dollars, e.g. in shops (2 sources, 2026).")])
def test_one_sentence_gets_one_label(lab, text, spoken):
    assert ideas.spoken(advised(lab), text) == spoken


def test_the_searchers_are_told_the_rule():
    for name in ("web_search", "web_check"):
        text = (bridge.ROOT / "prompts" / f"{name}.md").read_text()
        assert all(re.search(rf'"{k}"', text) for k in ("who", "where", "whole")) and "same people" in text
