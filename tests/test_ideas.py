"""A question instead of a build."""
import json
import re
import urllib.error

import pytest

from meta_loop import blocks, bridge, cli, council, fake, gates, ideas, outbox, phone, plain, run as runs, ship
from test_start_and_end import heard, prompts, states
from test_phone import CHAT, newest, send, telegram, wait_for  # noqa: F401  (telegram is a fixture)
from test_plain_messages import readable, top
from test_shipping import message, say

HOW = "Should we sell exports for empty months, and to whom?"


def asked(lab, brief=HOW, **kw):
    r = lab.run(brief=brief, profile="ideas", **kw)
    runs.drive(r)
    return r


def advised(lab, **kw):
    r = asked(lab, **kw)
    runs.drive(lab.confirm(r))
    assert r.state == "ADVISED", r.s
    return r


def calls(lab):
    return [json.loads(x) for x in (lab.fake / "calls.log").read_text().splitlines()]


# ---- the whole way

def test_from_the_question_to_one_short_recommendation(lab):
    r = asked(lab)
    first = message(lab, r)
    assert r.state == "WAITING_IDEA" and "What do bookkeepers in Portugal pay for export tools?" in first and "sees nothing of your project" in first
    assert "6-digit" not in first and f"/ml {r.id} ok" in first
    runs.drive(lab.confirm(r))
    assert states(r) == ["INIT", "FRAMING", "WAITING_IDEA", "RESEARCH", "COUNCIL_R1", "SYNTHESIZING", "CHECKING", "SYNTHESIZING", "ADVISED"]
    assert lab.calls()[:2] == ["claude:question", "claude:search"] and lab.calls()[-2:] == ["claude:advise", "claude:check"] and len(lab.calls()) == 7
    [text] = lab.said(r)
    order = [text.index(h.upper()) for h in (*ideas.ADVICE, "What to do", "What happens next", "How you answer")]
    assert order == sorted(order) and len(text) < 3400 and "Exactly" not in text
    assert "1. Ask five shops how they export today (for you)\n2. Let an empty month export its header (I can build this)" in text
    assert "US$250 a month (2 sources, 2026)" in text and "by hand (not confirmed, 2024)" in text and "[W" not in text
    assert "report.md" in text and "http" not in text
    readable(r, HOW)


def test_the_report_has_every_source_and_stays_out_of_the_project(lab):
    before = lab.git("status", "--porcelain"), lab.git("for-each-ref")
    r = advised(lab)
    report = (r.dir / "report.md").read_text()
    for needed in ("https://a-tool.com/prices", "2026-11-03", "https://news.com.au/prices", "not confirmed", "Looked up on 20", "How many shops there are.", HOW, "write_csv", "What do bookkeepers in Portugal pay"):
        assert needed in report, needed
    assert (lab.git("status", "--porcelain"), lab.git("for-each-ref")) == before and not list(lab.repo.rglob("report.md"))


def test_nothing_is_built_and_no_commands_are_asked_for(lab):
    r = advised(lab)
    assert not (r.dir / "harness").exists() and not list(r.dir.glob("v*")) and not [c for c in lab.calls() if c.endswith(("work", "synth"))]


# ---- 4: what leaves this Mac

def test_the_ai_with_the_internet_gets_the_questions_and_nothing_else(lab):
    advised(lab, brief="Should Projekt Morgenrot sell exports?")
    [search], [start] = prompts(lab, "search"), [c for c in calls(lab) if c["who"].endswith("search") and c["event"] == "start"]
    assert "1. What do bookkeepers in Portugal pay" in search
    for secret in ("Morgenrot", "src/export.py", "write_csv", "empty month", "project-a", str(lab.repo)):
        assert secret not in search, secret
    assert start["files"] == [] and not start["history"]
    assert all(c["files"] for c in calls(lab) if c["who"].endswith(("council", "advise")))          # the others have the project


@pytest.mark.parametrize("question, says", [
    ("What does write_csv cost elsewhere?", "write_csv"), ("Who else has src/export.py?", "src/export.py"), ("Is 1,280 members a lot for a shop?", "1,280"), ("Is US$90 cheap for this?", "US$90"),
    ("Is a conversion of 3.5% good?", "3.5%"), ("Who is jane@shop.example?", "jane@shop.example"), ("Whose number is +852 9123 4567?", "phone"), ("Who uses sk-" + "a1B2" * 6 + "?", "secret key")])
