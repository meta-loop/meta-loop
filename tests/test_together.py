"""how the AIs work together. One studies, the others answer from its sheet, a missing one does not stop a run."""
import re

import pytest

from meta_loop import bridge, council, fake, gates, run as runs
from test_start_and_end import idea, prompts
from test_plain_messages import readable, top
from test_thinking import CONFLICT, finish
from test_shipping import message, say

SHEET = fake.FACTS.splitlines()[1]


def limits(lab, **new):
    p = lab.paths["home"] / "council.yaml"
    text = p.read_text()
    for key, n in new.items():
        text = re.sub(rf"(standard:.*thinking: .*?{key}: )\d+", rf"\g<1>{n}", text)
    p.write_text(text)


def test_claude_leads_and_everybody_else_answers_from_its_sheet(lab):
    r = finish(lab.run())
    assert r.state == "WAITING_GATE_1", r.s
    assert sorted(lab.calls()) == ["antigravity:council", "claude:frame", "claude:synth", "codex:council", "grok:council"]
    assert r.s["chair"] == "claude" and r.s["planners"] == ["claude"]
    for prompt in prompts(lab, "council"):
        assert SHEET in prompt and "Do not study the project again" in prompt and "Design by" not in prompt
    assert SHEET in prompts(lab, "synth")[0]
    assert [m for m, _, level in council.reviewers(r) if level == council.UNINVOLVED] == ["codex", "antigravity", "grok"]      # grok only if nobody else can


def test_a_source_that_does_not_exist_is_marked_before_anybody_reads_it(lab):
    sheet = ("## What exists today\n- One writer. `src/export.py:1-4`\n- Too far down. `src/export.py:99`\n- No such file. `src/nowhere.py:1`\n- Nothing said.\n"
             "- Two, one wrong. `src/export.py:1` `src/export.py:4-99`\n- No web page. `searched: html`\n- Odd names work. `app/[id]/(shop)/page.tsx:1`\n")
    (lab.repo / "app" / "[id]" / "(shop)").mkdir(parents=True)
    (lab.repo / "app" / "[id]" / "(shop)" / "page.tsx").write_text("page\n")
    lab.git("add", "."), lab.git("commit", "-qm", "page")
    lab.script(frame=[{"facts": sheet}])
    finish(lab.run())
    lines = [x for x in prompts(lab, "council")[0].splitlines() if x.startswith("- ")]
    marked = {x.split(".")[0] for x in lines if council.UNSOURCED in x}
    assert marked == {"- Too far down", "- No such file", "- Nothing said", "- Two, one wrong"}, lines


@pytest.mark.parametrize("sheet", ["", "It is a nice project.", "- All good.\n- Really. `src/nowhere.py:1`", "- Nothing there. `searched: anything`", "- x `src/export.py:1`\n" * 700])
def test_a_sheet_without_a_real_source_is_refused_and_nobody_studies_twice(lab, sheet):
    lab.script(frame=[{"facts": sheet}, "answer"])
    r = idea(lab)
    first, second = prompts(lab, "frame")
    assert r.state == "WAITING_IDEA" and "FACTS" in second.rsplit("could not be used", 1)[1]
    assert "An empty month exports a file with the header row." in second and "An empty month exports a file with the header row." not in first     # its own text


def test_a_correction_keeps_the_sheet(lab):
    r = idea(lab)
    gates.answer(f"/ml {r.id} please also for february")
    lab.until(r, "WAITING_IDEA", "ESCALATED")
    assert SHEET in prompts(lab, "frame")[-1] and SHEET not in prompts(lab, "frame")[0]


@pytest.mark.parametrize("how", ["crash", "rate_limit", {"text": ""}])
def test_an_ai_that_fails_once_is_tried_once_more_and_nobody_hears_of_it(lab, how, monkeypatch):
    monkeypatch.setattr(bridge.ctl.Governor, "provider_failed", lambda self, provider, kind, retry_after=None: 0)       # as if the minute had passed
    lab.script(**{"grok:council": [how, "answer"]})
    r = finish(lab.run())
    assert r.state == "WAITING_GATE_1" and lab.calls("start").count("grok:council") == 2
    assert not r.s["lost"] and "missing" not in message(lab, r)


@pytest.mark.parametrize("gone, how, names, reason", [
    (["grok"], "crash", "Grok was missing: it stopped with an error", "Codex and Gemini answered separately"),
    (["antigravity"], "rate_limit", "Gemini was missing: its quota is used up", "Codex and Grok answered separately"),
    (["antigravity", "grok"], "bad_exit", "Grok was missing", "Codex answered separately")])
def test_a_missing_ai_is_named_and_does_not_stop_the_run(lab, gone, how, names, reason):
    lab.script(**{f"{m}:council": ["crash" if how == "bad_exit" else how] for m in gone})
    r = finish(lab.run())
    text = message(lab, r)
    assert r.state == "WAITING_GATE_1" and names in top(text) and reason in top(text) and "Claude studied the project and wrote the plan" in top(text), text
    assert all(lab.calls("start").count(f"{m}:council") == (1 if how == "rate_limit" else 2) for m in gone)       # a used up one is blocked by then
    readable(r)


