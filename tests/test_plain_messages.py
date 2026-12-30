"""every message starts in everyday words, and everything exact follows under DETAILS."""
import copy
import json
import re

import pytest

from meta_loop import blocks, council, fake, gates, plain, run as runs
from test_shipping import APP, ASKS_FIRST, DONE, FAIL, GATE_2, NEW_TEXT, STILL, at_gate_2, github, message, say  # noqa: F401  (github is a fixture)

INSIDE = re.compile(r"\b(WAITING_\w+|FRAMING|COUNCIL_R\d|SYNTHESIZING|COMPILING|EXECUTING|VERIFYING|SHIPPING|WATCHING|Gate \d|chair|harness|baseline|assertion|contract)\b")


def heard(r):
    """Every message so far. One transition is one message, however many parts it has."""
    return ["\n".join(e["say"]) for e in r.log.read() if e["kind"] == "state" and e["say"]]


def top(text):
    """The part before DETAILS, without what the owner types and without links."""
    return re.sub(r"`[^`]*`|https?://\S+", "", re.split(r"^DETAILS$", text, flags=re.M)[0])


def readable(r, own=""):
    """Everything the owner heard in this run is plain at the top."""
    for text in heard(r):
        assert not plain.problems(top(text), own), (plain.problems(top(text), own), text)
        assert not INSIDE.search(top(text)), (INSIDE.search(top(text))[0], text)
        assert len(top(text)) < 3400 and all(h in text for h in ("WHAT HAPPENS NEXT",)), text
    return heard(r)


# ---- what counts as plain

@pytest.mark.parametrize("text, says", [
    ("Changes src/export.py for you", "src/export.py"), ("It edits package.json", "package.json"), ("Run `npm test`", "backtick"), ("Look in ~/projects/toy", "~/projects/toy"),
    ("Uses the --force option", "--force"), ("The read_csv part", "read_csv"), ("It calls load()", "load()"), ("The writeCsv part", "writeCsv"),
    ("See https://example.test/x", "https://"), ("Built at 3f2a91bc77", "3f2a91bc77"), ("It takes 40,000 tokens", "tokens"), ("Opens a pull request", "pull request"),
    ("One commit", "commit"), ("The API answers", "API"), ("A new repository", "repository"), ("Tested with pytest", "pytest")])
def test_code_terms_are_found_and_named(text, says):
    assert any(says in p for p in plain.problems(text)), plain.problems(text)
    assert not plain.problems(text.replace("`", ""), own=text)              # his own words are always allowed


@pytest.mark.parametrize("text", [
    "The shop shows prices with 19 % tax, e.g. 3.50 and/or 24/7.", "Works on iPhone, iPad and macOS, not on YouTube.", "Du bekommst eine Datei month.csv pro Monat.",
    "The branch office in Berlin gets a list - and nothing else.", "Um 12:30 Uhr am 28.12.2026, z. B. fuer 1250000 Kunden."])
def test_everyday_text_is_left_alone(text):
    assert plain.problems(text) == []


def test_a_summary_needs_its_headings_a_length_and_everyday_words():
    good = fake.SUMMARY
    assert list(plain.check("PLAIN_SUMMARY", good)) == list(plain.PARTS)
    for bad, says in ((good.replace("## What could go wrong", "## Risks"), "What could go wrong"), (good + "x" * 1300, "1,200"),
                      (good.replace("header", "write_csv"), "write_csv"), (good.split("## What could go wrong")[0] + "## What could go wrong\n", "empty"), ("Hi.\n" + good, "before")):
        with pytest.raises(blocks.Malformed, match=re.escape(says)):
            plain.check("PLAIN_SUMMARY", bad)


def test_the_rules_for_the_models_name_every_word_that_code_refuses():
    assert all(w in plain.rules() for w in plain.WORDS)
    for name in ("chair_frame", "chair_synthesize", "chair_revise", "adversarial_review"):
        assert "{{plain_rules}}" in (blocks.ROOT / "prompts" / f"{name}.md").read_text()


# ---- how a message is put together