def test_a_private_search_is_refused_by_code(lab, question, says):
    lab.script(question=[{"look_up": {"look_up": [question], "ask": []}}, "answer"])
    r = asked(lab)
    assert r.state == "WAITING_IDEA" and says in prompts(lab, "question")[-1].rsplit("could not be used", 1)[1]
    assert question not in message(lab, r)


@pytest.mark.parametrize("fine", ["What do haircuts cost in Portugal in 2026?", "What do IKEA and MUJI offer students?", "Which loyalty programmes do book shops run?"])
def test_general_words_and_public_names_are_fine(fine):
    assert not ideas.private(fine, "")


def test_a_search_that_would_give_something_away_is_a_question_to_the_owner(lab):
    lab.script(question=[{"look_up": {"look_up": [], "ask": [{"search": "Who else plans a shop called Morgenrot?", "reveals": "that you plan this shop."}]}}])
    r = asked(lab)
    text = message(lab, r)
    assert "WHAT I WOULD HAVE TO ASK YOU FIRST" in text and "Morgenrot" in text and "I leave this out, unless you answer" in text
    runs.drive(lab.confirm(r))
    assert r.state == "ADVISED" or "W1" in r.s["why"]
    assert not [c for c in lab.calls("start") if c.endswith("search")]               # an ok does not allow it


def test_what_the_owner_allows_in_a_correction_may_be_searched(lab):
    r = asked(lab)
    lab.script(question=[{"look_up": {"look_up": ["Is US$90 cheap for this?"], "ask": []}}])
    gates.answer(f"/ml {r.id} you may search for US$90")
    lab.until(r, "WAITING_IDEA", "ESCALATED")
    assert "Is US$90 cheap for this?" in message(lab, r) and "version 2" in message(lab, r)


def test_the_real_web_commands_cannot_read_files():
    cfg = bridge.load_yaml((bridge.ROOT / "config" / "council.yaml").read_text())
    for name in cfg["search"]:
        web = cfg["members"][name]["web"]
        assert not {"Read,Glob,Grep", "--sandbox", "--add-dir"} & set(web) and web[0] == cfg["members"][name]["run"][0]
    claude, codex = cfg["members"]["claude"]["web"], cfg["members"]["codex"]["web"]
    assert claude[claude.index("--tools") + 1] == "WebSearch,WebFetch" and {"--safe-mode", "--restricted"} <= set(claude)
    assert 'web_search="live"' in codex and "apps" in codex and [a for a in codex if "permissions.council" in a] == [a for a in cfg["members"]["codex"]["run"] if "permissions.council" in a]
    assert all("WebSearch" not in str(m["run"]) and "live" not in str(m["run"]) for m in cfg["members"].values())     # whoever sees the project has no internet


# ---- 5: sources

def test_two_sources_count_only_if_they_do_not_repeat_each_other():
    s, f = fake.SOURCE, lambda *sources: ideas.sources_checked({"facts": [{"fact": "x", "who": "small shops", "where": "Portugal", "sources": list(sources)}], "not_found": []})["facts"][0]["independent"]
    with pytest.MonkeyPatch.context() as m:
        m.setenv("META_LOOP_OFFLINE", "1")
        assert f(s("a.com"), s("b.com")) == 2 and f(s("a.com")) == 1
        assert f(s("www.a.com"), s("shop.a.com", "somebody else")) == 1             # one owner
        assert f(s("a.com", "The Office"), s("b.com", "the office ")) == 1          # two reports of one study
        assert f(s("x.com.au"), s("y.com.au")) == 2


