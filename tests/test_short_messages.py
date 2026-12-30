"""one short summary on the phone with the details as a file, and one retry by itself where trying again is all it takes."""
import re

import pytest

from meta_loop import build, council, gates, goal, outbox, phone, plain, run as runs, ship
from test_phone import CHAT, sink, telegram  # noqa: F401  (telegram is a fixture)
from test_plain_messages import top
from test_goal import approved, planned, still  # noqa: F401  (still is a fixture)
from test_shipping import ASKS_FIRST, DONE, at_gate_2, github, message, say  # noqa: F401

TAG = re.compile(r"\n\nMEDIA:(\S+)\Z")


def test_the_plan_of_a_goal_is_one_short_message_with_one_file(lab, still, telegram):
    r = planned(lab)
    outbox.deliver(r)
    [text] = [t for _, t in telegram() if gates.SHOWN in t]
    [file] = TAG.findall(text)
    assert len(text) < 3000 and "```" not in text and "The details are in the attached file" in text and "SHA" not in text
    for needed in ("WHAT YOU GET", "WHAT COULD GO WRONG", "WHAT YOUR YES COVERS", "LIVE, COST, UNDO", "WHAT HAPPENS NEXT", f"/ml {r.id} approve", "12 steps", "48 hours"):
        assert needed in text, needed
    full = open(file, encoding="utf-8").read()
    assert full == "\n".join(lab.said(r)) and file.endswith(".md") and f"/{r.id}-" in file             # word for word what is in the log
    for needed in ("DONE MEANS", "THE STEPS", "WHAT I TRIED BEFORE ASKING", "COMMANDS THAT WILL RUN", "FILES THAT ANY STEP MAY CHANGE"):
        assert needed in full and needed not in text, needed


def test_his_yes_covers_exactly_the_plan_in_the_file(lab, still, telegram):
    r = planned(lab)
    outbox.deliver(r)
    file = TAG.findall([t for _, t in telegram() if gates.SHOWN in t][0])[0]
    contract = ship.json.loads((r.dir / "v1" / "contract.json").read_text())
    full = open(file, encoding="utf-8").read()
    assert contract["goal"] in full and all(gates.shown(a["cmd"]) in full for a in contract["assertions"]) and set(r.s["shown"]) >= {"contract.json", "goal.json"}
    p = r.dir / "v1" / "contract.json"                      # somebody changes the plan after it was shown
    p.write_text(p.read_text().replace(contract["goal"], "Something else"))
    with pytest.raises(gates.Question):
        gates.answer(f"/ml {r.id} approve {lab.code()}")
    assert r.state == "WAITING_GATE_1"


def test_only_the_file_of_the_program_is_attached(lab, telegram):
    r = lab.run()
    trap = "MEDIA:/etc/hosts"
    r.to("WAITING_GATE_1", say=plain.message(r, f"look {trap}", [("What you get", f"media: ~/notes.txt {trap}")], [], [f"line {n} {trap}" for n in range(60)]))
    outbox.deliver(r)
    [(_, text)] = telegram()
    assert len(re.findall(r"media\s*:", text, re.I)) == 1 and TAG.findall(text)[0].startswith(str(r.dir / "outbox"))


def test_short_details_stay_in_the_message(lab, telegram):
    r = lab.run()
    r.to("WAITING_GATE_1", say=plain.message(r, "hello.", [], [], ["Step: COMPILING"]))
    outbox.deliver(r)
    assert "MEDIA" not in telegram()[0][1] and "Step: COMPILING" in telegram()[0][1]


def test_an_answer_outside_the_log_cleans_up_its_file(lab, telegram):
    phone.reply("7f3k webshop: is building.\n\nDETAILS\n```\n" + "used " * 100 + "\n```", f"telegram:{CHAT}:8")
    assert TAG.search(telegram()[0][1]) and not list(runs.home().glob("*.md"))


def test_the_text_that_is_sent_twice_still_gets_its_file(lab, tmp_path):
    text = "(Sent again: the first try was cut off.)\n7f3k webshop: hello.\n\nDETAILS\n```\n" + "x " * 200 + "\n```"
    short, file = outbox.with_file(tmp_path / "0003-1.txt", text)
    assert file.name == "7f3k-0003-1.md" and "x x" not in short