def test_details_are_code_so_nothing_in_them_is_changed_on_the_way(lab):
    r = lab.run()
    [one] = plain.message(r, "hello.", [("What happens next", "Nothing.")], [("Stop it", f"ml {r.id} abort", "")], ["a_b *c* ```d```"])
    assert one.index("WHAT HAPPENS NEXT") < one.index("HOW YOU ANSWER") < one.index("DETAILS\n```\n") and one.endswith("\n```")
    assert one.count("```") == 2 and "a_b *c* " in one and f"`ml {r.id} abort`" in one
    many = plain.message(r, "hello.", [("What happens next", "Nothing.")], [], [f"line {n} " + "x" * 90 for n in range(100)])
    assert len(many) == 1 and many[0].count("```") == 2 and all(f"line {n} " in many[0] for n in range(100))      # on the phone this becomes a file


# ---- every message, from the idea to the end

def test_from_the_idea_to_the_merge_every_message_is_plain_first(lab):
    r = lab.run()
    runs.drive(r)
    idea = message(lab, r)
    assert all(h.upper() in idea for h in (*plain.IDEA, "What you decide", "What happens next")) and f"/ml {r.id} ok" in idea
    gates.answer(f"/ml {r.id} ok")
    lab.until(r, "WAITING_GATE_1", "ESCALATED")
    plan = message(lab, r)
    assert all(h.upper() in plan for h in (*plain.PARTS, "Live, cost, undo", "What you decide", "What happens next", "How you answer"))
    assert "Every export" in top(plan) and "importers expect a header" in top(plan) and "recommend" in top(plan)
    exact = plan.split("\nDETAILS\n", 1)[1]
    for needed in ("python3 tests/test_empty_month.py", "src/export.py", "tests/existing", "Reuse the existing writer", "requests", fake.PLAN["goal"]):
        assert needed in exact and needed not in top(plan), needed
    say(lab, r, "approve", *GATE_2)
    done = message(lab, r)
    assert r.state == "WAITING_GATE_2" and "How sure I am".upper() in done and "3 of 3 tests" in top(done) and f"merge {r.id}" in done
    say(lab, r, "merge", *DONE, carrier="keyboard")
    assert r.state == "SHIPPED" and "Taking it back" in top(message(lab, r))
    assert len(readable(r)) == 7                # idea, ok, plan, yes, result, yes, merged, and nothing else


def test_approve_means_defaults_and_takes_exceptions(lab):
    r = lab.run(profile="quick")
    runs.drive(r)
    with pytest.raises(gates.Question, match="no option"):
        gates.answer(f"/ml {r.id} approve, except 9 B {lab.code()}")
    gates.answer(f"/ml {r.id} approve {lab.code()}")
    assert json.loads((r.version / "gate1.json").read_text())["answer"] == "defaults"


def test_a_file_name_in_the_summary_is_refused_with_the_reason(lab):
    lab.script(synth=[{"summary": fake.SUMMARY.replace("header", "src/export.py")}, "answer"])
    r = lab.run(profile="quick")
    runs.drive(r)
    second = max((lab.fake / "prompts").glob("*synth.txt")).read_text().rsplit("could not be used", 1)[1]
    assert r.state == "WAITING_GATE_1" and "src/export.py" in second and "src/export.py" not in top(message(lab, r))


def test_words_that_the_owner_used_himself_are_allowed(lab):
    lab.script(synth=[{"summary": fake.SUMMARY.replace("header", "commit")}])
    r = lab.run(profile="quick", brief="Show the last commit in the footer")
    runs.drive(r)
    assert r.state == "WAITING_GATE_1" and lab.calls() == ["claude:synth"]


@pytest.mark.parametrize("wrong", [{"title": "The read_csv part"}, {"why": "src/importer.py expects it"}, {"options": {"A": "use write_csv", "B": "no"}}])
def test_a_decision_in_code_words_is_refused(lab, wrong):
    lab.script(synth=[{"meta": {"decisions": [{**fake.META["decisions"][0], **wrong}]}}, "answer"])
    r = lab.run(profile="quick")
    runs.drive(r)
    assert r.state == "WAITING_GATE_1" and lab.calls().count("claude:synth") == 2