def test_code_opens_every_source(monkeypatch):
    pages = {"https://a.com/prices": "US$1 500 " + "x " * 3000, "https://b.com/prices": "nothing " + "x " * 3000, "https://d.com/prices": "<script>" + "x " * 3000 + "</script>Please switch on JavaScript"}

    class Page:
        def __init__(self, text): self.text, self.headers = text, self
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self, n): return self.text.encode()
        def get_content_type(self): return "text/html"

    def open_(self, request, timeout):
        url = request.full_url
        if url not in pages:
            raise urllib.error.HTTPError(url, 404 if "gone" in url else 403, "no", {}, None)
        return Page(pages[url])
    monkeypatch.delenv("META_LOOP_OFFLINE", raising=False)
    monkeypatch.setattr(ideas, "public", lambda url: None)
    monkeypatch.setattr(ideas.urllib.request.OpenerDirector, "open", open_)
    s = fake.SOURCE
    out = ideas.sources_checked({"facts": [{"fact": "It costs 1500 dollars.", "who": "small shops", "where": "Portugal", "sources": [s("a.com"), s("b.com"), s("c.com"), s("d.com"), s("gone.com")]}, {"fact": "Made up.", "sources": [s("gone.com")]}], "not_found": []})
    assert [x["state"] for x in out["facts"][0]["sources"]] == ["seen", "differs", "unchecked", "unchecked"] and out["facts"][0]["independent"] == 3
    assert len(out["facts"]) == 1 and "Made up." in out["not_found"][0]


@pytest.mark.parametrize("fact, page, same", [("7,518,300 people", "7 518 300 at mid-2026", True), ("US$1,500", "1.500", True), ("1500", "2,500", False), ("in 2026", "nothing", False), ("US$1,500.50", "1500.50", True)])
def test_the_same_number_is_found_however_it_is_written(fact, page, same):
    """Seen on a real page of the Portugal government: 7 518 300."""
    assert bool(ideas.numbers(fact) & ideas.numbers(page)) is same


@pytest.mark.parametrize("url", ["http://127.0.0.1:8080/x", "http://localhost/x", "http://192.168.1.1/", "http://169.254.169.254/latest", "http://[::1]/", "file:///etc/hosts"])
def test_an_address_never_leads_into_this_mac(url):
    with pytest.raises(PermissionError):
        ideas.public(url)
    with pytest.raises(PermissionError):
        ideas.OnlyPublic().redirect_request(None, None, 302, "", {}, url)


@pytest.mark.parametrize("bad, says", [
    ({"facts": [{"fact": "x", "sources": []}]}, "at least one source"), ({"facts": [{"fact": "x", "who": "x", "where": "y", "sources": [{**fake.SOURCE("a.com"), "date": "last week"}]}]}, "YYYY-MM-DD"),
    ({"facts": [{"fact": "x", "who": "x", "where": "y", "sources": [{**fake.SOURCE("a.com"), "url": "a.com"}]}]}, "url"), ({"not_found": []}, "facts")])
def test_a_fact_without_a_source_or_a_date_is_refused(bad, says):
    with pytest.raises(blocks.Malformed, match=re.escape(says)):
        ideas.read_web(fake.block("WEB_JSON", bad))


@pytest.mark.parametrize("why, says", [("Others charge US$900 a month.", "US$900"), ("Others charge a lot [W9].", "W9"), ("It grows by 40% a year.", "40%")])
def test_a_number_without_a_source_does_not_reach_the_owner(lab, why, says):
    bad = fake.ADVICE.replace("Others charge US$250 a month [W1].", why)
    lab.script(advise=[{"advice": bad}, "answer"])
    r = advised(lab)
    assert says in prompts(lab, "advise")[-1].rsplit("could not be used", 1)[1] and says not in message(lab, r)


def test_an_amount_may_be_a_proposal_or_from_the_question(lab):
    lab.script(advise=[{"advice": fake.ADVICE.replace("ask for money later.", "ask for US$90 later (my proposal). US$777 is too much.")}])
    r = advised(lab, brief="Should we sell exports for US$777, and to whom?")
    assert "US$90 later (my proposal)" in message(lab, r) and len(prompts(lab, "advise")) == 1


def test_the_council_knows_what_is_confirmed_and_that_it_has_no_internet(lab):
    advised(lab)
    for prompt in [*prompts(lab, "council"), *prompts(lab, "advise")]:
        assert "W1: Export tools cost US$250 a month in Portugal. (2 sources, 2026;" in prompt and "W2: Most small shops export by hand. (not confirmed, 2024;" in prompt


FOUND = lambda agrees, host="count.org": {"web": {"facts": [{"number": "W2", "agrees": agrees, "fact": "Seven of ten small shops export by hand." if agrees else "Hardly any shop exports by hand.", "who": "small shops", "where": "Portugal",
                                                             "sources": [fake.SOURCE(host, date="2026-05")]}], "not_found": []}}