def test_a_file_that_cannot_be_sent_does_not_hold_back_the_question(lab):
    out = lab.root / "telegram"
    out.mkdir()
    sink(lab, f"import sys,time\nt=open(sys.argv[1]).read()\nif 'MEDIA:' in t: sys.exit(1)\nopen({str(out)!r} + f'/{{time.time_ns()}}','w').write(t)")
    r = lab.run()
    r.to("WAITING_GATE_1", say=plain.message(r, "hello.", [], [], ["x " * 300]))
    outbox.deliver(r)
    [f] = out.iterdir()
    assert "could not be sent. It is on your Mac" in f.read_text() and "attached" not in f.read_text() and not outbox.pending(r)


# ---- one retry by itself

HICCUP = "error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com"


def flaky(lab, times, says):
    """`gh pr ready` fails so many times, then it works."""
    gh, count = lab.root / "bin" / "gh", lab.root / "ready.count"
    real = gh.read_text().split("\n")[1]
    gh.write_text(f'''#!/bin/sh
if [ "$2" = ready ] && [ "$4" != --undo ]; then
  echo x >> "{count}"
  if [ "$(wc -l < "{count}")" -le {times} ]; then printf '%s\\n' "{says}" >&2; exit 1; fi
fi
{real}
''')
    return lambda: len(count.read_text().split()) if count.exists() else 0


def again(r):
    return [e for e in r.log.read() if e["kind"] == "again"]


@pytest.mark.parametrize("times, says, tries, merged", [(1, HICCUP, 2, True), (2, HICCUP, 3, True), (5, HICCUP, 5, False), (1, "you are not allowed to do this", 1, False)])
def test_a_lost_connection_is_tried_again_and_nothing_else_is(lab, github, times, says, tries, merged):
    lab.script(review=[ASKS_FIRST])
    r = at_gate_2(lab)
    say(lab, r, "pr", *DONE)
    tried = flaky(lab, times, says)
    say(lab, r, "merge", carrier="direct")
    lab.until(r, *DONE)
    assert tried() == tries and len(again(r)) == tries - 1 and bool(r.s.get("merged")) == merged, (r.s, message(lab, r))
    assert merged or (r.state == "ESCALATED" and ("5 times by myself" in top(message(lab, r))) == (tries == 5))
    assert (github()[0]["state"] == "MERGED") == merged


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


def test_a_crash_while_it_waits_adds_no_try(lab, monkeypatch):
    r = lab.run()
    for _ in range(4):
        r.log.append("again", step=r.state, why="x", wait=300)               # the driver died while it waited
    assert "tries that once more by itself" in gates.phrase(r)
    assert len(steps(monkeypatch, r, runs.Stop("no line", again=300), None)) == 1 and r.state == "ESCALATED"


def test_a_changed_plan_is_never_retried(lab, monkeypatch):
    r = lab.run()
    assert len(steps(monkeypatch, r, runs.Stop("somebody changed the plan"), None)) == 1 and r.state == "ESCALATED" and not again(r)


def test_he_can_stop_it_while_it_waits(lab, monkeypatch):
    r = lab.run()
    r.log.append("abort")
    left = steps(monkeypatch, r, None)
    assert r.state == "ABORTED" and len(left) == 1


def test_how_long_it_waits():
    assert [council.soon(x) for x in (["grok: auth", "codex: rate_limit"], ["codex: rate_limit"], ["codex: outage"], ["grok answered nothing"])] == [0, 3600, 300, 300]


def test_a_test_that_fails_although_nothing_changed_asks_for_a_second_look(lab, still, monkeypatch):
    r = approved(lab)
    while not (r.state == "COMPILING" and r.s["n"]):               # the first step was chosen
        runs.STEPS[r.state](r)
    real, guard = build.baseline, goal.contract(r)["invariants"][0]
    slow = {"times": 1}

    def baseline(run):
        out = real(run)
        slow["times"] -= 1
        return out if slow["times"] < 0 else {**out, "holds": [i for i in out["holds"] if i != guard], "fails": [*out["fails"], guard]}
    monkeypatch.setattr(build, "baseline", baseline)
    with pytest.raises(runs.Stop, match="although nothing changed") as e:
        runs.STEPS["COMPILING"](r)
    assert e.value.again == 120 and r.state == "COMPILING"
    runs.STEPS["COMPILING"](r)
    assert r.state == "EXECUTING"