def test_without_a_decision_only_the_yes_is_asked_for(lab):
    lab.script(synth=[{"meta": {"decisions": []}}])
    r = lab.run(profile="quick")
    runs.drive(r)
    assert "no open choices" in top(message(lab, r)) and "except" not in message(lab, r)


def test_a_changed_plan_brings_its_own_summary_and_drops_the_settled_decision(lab):
    lab.script(revise=[{"summary": fake.SUMMARY.replace("Every export", "Every single export"), "changed": ["An importer now complains about an empty file"],
                        "meta": {"decisions": fake.META["decisions"][:1]}}])
    r = lab.run(profile="quick")
    runs.drive(r)
    say(lab, r, "approve, except 2 B", "WAITING_GATE_1")
    while r.s["version"] == 1:
        lab.until(r, "WAITING_GATE_1", "ESCALATED")
    text = message(lab, r)
    assert "WHAT IS DIFFERENT NOW" in top(text) and "complains about an empty file" in top(text) and "Every single export" in top(text)
    assert "Importer" not in top(text) and "+Changed as asked." in text and len(r.s["decisions"]) == 1
    with pytest.raises(gates.Question, match="no option"):
        gates.answer(f"/ml {r.id} approve, except 2 B {lab.code()}")
    readable(r)


def test_a_question_and_an_answer_that_changes_nothing_are_plain(lab):
    lab.script(revise=[{"question": "Which list do you mean?"}, {"spec": fake.SPEC.strip()}])
    r = lab.run(profile="quick")
    runs.drive(r)
    for expected in ("Which list do you mean?", "changed nothing"):
        gates.REPLIES["WAITING_GATE_1"](r, "please make it better", lab.code(), "model")
        runs.drive(r)
        assert expected in top(message(lab, r)) and r.s["version"] == 1
    readable(r)


# ---- what code adds by itself, because a model could forget it

def test_live_cost_and_undo_are_said_by_code(lab, github):
    p = lab.paths["home"] / "projects.yaml"
    p.write_text(p.read_text().replace("logins: {}", "logins: {}, merge_deploys: the live chat bot"))
    lab.script(review=[ASKS_FIRST])
    r = lab.run(profile="quick")
    runs.drive(r)
    plan = top(message(lab, r))
    assert "Nothing goes live with this yes" in plan and "the live chat bot" in plan and "normal amount" in plan and "cannot be taken back" in plan
    say(lab, r, "approve", *GATE_2)
    done = top(message(lab, r))
    assert "WHY I ASK FIRST" in done and "the live chat bot" in done and "cannot be taken back" in done
    say(lab, r, "draft", *DONE)
    assert "goes live at once" in top(message(lab, r)) and "the live chat bot" in top(message(lab, r))
    assert "goes live at once" in top(say(lab, r, "merge", *DONE, carrier="direct")) and "check that it works" in top(message(lab, r))
    readable(r)


def test_unusual_quota_is_said_plainly(lab):
    r = lab.run(profile="deep")
    assert "more than twice" in council.quota(r)
    r = lab.run()
    assert "normal amount" in council.quota(r)
    r.to(r.state, more=1)
    assert "more than planned" in council.quota(r)
    p = lab.paths["harness_home"] / "global_governor.yaml"
    p.write_text(re.sub(r"(grok: \{.*?max_requests: )200", r"\g<1>1", p.read_text()))
    gov = council.open_governor()
    gov.release(gov.admit("project-a", "reader", "grok", 1000, 1)["grant"], 1000)
    gov.provider_failed("codex", "rate_limit")
    gov.close()
    text = council.quota(lab.run())
    assert "Grok" in text and "almost used up" in text and "Codex" in text and "not available" in text and "normal" not in text
    assert not plain.problems(text)


# ---- when something goes wrong

def test_a_stop_says_what_happened_what_i_recommend_and_keeps_the_exact_reason(lab):
    lab.script(antigravity_council=["crash"], codex_council=["crash"], grok_council=["crash"])
    r = lab.run()
    runs.drive(r)
    runs.drive(lab.confirm(r))
    text = message(lab, r)
    assert r.state == "ESCALATED" and "WHAT HAPPENED" in top(text) and "recommend" in top(text) and f"/ml {r.id} retry" in text
    assert "Traceback" in text.split("\nDETAILS\n")[1]
    readable(r)