def test_what_the_recommendation_rests_on_gets_a_second_search_before_the_owner_reads_it(lab):
    """Seen with the real AIs: the first search found one source for everything, so everything was "not confirmed", and that says nothing."""
    lab.script(check=[FOUND(True)])
    r = advised(lab)
    [asked_], [start] = prompts(lab, "check"), [c for c in calls(lab) if c["who"].endswith("check") and c["event"] == "start"]
    assert "W2. Most small shops export by hand. (from blog.example.org)" in asked_ and "W1" not in asked_.split("====")[2]     # W1 has two sources already
    assert start["files"] == [] and HOW not in asked_ and "src/export.py" not in asked_
    assert "by hand (2 sources, 2026)" in message(lab, r) and "not confirmed" not in message(lab, r) and len(prompts(lab, "advise")) == 1
    assert "https://count.org/prices" in (r.dir / "report.md").read_text()


def test_a_second_source_that_says_something_else_goes_back_to_the_leader(lab):
    lab.script(check=[FOUND(False)], advise=["answer", {"advice": fake.ADVICE.replace("Most small shops still do it by hand [W2].", "Sources differ on who does it by hand [W2, W3].")}])
    r = advised(lab)
    second = prompts(lab, "advise")[1]
    assert "W3: Hardly any shop exports by hand. (contradicts W2; not confirmed, 2026; count.org)" in second
    assert "Sources differ on who does it by hand (not confirmed, 2026)" in message(lab, r) and lab.calls().count("claude:check") == 1


@pytest.mark.parametrize("how", [["crash"], [FOUND(True, "blog.example.org")], [{"web": {"facts": [], "not_found": ["Nothing."]}}]])
def test_without_a_second_source_it_goes_on_and_says_not_confirmed(lab, how):
    lab.script(check=how)
    r = advised(lab)
    assert "by hand (not confirmed, 202" in message(lab, r) and len(prompts(lab, "advise")) == 1


def test_nothing_is_checked_twice_after_a_correction(lab):
    r = advised(lab)
    gates.answer(f"/ml {r.id} we want money from the start")
    lab.until(r, "ADVISED", "ESCALATED")
    assert sum(c.endswith("check") for c in lab.calls()) == 1


def test_without_anybody_to_search_it_stops_and_goes_on_later(lab):
    lab.script(search=["crash"])
    r = asked(lab)
    runs.drive(lab.confirm(r))
    assert r.state == "ESCALATED" and r.s["back"] == "RESEARCH", r.s
    assert "times by myself" in message(lab, r)
    lab.script()
    say(lab, r, "retry", "ADVISED", "ESCALATED")
    assert r.state == "ADVISED", r.s


def test_a_disagreement_gets_one_more_round(lab):
    lab.script(advise=[{"meta": {"conflict_detected": True, "conflict_summary": "price now or later"}}, "answer"])
    r = advised(lab)
    assert states(r).count("COUNCIL_R2") == 1 and "price now or later" in prompts(lab, "debate")[0]


def test_the_longest_answer_that_is_allowed_is_still_one_message(lab):
    fill = lambda n: ("word " * n)[:n - 1] + "."
    advice = "".join(f"## {h}\n{fill(290)}\n" for h in ideas.ADVICE)
    actions = {"actions": [{"title": fill(129), "who": "build" if n % 2 else "you", "brief": "x", "needs": []} for n in range(6)]}
    lab.script(advise=[{"advice": advice, "actions": actions}], **{"grok:council": ["crash"]})
    r = advised(lab)
    assert len(lab.said(r)) == 1 and len(lab.said(r)[0]) < 3400 and "Grok was missing" in message(lab, r)


# ---- 3: /ml new with a question

NOT_A_BUILD = {"text": fake.block("NOT_A_BUILD", "You want to know how to win more customers.")}


