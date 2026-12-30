"""Run folder, event log, state machine, lock, driver, tick, outbox, stand-in provider."""
import json
import subprocess
import sys
import time

import pytest

from meta_loop import bridge, cli, outbox, run as runs


def steps(monkeypatch, **table):
    monkeypatch.setattr(runs, "STEPS", table)


def test_a_run_records_brief_base_and_bounded_context(lab):
    r = lab.run()
    assert r.state == "INIT" and len(r.id) == 4
    assert r.s["base"] == "main" and r.s["base_commit"] == lab.git("rev-parse", "main")
    assert (r.dir / "00_brief.md").read_text() == "Export the header row for an empty month"
    runs.STEPS["INIT"](r)
    assert r.state == "FRAMING"
    context = (r.dir / "00_repo_context.md").read_text()
    assert "src/export.py" in context and len(context) <= 40_000
    q = lab.run(profile="quick")
    runs.STEPS["INIT"](q)
    assert q.state == "SYNTHESIZING"


def test_context_names_but_never_quotes_a_secret_file(lab):
    (lab.repo / ".env").write_text("PASSWORD=hunter2\n")
    (lab.repo / "README.md").write_text("api_key = sk-abcdefghijklmnopqrstuvwxyz123456\n")
    lab.git("add", "-f", "."), lab.git("commit", "-qm", "oops")
    r = lab.run()
    runs.STEPS["INIT"](r)
    text = (r.dir / "00_repo_context.md").read_text()
    assert "hunter2" not in text and "sk-abcdefghijklmnop" not in text


def test_state_json_is_only_a_summary_of_the_log(lab):
    r = lab.run()
    r.to("FRAMING", chair="claude")
    kept = json.loads((r.dir / "state.json").read_text())
    (r.dir / "state.json").unlink()
    assert runs.Run(r.id).s == kept and kept["chair"] == "claude" and kept["state"] == "FRAMING"


def test_a_finished_file_is_never_made_again_unless_it_changed(lab):
    r, made = lab.run(), []
    make = lambda: made.append(1) or f"text {len(made)}"
    assert r.once("x.md", make) == r.once("x.md", make) == "text 1"
    assert runs.Run(r.id).once("x.md", make) == "text 1"
    (r.dir / "x.md").write_text("tampered")
    assert r.once("x.md", make) == "text 2"


def test_the_transition_is_on_disk_before_the_next_step_starts(lab, monkeypatch):
    r, seen = lab.run(), []
    steps(monkeypatch, INIT=lambda x: x.to("FRAMING"), FRAMING=lambda x: (seen.append(runs.Run(x.id).state), x.to("ABORTED")))
    runs.drive(r)
    assert seen == ["FRAMING"] and r.state == "ABORTED"


def test_one_driver_at_a_time(lab, monkeypatch):
    r = lab.run()
    steps(monkeypatch, INIT=lambda x: pytest.fail("a second driver must not work"))
    with bridge.file_lock(r.dir / "driver.lock", 0):
        assert runs.is_live(r)
        assert runs.drive(r, patience=0.1) is False
    assert not runs.is_live(r)


def test_a_broken_step_asks_the_owner_instead_of_dying(lab, monkeypatch):
    r = lab.run()
    steps(monkeypatch, INIT=lambda x: 1 / 0)
    runs.drive(r)
    assert r.state == "ESCALATED" and r.s["back"] == "INIT" and "ZeroDivisionError" in r.s["why"]


def test_run_returns_within_five_seconds_and_the_driver_is_detached(lab):
    began = time.time()
    p = subprocess.run([sys.executable, "-m", "meta_loop.cli", "run", "--brief", "Export the header", "--project", "project-a"],
                       capture_output=True, text=True, timeout=20)
    assert p.returncode == 0, p.stderr
    assert time.time() - began < 5
    r = runs.Run(p.stdout.split()[0])
    lab.until(r, "FRAMING", *runs.RESTING)


def test_unknown_project_names_the_line_to_add(lab, capsys):
    assert cli.main(["run", "--brief", "x", "--project", "nope"]) == 1
    err = capsys.readouterr().err
    assert "nope:" in err and "global_governor.yaml" in err