def test_a_broken_step_is_plain_too(lab, monkeypatch):
    r = lab.run()
    monkeypatch.setattr(runs, "STEPS", {"INIT": lambda x: 1 / 0})
    runs.drive(r)
    assert "ZeroDivisionError" in message(lab, r) and "ZeroDivisionError" not in top(message(lab, r))
    readable(r)


def test_a_used_up_run_says_that_more_costs_extra(lab):
    p = lab.paths["home"] / "council.yaml"
    p.write_text(re.sub(r"max_requests: 15", "max_requests: 1", p.read_text()))
    r = lab.run(profile="quick")
    runs.drive(r)
    say(lab, r, "approve", *GATE_2)
    assert r.state == "ESCALATED" and "a quarter more" in top(message(lab, r)) and "than planned" in top(message(lab, r))
    readable(r)


def test_a_worthless_check_is_explained_and_the_plan_can_be_repaired_with_one_reply(lab):
    plan = copy.deepcopy(fake.PLAN)
    plan["checks"][0]["cmd"] = ["python3", "tests/existing/test_rows.py"]
    lab.script(synth=[{"plan": plan}])
    r = lab.run(profile="quick")
    runs.drive(r)
    r.to(r.state, repaired=2)                   # he is asked, because two repairs did not help
    say(lab, r, "approve", *GATE_2)
    text = message(lab, r)
    assert r.state == "WAITING_GATE_1" and "empty-month" in text and "empty-month" not in top(text) and f"/ml {r.id} repair the plan" in text
    readable(r)
    say(lab, r, "repair the plan", "WAITING_GATE_1", "ESCALATED")
    asked = max((lab.fake / "prompts").glob("*revise.txt")).read_text()
    assert "repair the plan" in asked and "already passes on the untouched code" in asked        # the planner is told why


def test_a_stuck_build_is_plain(lab):
    lab.script(work=[{"files": {}}])
    r = lab.run(profile="quick")
    runs.drive(r)
    say(lab, r, "approve", *GATE_2)
    text = message(lab, r)
    assert r.state == "ESCALATED" and "WHAT HAPPENED" in top(text) and "recommend" in top(text) and "3 tries" in text and f"/ml {r.id} more" in text
    readable(r)


def test_a_no_from_the_reviewer_is_plain(lab):
    lab.script(review=[FAIL, *[STILL] * 5], work=["answer", "answer", *[{"files": {"src/export.py": NEW_TEXT + "# again\n" * n}} for n in range(5)]])
    q = at_gate_2(lab)
    text = message(lab, q)
    assert q.state == "ESCALATED" and "rows is empty" in text.split("\nDETAILS\n")[1] and "recommend" in top(text) and "WHAT COULD GO WRONG" in text
    say(lab, q, "accept known and harmless", "WAITING_GATE_2")
    assert "known and harmless" in top(message(lab, q)) and "advised against" in top(message(lab, q))
    readable(q)


def test_a_run_in_another_folder_names_it_under_details(lab):
    import shutil
    toy = lab.root / "toy"
    shutil.copytree(lab.repo, toy)
    r = lab.run(profile="quick", repo=str(toy))
    runs.drive(r)
    say(lab, r, "approve", *GATE_2)
    for text in heard(r):
        assert text.split("\n")[0].startswith(f"{r.id} toy:") and f"Folder: {toy}, with the quota of project-a" in text.split("DETAILS\n", 1)[1], text


def test_status_is_plain_first(lab, capsys):
    from meta_loop import cli
    r = lab.run(profile="quick")
    runs.drive(r)
    cli.main(["status"])
    short = capsys.readouterr().out
    assert short.startswith(f"{r.id} project-a: waits for your answer to the plan") and "WAITING_GATE_1" not in short and "token" not in short
    cli.main(["status", r.id])
    full = capsys.readouterr().out
    assert "WAITING_GATE_1" in full.split("DETAILS")[1] and not plain.problems(top(full)) and len(full) < 1500