def test_a_question_that_came_in_as_something_to_build_is_noticed_before_anything_is_studied(lab):
    lab.script(frame=[NOT_A_BUILD])
    r = lab.run(brief=HOW)
    runs.drive(r)
    text = message(lab, r)
    assert r.state == "WAITING_KIND" and lab.calls() == ["claude:frame"] and "open no file at all" in prompts(lab, "frame")[0]
    assert "how to win more customers" in text and "I recommend the ideas mode" in text and f"/ml {r.id} ideas" in text and f"/ml {r.id} build it" in text
    with pytest.raises(gates.Question, match="build it"):
        gates.answer(f"/ml {r.id} hm not sure about that")
    gates.answer(f"/ml {r.id} ideas")
    lab.until(r, "WAITING_IDEA", "ESCALATED")
    assert r.state == "WAITING_IDEA" and "WHAT YOU WANT TO KNOW" in message(lab, r) and HOW in prompts(lab, "question")[0]
    readable(r, HOW)


def test_a_correction_that_turns_an_idea_into_a_question_is_noticed_too(lab):
    """Seen in an earlier run: the idea was a feature, the correction asked for market research and a strategy, and that mode has no internet."""
    lab.script(frame=["answer", NOT_A_BUILD])
    r = lab.run(brief=HOW)
    runs.drive(r)
    fix = "first find out what these customers struggle with"
    gates.answer(f"/ml {r.id} {fix}")
    lab.until(r, "WAITING_KIND", "WAITING_IDEA", "ESCALATED")
    assert r.state == "WAITING_KIND" and "win over the brief" in prompts(lab, "frame")[1]
    gates.answer(f"/ml {r.id} ideas")
    lab.until(r, "WAITING_IDEA", "ESCALATED")
    assert "WHAT YOU WANT TO KNOW" in message(lab, r) and fix in prompts(lab, "question")[0] and HOW in prompts(lab, "question")[0]


def test_the_plan_knows_that_nobody_who_builds_has_the_internet(lab):
    """Seen in an earlier run: the plan gave a worker a market study to do, and the worker's web tools are refused."""
    r = lab.run()
    runs.drive(r)
    lab.confirm(r)
    runs.drive(r)
    assert r.state == "WAITING_GATE_1" and "The workers have no internet" in prompts(lab, "synth")[0]


def test_build_it_goes_on_and_does_not_ask_again(lab):
    lab.script(frame=[NOT_A_BUILD, "answer"])
    r = lab.run(brief=HOW)
    runs.drive(r)
    gates.answer(f"/ml {r.id} build it")
    lab.until(r, "WAITING_IDEA", "ESCALATED")
    assert r.state == "WAITING_IDEA" and r.s["profile"] == "standard" and "NOT_A_BUILD" not in prompts(lab, "frame")[1] and "WHAT YOU GET" in message(lab, r)


# ---- 1: from the phone; correcting; one action becomes a build

def test_everything_from_the_phone(lab, telegram):
    send(f"/ml ideas {HOW}")
    r = newest()
    lab.until(r, "WAITING_IDEA", "ESCALATED")
    wait_for(lambda: len(telegram()) >= 2)
    assert r.s["profile"] == "ideas" and "I got your question" in telegram()[0][1]
    send(f"/ml {r.id} please think of bakeries too", message="2")
    wait_for(lambda: r.state == "WAITING_IDEA" and "version 2" in message(lab, r))
    lab.until(r, "WAITING_IDEA")
    send(f"/ml {r.id} ok", message="3")
    lab.until(r, "ADVISED", "ESCALATED")
    assert r.state == "ADVISED" and "bakeries" in prompts(lab, "advise")[0], r.s
    send(f"/ml {r.id} build 1", message="4")
    assert "for you, I cannot build it" in telegram()[-1][1] and len(runs.all_runs()) == 1
    send(f"/ml {r.id} build 2", message="5"), send(f"/ml {r.id} build 2", message="5")
    [new] = [x for x in runs.all_runs() if x.id != r.id]
    lab.until(new, "WAITING_GATE_1", "ESCALATED")
    assert new.state == "WAITING_GATE_1" and "WAITING_IDEA" not in states(new) and r.state == "ADVISED", new.s
    brief = new.saved("00_brief.md")
    assert brief.startswith("Let an empty month export its header") and "write_csv in src/export.py" in brief and "Most small shops export by hand. (not confirmed, 2024)" in brief and "[W" not in brief
    wait_for(lambda: not outbox.pending(new))
    assert any("already on it" in t for _, t in telegram()) and all(to == f"telegram:{CHAT}:8" for to, _ in telegram())
    assert not [c for c in lab.calls() if c.endswith("work")]                        # a build still needs his code for the plan
    readable(new, HOW), readable(r, HOW + " please think of bakeries too")
    send("/ml", message="6")
    assert f"{r.id} project-a: has a recommendation for you" in telegram()[-1][1] and "/ml ideas" in telegram()[-1][1]