def test_a_project_without_logins_cannot_start(lab, capsys):
    p = lab.paths["home"] / "projects.yaml"
    p.write_text(p.read_text().replace(", logins: {}", ""))
    assert cli.main(["run", "--brief", "x", "--project", "project-a"]) == 1
    assert "logins" in capsys.readouterr().err


def test_tick_restarts_only_runs_that_should_be_working(lab):
    working, resting, live = lab.run(), lab.run(), lab.run()
    resting.to("WAITING_GATE_1")
    with bridge.file_lock(live.dir / "driver.lock", 0):
        started = runs.tick()
    assert started == [working.id]
    lab.until(working, "FRAMING", *runs.RESTING)


def test_abort_needs_no_code_and_stops_a_waiting_run(lab):
    r = lab.run()
    r.to("WAITING_GATE_1")
    assert cli.main(["resume", r.id, "--abort"]) == 0
    assert r.state == "ABORTED"


def test_status_fits_a_phone(lab, capsys):
    r = lab.run()
    assert cli.main(["status", r.id]) == 0
    text = capsys.readouterr().out
    assert r.id in text and "INIT" in text and len(text) < 1000
    assert cli.main(["status", r.id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "INIT"


# ---- outbox

def sink(lab, body):
    s = lab.root / "sink.py"
    s.write_text(body)
    p = lab.paths["home"] / "projects.yaml"
    p.write_text(p.read_text().replace("sink: file", f"sink: [{sys.executable}, {s}, '{{file}}']"))


def test_a_message_is_sent_once(lab):
    r = lab.run()
    r.to("WAITING_GATE_1", say=f"Gate 1 for {r.id}")
    outbox.deliver(r), outbox.deliver(r), outbox.deliver(runs.Run(r.id))
    assert lab.sent(r) == [f"Gate 1 for {r.id}"]


def test_a_failing_sink_keeps_the_message_and_tick_sends_it_later_once(lab):
    out = lab.root / "arrived"
    sink(lab, f"import sys,os\nif not os.path.exists({str(lab.root / 'up')!r}): sys.exit(1)\nopen({str(out)!r},'a').write(open(sys.argv[1]).read())")
    r = lab.run()
    r.to("WAITING_GATE_1", say="hello")
    outbox.deliver(r)
    assert not out.exists() and outbox.pending(r)
    (lab.root / "up").touch()
    runs.tick(), runs.tick()
    for _ in range(200):
        if not outbox.pending(r):
            break
        time.sleep(0.05)
    runs.tick(), time.sleep(0.5)
    assert out.read_text() == "hello"


def test_a_hanging_sink_delays_nothing(lab, monkeypatch):
    sink(lab, "import time; time.sleep(60)")
    r = lab.run()
    steps(monkeypatch, INIT=lambda x: x.to("FRAMING", say="on my way"), FRAMING=lambda x: x.to("ABORTED"))
    began = time.time()
    runs.drive(r)
    assert r.state == "ABORTED" and time.time() - began < 2


def test_a_send_cut_off_by_a_crash_is_marked_as_a_possible_repeat(lab):
    r = lab.run()
    r.to("WAITING_GATE_1", say="hello")
    r.log.intent(outbox.pending(r)[0][0], "send")
    outbox.deliver(r)
    [text] = lab.sent()
    assert text.endswith("hello") and "again" in text


# ---- the stand-in provider

@pytest.mark.parametrize("behaviour, kind", [("answer", "ok"), ("bad", "ok"), ("rate_limit", "rate_limit"), ("crash", "task"), ("hang", "task")])
def test_the_stand_in_can_misbehave(lab, behaviour, kind):
    lab.script(claude_council=[behaviour])
    prompt = lab.root / "prompt.txt"
    prompt.write_text("hello")
    rung = {"run": [sys.executable, "-m", "meta_loop.fake", "claude"], "max_minutes": 1 / 30}
    out = bridge.run_cli(rung, lab.root, {"HARNESS_PROMPT": str(prompt)}, lambda: True, 0.5)
    result = bridge.read_result(out["stdout"])
    assert bridge.classify_failure(out["code"], out["stderr"], result, bridge.failure_rules()) == kind
    if behaviour in ("answer", "bad"):
        assert result["result"]
    assert lab.calls() == (["claude:council"] if behaviour in ("answer", "bad") else [])