@pytest.mark.parametrize("kind, reason", [("rate_limit", "its quota is used up"), ("auth", "it needs a new sign-in on your Mac"), ("outage", "its service was down")])
def test_the_real_reason_is_named_when_the_mac_is_busy_too(lab, monkeypatch, kind, reason):
    """Seen with the real AIs: Gemini had no quota, but the harness answers "memory pressure" first, and the owner read "an error"."""
    gov, admit = bridge.open_governor(), bridge.ctl.Governor.admit
    gov.provider_failed("antigravity", kind)
    gov.close()
    monkeypatch.setattr(bridge.ctl.Governor, "admit", lambda self, project, what, provider, *a: {"admitted": False, "why": "memory pressure", "retry_after": 1}
                        if provider == "antigravity" else admit(self, project, what, provider, *a))
    r = finish(lab.run())
    text = top(message(lab, r))
    assert f"Gemini was missing: {reason}. I went on without." in text and "antigravity:council" not in lab.calls("start"), text


def test_alone_the_leader_does_not_go_on(lab):
    lab.script(**{f"{m}:council": ["crash"] for m in ("codex", "grok", "antigravity")})
    r = finish(lab.run())
    assert r.state == "ESCALATED" and r.s["back"] == "COUNCIL_R1" and "claude:synth" not in lab.calls("start")


def test_with_one_answer_there_is_nobody_to_debate_with(lab):
    lab.script(**{"grok:council": ["crash"], "antigravity:council": ["crash"], "synth": [CONFLICT, "answer"]})
    r = finish(lab.run())
    assert r.state == "WAITING_GATE_1" and not [c for c in lab.calls("start") if c.endswith("debate")]


def test_a_leader_that_fails_twice_is_replaced_and_the_owner_hears_it_with_the_idea(lab):
    lab.script(**{"claude:frame": ["crash"]})
    r = idea(lab)
    text = message(lab, r)
    assert lab.calls("start") == ["claude:frame", "claude:frame", "codex:frame"] and "Claude was missing: it stopped with an error" in top(text) and "Codex leads" in top(text), text
    readable(r)


def test_planning_takes_a_quarter_more_by_itself_and_says_so_afterwards(lab):
    limits(lab, max_tokens=5000, max_calls=4)               # 5 calls and 5,500 tokens are needed
    r = finish(lab.run())
    text = message(lab, r)
    assert r.state == "WAITING_GATE_1" and "took more than planned" in top(text) and "went on by myself" in top(text), text
    readable(r)


def test_beyond_its_own_quarters_it_asks_and_a_yes_adds_another_one(lab, monkeypatch):
    monkeypatch.setattr(runs, "MORE", 0)
    limits(lab, max_calls=3)                                # 3, by itself 4, after a yes 5
    r = finish(lab.run())
    text = message(lab, r)
    assert r.state == "ESCALATED" and "a quarter more" in top(text) and len(lab.calls("start")) == 4, text
    readable(r)
    say(lab, r, "retry", "WAITING_GATE_1", "ESCALATED")
    assert r.state == "WAITING_GATE_1" and len(lab.calls("start")) == 5, r.s


def test_the_idea_message_counts_only_on_those_that_are_there(lab):
    gov = bridge.open_governor()
    gov.provider_failed("antigravity", "rate_limit")
    gov.close()
    text = top(message(lab, idea(lab)))
    assert "Codex and Grok each answer separately" in text and "Gemini is not available right now" in text, text


def test_within_the_plan_nothing_is_said_about_more(lab):
    assert "more than planned" not in message(lab, finish(lab.run()))


def test_building_gets_no_quarter_without_a_yes(lab):
    r = lab.run()
    assert council.allowance(r)["building"] == council.allowance(r, council.OWN)["building"] == 20_000_000
    assert council.allowance(r, council.OWN)["calls"] == 18 and council.allowance(r)["calls"] == 14


def test_a_run_from_before_the_sheet_can_still_change_its_plan(lab):
    r = finish(lab.run())
    old = (r.dir / r.s["framed"]).read_text()
    r.save(r.s["framed"], re.sub(r"<<<FACTS>>>.*?<<<END_FACTS>>>\n", "", old, flags=re.S))
    say(lab, r, "please also cover february", "WAITING_GATE_1", "ESCALATED")
    lab.until(r, "WAITING_GATE_1", "ESCALATED")
    assert r.state == "WAITING_GATE_1" and r.s["version"] == 2, r.s


def test_the_real_settings_put_claude_first_and_grok_last():
    cfg = bridge.load_yaml((bridge.ROOT / "config" / "council.yaml").read_text())
    assert cfg["chair"][0] == "claude" and "grok" not in cfg["chair"] and cfg["quorum"] == 2
    assert set(cfg["council"]) == set(cfg["members"]) and cfg["reviewers"] == ["codex", "antigravity", "grok", "claude"]