def test_the_words_of_an_action_do_not_open_the_door_for_code_terms(lab):
    """The brief of a chosen action is written by a model, so its file names are not the owner's own words."""
    r = advised(lab)
    gates.answer(f"/ml {r.id} build 2")
    [new] = [x for x in runs.all_runs() if x.id != r.id]
    assert "write_csv" not in council.own_words(new) and HOW in council.own_words(new)


def test_a_correction_gives_a_new_version_without_a_new_search(lab):
    r = advised(lab)
    lab.script(advise=[{"advice": fake.ADVICE.replace("Offer the export for free", "Sell it to bakeries")}])
    gates.answer(f"/ml {r.id} we want money from the start")
    lab.until(r, "ADVISED", "ESCALATED")
    wait_for(lambda: "version 2" in message(lab, r))
    last = prompts(lab, "advise")[-1]
    assert "Sell it to bakeries" in message(lab, r) and "we want money from the start" in last and "Offer the export for free" in last
    assert sum(c.endswith("search") for c in lab.calls()) == 1 and sum(c.endswith("council") for c in lab.calls()) == 3
    with pytest.raises(gates.Question, match="build 2"):
        gates.answer(f"/ml {r.id} thanks")


def test_unpushed_work_stops_a_build_but_not_a_question(lab, monkeypatch):
    r = lab.run(profile="ideas")
    lab.git("remote", "add", "origin", str(lab.repo))
    old = lab.git("rev-parse", "main")
    monkeypatch.setattr(runs, "signed_in", lambda run, *a: lab.git("update-ref", f"refs/meta-loop/{run.id}", old))
    (lab.repo / "new.txt").write_text("x")
    lab.git("add", "."), lab.git("commit", "-qm", "local only")
    assert runs.newest_base(r) == old
    with pytest.raises(runs.Stop):
        runs.newest_base(lab.run())


# ---- 6: one recommendation, on the phone and in the session

def test_a_new_view_goes_to_the_phone_and_the_status_repeats_it(lab, capsys):
    r = lab.run(profile="quick")
    runs.drive(r)
    assert "I recommend this" in gates.advice(r)[1] and "WHAT YOU DECIDE" in "\n".join(phone.status(r)) and "I recommend this" in "\n".join(phone.status(r))
    assert cli.main(["resume", r.id, "--recommend", "Leave it. A text that nobody reads does not help you."]) == 0
    assert r.state == "WAITING_GATE_1" and "something else now than in my last message" in message(lab, r)
    assert gates.advice(r) == ("What I recommend", "Leave it. A text that nobody reads does not help you.") and "WHAT I RECOMMEND\nLeave it." in "\n".join(phone.status(r))
    assert cli.main(["resume", r.id, "--recommend", "Run `npm test` in src/export.py"]) == 1 and "npm" in capsys.readouterr().out
    lab.script()
    say(lab, r, "approve version 1", "WAITING_GATE_2", "ESCALATED")                   # the plan itself still stands, by its name
    assert r.state == "WAITING_GATE_2"
    r.to("ABORTED")
    assert cli.main(["resume", r.id, "--recommend", "Leave it as it is."]) == 1


def test_the_status_of_a_question_repeats_its_recommendation(lab):
    r = advised(lab)
    text = "\n".join(phone.status(r))
    assert "Offer the export for free, and ask for money later." in text and "2. Let an empty month export its header (I can build this)" in text and len(text) < 3400


@pytest.mark.parametrize("files, paper", [(["docs/funnel.md", "docs/funnel.test.mjs"], True), (["docs/a.md", "src/a.py"], False), (["app/tests/unit/prices.test.ts"], False), (["README.md"], True)])
def test_only_a_text_is_not_recommended_for_the_project(files, paper):
    assert ship.only_paper(files) is paper and "leave it" in ship.PAPER


def test_every_question_prompt_carries_the_rules_for_plain_words():
    for name in ("chair_question", "chair_advise"):
        assert "{{plain_rules}}" in (blocks.ROOT / "prompts" / f"{name}.md").read_text()
    assert not plain.problems(ship.PAPER)
