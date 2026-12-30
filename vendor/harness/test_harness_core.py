"""Tests for harness_core v2. Run with: python3 -m pytest -q test_harness_core.py

Everything happens in temporary directories with local Git repositories.
No network, no model, no remote. Multi-process tests use the spawn start method,
which is what macOS uses."""
import json
import math
import multiprocessing as mp
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

import harness_core as hc
from harness_core import (Act, ArtifactGate, Breaker, Checkpoint, CommandGate, ContextPolicy, ContextView,
                          ContractChanged, EventLog, GateContext, GateResult, Harness, HarnessError,
                          LanderBusy, Ledger, Limits, SCHEMA, Spend, StaleLease, Tasks, canonical, checksum_check, covers,
                          dom_check, error_signature, file_lock, git, idempotency_key, json_check, overlaps,
                          redact, resource, run_command, scrub, summary_ok, tree_changes, validate_contract)

SPAWN = mp.get_context("spawn")


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def file_gate(ctx):
    """Assertion X holds when X.txt says ok. I: at most one flag file. Any gate shape works."""
    out = {}
    for a in ctx.required:
        if a == "I":
            flags = sorted(p.name for p in (ctx.root / "flags").glob("*"))
            out[a] = (len(flags) <= 1, f"flags: {flags}")
        else:
            p = ctx.root / f"{a}.txt"
            text = p.read_text() if p.exists() else "absent"
            out[a] = GateResult(text == "ok\n", f"{a}.txt is {text!r}")
    return out


def contract(ids="AB", **over):
    c = dict(schema=SCHEMA, project="demo", goal="Ship every file",
             assertions=[dict(id=a, behavior=f"{a}.txt says ok") for a in ids],
             tasks=[dict(id=f"t{a}", owns=[f"{a}.txt", f"src/{a}", f"flags/{a}"], assertions=[a]) for a in ids],
             budget=dict(max_cost=100, max_tokens=1_000_000), max_tries=3)
    c.update(over)
    return c


@pytest.fixture(scope="session")
def seed(tmp_path_factory):
    r = tmp_path_factory.mktemp("seed") / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "README.md").write_text("base\n")
    (r / ".gitignore").write_text("__pycache__/\n.pytest_cache/\nbuild/\n")
    git(r, "add", ".")
    git(r, "commit", "-qm", "base")
    git(r, "checkout", "-q", "-b", "desk")      # keep main free for the lander
    return r


class Project:
    def __init__(self, seed, root, gate=file_gate, **over):
        self.root, self.repo, self.state, self.clock = root, root / "repo", root / "state", Clock()
        shutil.copytree(seed, self.repo, symlinks=True)
        self.h = Harness.init(self.state, self.repo, contract(**over), "owner", gate, self.clock)

    def open(self, gate=file_gate):
        return Harness(self.state, self.repo, gate, self.clock)

    def branch(self, name, files, start="main"):
        git(self.repo, "checkout", "-q", "-B", name, start)
        for path, text in files.items():
            p = self.repo / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        git(self.repo, "add", "-A", "-f")
        git(self.repo, "commit", "-qm", name)
        tip = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        git(self.repo, "checkout", "-q", "desk")
        return tip

    def good(self, a, start="main"):
        return self.branch(f"work-{a}", {f"{a}.txt": "ok\n"}, start)

    def main(self):
        return git(self.repo, "rev-parse", "main").stdout.strip()

    def move_main(self, files):
        """Somebody pushes to main without the harness."""
        git(self.repo, "update-ref", "refs/heads/main", self.branch("outside", files))

    def row(self, task):
        return self.h.tasks.row(task)

    def kinds(self, task=None):
        return [e["kind"] for e in self.h.events.read() if task is None or e.get("task") == task]


@pytest.fixture
def make(seed, tmp_path):
    made = []

    def build(**over):
        made.append(Project(seed, tmp_path / f"p{len(made)}", **over))
        return made[-1]
    yield build
    for p in made:
        p.h.close()


@pytest.fixture
def proof(tmp_path):
    p = tmp_path / "proof.txt"
    p.write_text("evidence")
    return str(p)


# ================================================================ event log and checkpoint

def test_events_are_numbered_without_gaps(tmp_path):
    log = EventLog(tmp_path / "e.jsonl", Clock())
    assert [log.append("a", n=i) for i in range(3)] == [1, 2, 3]
    assert [e["n"] for e in EventLog(tmp_path / "e.jsonl").read(after=1)] == [1, 2]
    assert log.append("big", text="x" * 50_000) == 4 and log.append("after") == 5


def test_event_names_cannot_be_forged(tmp_path):
    log = EventLog(tmp_path / "e.jsonl")
    for bad in (dict(kind=""), dict(kind="a", seq=9), dict(kind="a", ts=1)):
        with pytest.raises((HarnessError, TypeError)):
            log.append(**bad)
    assert log.read() == []


def test_torn_last_line_is_cut_and_reported(tmp_path):
    p = tmp_path / "e.jsonl"
    log = EventLog(p)
    log.append("one")
    with open(p, "ab") as f:
        f.write(b'{"seq":2,"kind":"ha')
    assert [e["kind"] for e in log.read()] == ["one"]
    assert log.append("two") == 3
    assert [e["kind"] for e in log.read()] == ["one", "torn_tail", "two"]
    p.write_bytes(b'{"half')                      # torn before the first line ever finished
    assert log.append("first") == 2


def test_damaged_log_fails_closed(tmp_path):
    p = tmp_path / "e.jsonl"
    p.write_text("not json\n")
    with pytest.raises(HarnessError, match="damaged"):
        EventLog(p).append("x")
    p.write_text('{"kind":"a","seq":1}\n{"kind":"b","seq":3}\n')
    with pytest.raises(HarnessError, match="gap at 2"):
        EventLog(p).read()


def test_intent_without_result_stays_unresolved(tmp_path):
    log = EventLog(tmp_path / "e.jsonl")
    log.append("other"), log.intent("k1", "send"), log.intent("k2", "send"), log.result("k1", "ok")
    assert list(log.unresolved()) == ["k2"]


def test_idempotency_key_depends_only_on_the_action():
    a = idempotency_key("proj", "t1", "notify", {"to": "x", "n": 1})
    assert a == idempotency_key("proj", "t1", "notify", {"n": 1, "to": "x"})
    assert a != idempotency_key("proj", "t1", "notify", {"to": "y", "n": 1})


def test_checkpoint_round_trip_and_tamper(tmp_path):
    c = Checkpoint("p", "d", 3, "h", [{"id": "a"}], {}, {}, {"cost": 1.5}, 9.0)
    c.save(tmp_path / "c.json")
    assert Checkpoint.load(tmp_path / "c.json") == c
    data = c.to_dict()
    with pytest.raises(HarnessError, match="damaged"):
        Checkpoint.from_dict(dict(data, spend={"cost": 0}))
    with pytest.raises(HarnessError, match="schema"):
        Checkpoint.from_dict(dict(data, schema=SCHEMA + 1))
    for other in (dict(data, kind="ledger"), [], None, "x"):
        with pytest.raises(HarnessError, match="not a checkpoint"):
            Checkpoint.from_dict(other)


def test_atomic_write_keeps_the_old_file_on_failure(tmp_path):
    p = tmp_path / "f"
    hc.atomic_write(p, "old")
    with pytest.raises(UnicodeEncodeError):
        hc.atomic_write(p, "new \ud800")
    assert p.read_text() == "old" and os.listdir(tmp_path) == ["f"]


def test_macos_flushes_to_the_disk_itself(monkeypatch, tmp_path):
    """On macOS fsync can stop at the drive's cache. F_FULLFSYNC is the call that does not."""
    calls = []
    monkeypatch.setattr(hc.fcntl, "F_FULLFSYNC", 51, raising=False)
    monkeypatch.setattr(hc.fcntl, "fcntl", lambda fd, op: calls.append(op))
    hc.atomic_write(tmp_path / "f", "x")
    assert calls == [51]


def test_file_lock_excludes_and_times_out(tmp_path):
    with file_lock(tmp_path / "l", 1):
        with pytest.raises(LanderBusy):
            with file_lock(tmp_path / "l", 0.05):
                pass
    with file_lock(tmp_path / "l", 0):
        pass


# ================================================================ breaker

@pytest.mark.parametrize("name", [f for f in Limits.__dataclass_fields__])
@pytest.mark.parametrize("bad", [0, -1, math.nan, math.inf, "3", None, True])
def test_every_limit_is_validated(name, bad):
    with pytest.raises(HarnessError):
        Limits(**{name: bad})


@pytest.mark.parametrize("bad", [dict(max_steps=1.5), dict(alternating=2), dict(alternating=5),
                                 dict(cycle3=3), dict(cycle3=7)])
def test_limit_shapes(bad):
    Limits(alternating=4, cycle3=6)
    with pytest.raises(HarnessError):
        Limits(**bad)


def test_same_result_ladder():
    b = Breaker()
    seen = [b.on_step("ls", "x") for _ in range(16)]
    assert [s for s in seen if s != Act.CONTINUE] == [Act.NUDGE, Act.RESET, Act.ROLLBACK, Act.ESCALATE]
    assert b.paused and b.on_step("something", "new") is Act.ESCALATE       # stays closed until resume


def test_same_error_three():
    b = Breaker()
    assert [b.on_step("t", f"odd {'xyz'[i]}", True) for i in range(3)][-1] is Act.NUDGE
    b = Breaker()
    assert all(b.on_step("t", f"odd {'xyz'[i]}", i != 1) is Act.CONTINUE for i in range(3))
    b = Breaker(Limits(error_recurrence=50))
    assert all(b.on_step(f"t{'abc'[i % 3]}{i}", f"odd {i}", True) is Act.CONTINUE for i in range(9))


def test_alternating():
    b = Breaker()
    r = [b.on_step("AB"[i % 2], "o") for i in range(6)]
    assert r[-1] is Act.NUDGE and r[4] is Act.CONTINUE


def test_three_step_cycle():
    b = Breaker()
    r = [b.on_step("ABC"[i % 3], "o") for i in range(6)]
    assert r[-1] is Act.NUDGE and set(r[:5]) == {Act.CONTINUE} and "three-step" in b.reason
    b = Breaker()
    assert all(b.on_step("ABCABD"[i], "o") is Act.CONTINUE for i in range(6))


def test_half_a_pattern_is_work_not_a_loop():
    for even, odd in (("test", "edit {}"), ("edit {}", "test")):        # one side repeats, the other moves on
        b = Breaker()
        assert all(b.on_step((even, odd)[i % 2].format(i), "o") is Act.CONTINUE for i in range(20))


def test_productive_debug_loop_not_flagged():
    b = Breaker()
    for i in range(40):
        assert b.on_step({"edit": i}, "ok") is Act.CONTINUE
        assert b.on_step("pytest", f"{40 - i} failed in 0.{i:02}s", True) is Act.CONTINUE


NOISY = ["2026-12-28T01:{0:02}:11Z worker[4{0:02}1]: FAILED test_x in 0.{0:02}s pid={0}99 /tmp/pytest-{0}/x at 0x7f{0:06}",
         "2026-12-28 01:{0:02}:11.5+00:00 worker[5{0:02}2]: FAILED test_x in 1.{0:02} seconds PID: {0}7 "
         "/private/var/folders/ab/T{0}/y at 0x10{0:06}"]


@pytest.mark.parametrize("line", NOISY)
def test_identical_failures_with_noise_are_seen_as_identical(line):
    assert len({scrub(line.format(i)) for i in range(30)}) == 1
    b = Breaker(Limits(same_error=50, error_recurrence=50))
    assert [b.on_step("pytest", line.format(i)) for i in range(4)][-1] is Act.NUDGE


def test_noise_in_structured_observations_and_actions():
    b = Breaker()
    acts = [b.on_step({"cmd": f"pytest --basetemp=/tmp/run{i}"}, {"exit": 1, "pid": 100 + i, "duration_ms": i,
                      "procs": [{"pid": i}], "lines": [f"at 12:00:{i:02}"], "obj": Path(f"/tmp/z{i}")}) for i in range(4)]
    assert acts[-1] is Act.NUDGE


def test_scrub_keeps_what_shows_progress():
    assert scrub("40 failed, 2 passed") != scrub("39 failed, 3 passed")
    assert scrub("src/a.py:10: E501") != scrub("src/b.py:10: E501")
    assert scrub("wrote 512 rows") == "wrote 512 rows"


def test_same_error_through_different_actions():
    b = Breaker()
    r = [b.on_step(f"try {i}", f"line {i}\nx.py:{i}0: ValueError: bad header\n", True) for i in range(5)]
    assert r[-1] is Act.NUDGE and set(r[:4]) == {Act.CONTINUE}
    assert error_signature("ok\nx.py:3: KeyError: a\nbye") == error_signature("x.py:9: KeyError: a")
    assert error_signature("KeyError: a") != error_signature("KeyError: b")
    assert error_signature("") == error_signature("   ") and error_signature({"error": "x"})


def test_long_patterns_fit_the_window():
    b = Breaker(Limits(same_result=30))         # v1 kept 20 steps, so this never fired
    assert [b.on_step("a", "b") for _ in range(30)][-1] is Act.NUDGE
    b = Breaker(Limits(denials_in_row=500, denials_recent=60))
    assert [b.on_permission(True) for _ in range(60)][-1] is Act.ESCALATE


@pytest.mark.parametrize("lim,step", [(dict(max_cost=1), dict(cost=1.0)), (dict(max_tokens=100), dict(tokens=100)),
                                      (dict(max_steps=1), {})])
def test_budgets_escalate(lim, step):
    b = Breaker(Limits(**lim))
    assert b.on_step("a", "b", **step) is Act.ESCALATE and "budget reached" in b.reason


@pytest.mark.parametrize("bad", [dict(cost=math.nan), dict(cost=-1), dict(tokens=-1), dict(tokens=1.5), dict(cost="1")])
def test_nonsense_spend_is_refused(bad):
    with pytest.raises(HarnessError):
        Breaker().on_step("a", "b", **bad)


def test_only_active_time_counts():
    c = Clock()
    b = Breaker(Limits(max_seconds=100, max_gap_seconds=30), c)
    c.now += 500                                # before the first step nothing runs
    b.on_step("a", 1)
    c.now += 10
    b.on_step("b", 2)
    assert b.active_seconds == 10
    c.now += 8 * 3600                           # laptop asleep: counts as one gap, not a night
    b.on_step("c", 3)
    assert b.active_seconds == 40
    c.now -= 1000                               # clock stepped back
    b.on_step("d", 4)
    assert b.active_seconds == 40
    c.now += 5
    assert b._escalate("question") is Act.ESCALATE and b.active_seconds == 45
    b.touch()
    c.now += 86_400                             # a day waiting for a person
    b.touch()
    b.on_step("late", "step")
    assert b.active_seconds == 45
    b.resume()
    c.now += 1000
    b.on_step("e", 5)
    assert b.active_seconds == 45
    for _ in range(2):
        c.now += 28
        act = b.on_step("f", c.now)
    assert act is Act.ESCALATE and "active time" in b.reason


def test_denials():
    b = Breaker()
    assert [b.on_permission(True) for _ in range(3)] == [Act.CONTINUE, Act.CONTINUE, Act.ESCALATE]
    b, r = Breaker(), []
    for _ in range(10):
        r += [b.on_permission(True), b.on_permission(False)]
    assert r[18] is Act.ESCALATE and Act.ESCALATE not in r[:18]


def test_thrash():
    b = Breaker()
    assert [b.on_compaction(0) for _ in range(3)][-1] is Act.ESCALATE
    b = Breaker()
    assert [b.on_compaction(1) for _ in range(3)][-1] is Act.ESCALATE
    b = Breaker()
    [b.on_compaction(s) for s in (0, 1, 30)]
    assert b.on_compaction(0) is Act.CONTINUE


def test_stale_sessions():
    b = Breaker()
    assert [b.on_session_end(0) for _ in range(4)] == [Act.CONTINUE, Act.CONTINUE, Act.ROLLBACK, Act.ESCALATE]
    b = Breaker()
    b.on_session_end(0), b.on_session_end(2)
    assert b.stale == 0


def test_resume_keeps_spend_and_adds_only_what_was_granted():
    b = Breaker(Limits(max_cost=10))
    b.on_step("a", "b", cost=10, tokens=5)
    b.resume()
    assert b.on_step("a", "c") is Act.ESCALATE  # still over
    b.resume(cost=5, steps=1, tokens=2, seconds=3)
    assert b.on_step("a", "d") is Act.CONTINUE and b.cost == 10 and b.lim.max_cost == 15
    for bad in (-1, math.inf):
        with pytest.raises(HarnessError):
            b.resume(cost=bad)
    assert b.remaining()["cost"] == 5


def test_resume_clears_the_ladder():
    b = Breaker()
    [b.on_step("ls", "x") for _ in range(16)]
    b.resume()
    assert [b.on_step("ls", "x") for _ in range(4)] == [Act.CONTINUE] * 3 + [Act.NUDGE]


def test_breaker_survives_a_reboot():
    c = Clock()
    b = Breaker(Limits(max_steps=100), c)
    for i in range(5):
        c.now += 10
        b.on_step(f"s{i}", i, cost=1.5, tokens=100)
    b.on_step("x", "same"), b.on_step("x", "same"), b.on_step("x", "same")
    saved = json.loads(json.dumps(b.to_dict()))
    c.now += 6 * 3600
    again = Breaker.from_dict(saved, c)
    assert (again.steps, again.cost, again.tokens, again.active_seconds) == (8, 7.5, 500, 40)
    assert again.on_step("x", "same") is Act.NUDGE          # the pattern continues across the restart
    assert again.active_seconds == 40 + 900
    assert Breaker.from_dict(again.to_dict(), c).to_dict() == again.to_dict()


def test_breaker_record_is_checked():
    d = Breaker().to_dict()
    for bad in (dict(d, schema=1), dict(d, kind="x"), dict(d, cost=-5), dict(d, steps=None),
                dict(d, limits=dict(d["limits"], max_steps=0))):
        with pytest.raises(HarnessError):
            Breaker.from_dict(bad)


# ================================================================ ledger

def test_ledger_needs_every_item_at_head(proof):
    led = Ledger([{"id": "a"}, {"id": "b"}])
    led.record({"a": (True, proof)}, "c1")
    assert not led.done("c1")
    led.record({"b": (True, proof)}, "c2")
    assert not led.done("c2")                   # a was proved on an old commit
    led.record({"a": (True, proof)}, "c2")
    assert led.done("c2") and not led.done("c1")
    led.record({"a": (False, "")}, "c2")
    assert not led.done("c2")                   # regression


@pytest.mark.parametrize("bad", [[], [{}], [{"id": ""}], [{"id": "a"}, {"id": "a"}]])
def test_ledger_rejects_bad_contracts(bad):
    with pytest.raises(HarnessError):
        Ledger(bad)


def test_ledger_copies_its_definitions(proof):
    source = [{"id": "a", "cmd": ["pytest"]}]
    led = Ledger(source)
    source[0]["cmd"][0] = "true"
    led.record({"a": (True, proof)}, "c")
    assert led.items["a"]["cmd"] == ["pytest"]
    led.to_dict()["assertions"][0]["cmd"][0] = "true"
    assert led.done("c")


def test_ledger_checks_the_contract_on_every_use(proof):
    led = Ledger([{"id": "a", "t": "strict"}])
    led.record({"a": (True, proof)}, "c")
    led.record_unit("t", {"a": (True, proof)}, "c")
    led.items["a"]["t"] = "weaker"
    for use in (lambda: led.done("c"), lambda: led.record({"a": (True, proof)}, "c"), lambda: led.unit_landed("t"),
                lambda: led.record_unit("t", {"a": (True, proof)}, "c")):
        with pytest.raises(ContractChanged):
            use()
    with pytest.raises(RuntimeError):           # v1 callers caught this type
        led.done("c")


def test_evidence_must_exist_and_stay_the_same(tmp_path, proof):
    led = Ledger([{"id": "a"}])
    (tmp_path / "empty").write_text("")
    for bad in ("", None, str(tmp_path / "missing.log"), str(tmp_path / "empty"), str(tmp_path)):
        with pytest.raises(HarnessError):
            led.record({"a": (True, bad)}, "c")
    assert not led.done("c")
    led.record({"a": (True, proof)}, "c")
    led.record_unit("t", {"a": (True, proof)}, "c")
    assert led.done("c") and led.unit_landed("t")
    Path(proof).write_text("edited later")
    assert not led.done("c") and not led.unit_landed("t")
    os.unlink(proof)
    assert not led.done("c") and not led.unit_landed("t")


def test_evidence_must_be_inside_the_store(tmp_path, proof):
    store = tmp_path / "store"
    store.mkdir()
    (store / "in.txt").write_text("x")
    led = Ledger([{"id": "a"}], store)
    led.record({"a": (True, "in.txt")}, "c")
    assert led.done("c")
    for outside in (proof, "../proof.txt"):
        with pytest.raises(HarnessError, match="outside"):
            led.record({"a": (True, outside)}, "c")


def test_gate_results_are_all_or_nothing(proof):
    led = Ledger([{"id": "a"}, {"id": "b"}])
    ok = (True, proof)
    for bad, expect in (({"a": ok, "zz": ok}, None), ({"a": ok}, ["a", "b"]), ({"a": ok, "b": ok}, ["a"]),
                        ({"a": ok, "b": ("true", proof)}, None), ({"a": ok, "b": (1, proof)}, None),
                        ({"a": ok, "b": (True, "missing")}, None)):
        with pytest.raises(HarnessError):
            led.record(bad, "c", expect)
        assert led.passed == {}
    with pytest.raises(HarnessError):
        led.record({"a": ok}, "")


def test_units_need_green_known_results(proof):
    led = Ledger([{"id": "a"}])
    for bad in ({}, {"zz": (True, proof)}, {"a": (False, proof)}):
        with pytest.raises(HarnessError):
            led.record_unit("t", bad, "c")
    assert not led.unit_landed("t")


def test_ledger_round_trip(proof):
    led = Ledger([{"id": "a"}])
    led.record({"a": (True, proof)}, "c")
    led.record_unit("t", {"a": (True, proof)}, "c")
    data = json.loads(json.dumps(led.to_dict()))
    again = Ledger.from_dict(data)
    assert again.done("c") and again.unit_landed("t") and again.to_dict() == led.to_dict()
    with pytest.raises(ContractChanged):
        Ledger.from_dict(dict(data, assertions=[{"id": "a", "note": "weaker"}]))
    with pytest.raises(HarnessError, match="schema"):
        Ledger.from_dict(dict(data, schema=1))
    led.revoke()
    assert not led.done("c") and led.unit_landed("t")


# ================================================================ context

def test_context_plan():
    p = ContextPolicy(200_000, 30_000)
    assert p.plan(60_000, 20_000) == "keep"
    assert p.plan(100_000, 85_000) == "keep"                # enough to clear, but far from the limit
    assert p.plan(120_000, 85_000) == "clear_tool_output"
    assert p.plan(120_000, 79_999) == "keep"                # 29,999 is not worth a cache break
    assert p.plan(120_000, 80_000) == "clear_tool_output"
    assert p.plan(165_000, 60_000) == "compact" and p.plan(190_000, 55_000) == "compact"
    assert p.plan(170_000, 100_000) == "clear_tool_output"
    assert p.plan(199_000, 85_000) == "clear_tool_output"   # v1 went straight to compaction here
    assert ContextPolicy(200_000, 90_000).plan(110_000, 0) == "compact"     # reserve sets the limit
    assert ContextPolicy(200_000, 90_000).plan(110_000, 90_000) == "clear_tool_output"


@pytest.mark.parametrize("bad", [dict(reserve=0), dict(reserve=200_000), dict(protect_recent=-1), dict(min_clear=0),
                                 dict(protect_recent=170_000), dict(clear_at=0.9), dict(clear_at=0), dict(compact_at=1)])
def test_context_policy_validation(bad):
    with pytest.raises(HarnessError):
        ContextPolicy(**{"window": 200_000, "reserve": 30_000, **bad})


def test_context_policy_scales_down_for_local_models():
    ContextPolicy(200_000, 30_000, protect_recent=0, min_clear=1)
    p = ContextPolicy.for_window(32_768, 4_096)
    assert p.protect_recent == 8_192 and p.plan(20_000, 16_000) == "clear_tool_output"
    assert ContextPolicy.for_window(1_000_000, 30_000).protect_recent == 50_000


def history(n, tool=2_000, own=300):
    return [dict(seq=i, tokens=tool + own, tool_tokens=tool, ref=f"blob/{i}", content=f"c{i}") for i in range(1, n + 1)]


def test_150_turns_keep_the_prompt_cache_warm():
    """The prompt may be rewritten a handful of times, not on every turn past the threshold."""
    view, before, breaks = ContextView(ContextPolicy(200_000, 30_000), 5_000), [], 0
    for n in range(1, 151):
        h = history(n)
        view.advance(h)
        now = view.render(h)
        breaks += now[:len(before)] != before
        before = now
        assert view.used(h) < view.policy.limit
    assert breaks == view.rewrites and 1 <= breaks <= 6


def test_clearing_keeps_recent_output_and_references():
    view, h = ContextView(ContextPolicy(200_000, 30_000)), history(60)
    assert view.advance(h) == "clear_tool_output"
    out = view.render(h)
    assert out[0] == {"seq": 1, "cleared": "blob/1"} and out[-1] == {"seq": 60, "content": "c60"}
    kept = [x for x in out if "content" in x]
    assert len(kept) == 25                      # 50,000 protected tokens at 2,000 each
    assert view.advance(h) == "keep" and view.rewrites == 1


def test_one_huge_result_is_not_cleared():
    view = ContextView(ContextPolicy(200_000, 30_000))
    h = history(1, tool=165_000)
    assert view.advance(h) == "compact" and view.render(h) == [{"seq": 1, "content": "c1"}]
    view = ContextView(ContextPolicy(200_000, 30_000))
    assert view.advance(history(1, tool=130_000)) == "keep" and view.rewrites == 0


def test_view_needs_complete_history_with_references():
    view = ContextView(ContextPolicy(200_000, 30_000))
    with pytest.raises(HarnessError, match="in order"):
        view.advance(history(5)[1:])
    h = history(2)
    del h[0]["ref"]
    with pytest.raises(HarnessError, match="reference"):
        view.advance(h)


def test_compaction_is_verified_and_survives_a_restart():
    view = ContextView(ContextPolicy(200_000, 30_000))
    h = [dict(seq=i, tokens=4_000, content=f"c{i}") for i in range(1, 42)]
    assert view.advance(h) == "compact"
    first = ContextView(ContextPolicy(200_000, 30_000))
    assert first.compact(h, 1, "T1", ["T1"], 1_999)[0] and not first.compact(h, 1, "T1", ["T1"], 1_999)[0]
    assert view.compact(h, 30, "we did things", ["T1"], 500) == (False, ["T1"]) and view.used(h) == 164_000
    assert view.compact(h, 30, "T1 next: run tests", ["T1"], 500) == (True, [])
    assert view.used(h) == 11 * 4_000 + 500 and view.render(h)[0]["through"] == 30
    again = ContextView.from_dict(json.loads(json.dumps(view.to_dict())))
    assert again.render(h) == view.render(h) and again.used(h) == view.used(h)


def test_summary_anchors_match_whole_tokens():
    ok = lambda s, a, old=1000, new=100: summary_ok(s, a, old, new)
    assert ok("T1 abc next", ["T1", "abc"]) == (True, [])
    assert ok("T1 next", ["T1", "abc"]) == (False, ["abc"])
    assert ok("(T1), `src/a.py`. T2.", ["T1", "src/a.py", "T2"])[0]
    for text, anchor in (("T10 x", "T1"), ("sub/T1", "T1"), ("xT1", "T1"), ("T1.2", "T1"), ("T1-b", "T1"),
                         ("lib/src/a.py", "src/a.py"), ("src/a.pyc", "src/a.py"), ("abcdef", "abc")):
        assert ok(text, [anchor]) == (False, [anchor])


@pytest.mark.parametrize("args", [("T1", [], 1000, 100), ("T1", [""], 1000, 100), ("T1", [None], 1000, 100),
                                  ("T1", ["T1"], 0, 0), ("T1", ["T1"], 0, -5), ("T1", ["T1"], -1000, -900),
                                  ("T1", ["T1"], 1000, 500), ("T1", ["T1"], 1000, 0)])
def test_summary_edge_inputs_fail(args):
    assert summary_ok(*args)[0] is False


# ================================================================ resources

def test_resource_overlap():
    assert overlaps(["src"], ["src/billing/x.py"]) and overlaps(["src/billing/x.py"], ["SRC/"])
    assert overlaps(["."], ["anything"]) and overlaps(["./a//b"], ["a/b"]) and overlaps(["db:orders"], ["DB:Orders"])
    assert not overlaps(["src/bill"], ["src/billing"]) and not overlaps(["db:a"], ["db:b"])
    assert not overlaps(["db:orders"], ["."]) and not overlaps([], ["a"])
    assert covers(["app/[slug]"], "app/[slug]/page.tsx") and covers(["src"], "src/a:b*?.py")
    assert not covers(["src"], "tests/x.py") and not covers(["db:src"], "src/x")


@pytest.mark.parametrize("bad", ["", " ", None, "/etc", "../up", "a/../b", "src/*.py", "a?b", "a\\b"])
def test_bad_resource_names(bad):
    with pytest.raises(HarnessError):
        resource(bad)


# ================================================================ tasks

def tasks(clock=None, **kw):
    return Tasks(clock=clock or Clock(0), **kw)


def test_lease_fencing():
    t = tasks()
    t.add("a")
    a = t.claim("w1", ttl=10, now=0)
    assert t.claim("w2", now=5) is None
    b = t.claim("w2", ttl=10, now=11)
    assert b == ("a", 2)
    assert not t.finish(*a, ok=True, now=12) and t.finish(*b, ok=True, now=12)
    assert t.claim("w3", now=99) is None


def test_expiry_boundary_belongs_to_the_next_worker():
    t = tasks()
    t.add("a")
    c = t.claim("w", ttl=10, now=0)
    assert t.live(*c, now=9.99)
    for late in (10, 11):                       # nobody has taken over yet, and it is still too late
        with pytest.raises(StaleLease, match="expired"):
            t.live(*c, now=late)
        assert not t.heartbeat(*c, now=late) and not t.finish(*c, ok=True, now=late)
    assert t.claim("next", now=10) == ("a", 2)


def test_heartbeat_extends_and_never_shortens():
    t = tasks()
    t.add("a")
    c = t.claim("w", ttl=100, now=0)
    assert t.heartbeat(*c, ttl=10, now=1) and t.row("a")["expires"] == 100
    assert t.heartbeat(*c, ttl=200, now=50) and t.row("a")["expires"] == 250
    assert not t.heartbeat("a", 99, now=60)
    for bad in (0, math.inf):
        with pytest.raises(HarnessError):
            t.heartbeat(*c, ttl=bad)


def test_failures_end_in_a_visible_poisoned_state():
    t = tasks(max_tries=3)
    t.add("a")
    for i in range(3):
        assert t.finish(*t.claim("w", now=i), ok=False, now=i, reason="red")
    assert t.row("a")["state"] == "poisoned" and t.row("a")["reason"] == "red" and t.claim("w", now=9) is None
    t.resume("a")
    assert t.claim("w", now=9) and t.row("a")["tries"] == 0


def test_expired_leases_count_and_poison():
    t = tasks(max_tries=2)
    t.add("a")
    t.claim("w", ttl=1, now=0)
    assert t.claim("w", ttl=1, now=5) == ("a", 2)
    assert [r["id"] for r in t.sweep(now=10)] == ["a"]      # no claim needed to notice
    assert t.row("a")["state"] == "poisoned"


def test_handing_back_costs_nothing():
    t = tasks(max_tries=1)
    t.add("a")
    for _ in range(5):
        t.release(*t.claim("w"), reason="429")
    c = t.claim("w")
    n = t.handover(*c, worker="codex")
    assert n == ("a", c.token + 1) and t.row("a")["owner"] == "codex" and t.row("a")["tries"] == 0
    for stale in (lambda: t.release(*c), lambda: t.handover(*c, worker="x"), lambda: t.escalate(*c, reason="x"),
                  lambda: t.reject(*c, reason="x"), lambda: t.publishing(*c)):
        with pytest.raises(StaleLease, match="another worker"):
            stale()
    with pytest.raises(HarnessError):
        t.handover(*n, worker="")


def test_dependencies_gate_claims():
    t = tasks()
    t.load([dict(id="c", depends_on=["b"]), dict(id="b", depends_on=["a"]), dict(id="a")])
    a = t.claim("w")
    assert a.task == "a" and t.claim("w") is None
    t.finish(*a, ok=True)
    assert t.claim("w").task == "b"


def test_bad_graphs_are_refused():
    t = tasks()
    for bad in ([dict(id="a", depends_on=["b"]), dict(id="b", depends_on=["a"])], [dict(id="a", depends_on=["a"])],
                [dict(id="a"), dict(id="a")], [dict(id="a", depends_on=["ghost"])], [dict(id="../x")], [dict(id="")], [dict(id=5)],
                [dict(id="a", owns=["/etc"])]):
        with pytest.raises(HarnessError):
            t.load(bad)
        assert t.rows() == []                   # nothing half written


def test_overlapping_work_is_not_leased_twice():
    t = tasks()
    t.add("a", owns=["src/billing"])
    t.add("b", owns=["src/billing/export.py"])
    t.add("c", owns=["docs"])
    assert [t.claim("w").task, t.claim("w").task, t.claim("w")] == ["a", "c", None]


def test_priority_then_most_unlucky_first():
    t = tasks()
    t.add("a"), t.add("b"), t.add("z", priority=5)
    t._set("b", rebase_retries=2)
    assert [t.claim("w").task for _ in range(3)] == ["z", "b", "a"]
    assert t.claim("w", task="a") is None


def test_task_argument_checks():
    for bad in (0, -1, 1.5, True):
        with pytest.raises(HarnessError):
            Tasks(max_tries=bad)
    t = tasks()
    t.add("a")
    for worker, ttl in (("", 9), (None, 9), ("w", 0), ("w", math.nan), ("w", math.inf)):
        with pytest.raises(HarnessError):
            t.claim(worker, ttl)
    with pytest.raises(HarnessError, match="unknown task"):
        t.row("nope")
    for call in (lambda: t.resume("a"), lambda: t.landed("a", "c"), lambda: t.retry("a", "x")):
        with pytest.raises(HarnessError):
            call()


def test_escalated_tasks_wait_for_a_person():
    t = tasks()
    t.add("a")
    c = t.claim("w")
    t.escalate(*c, reason="which API?")
    assert t.claim("w") is None
    with pytest.raises(StaleLease, match="escalated"):
        t.live(*c)
    t.resume("a")
    assert t.claim("w").token == c.token + 1


def test_only_lock_errors_are_retried(monkeypatch):
    t, calls = tasks(), []
    monkeypatch.setattr(hc.time, "sleep", lambda s: calls.append(s))

    def flaky(message, times):
        left = [times]

        def call():
            if left[0]:
                left[0] -= 1
                raise sqlite3.OperationalError(message)
            return "ok"
        return call
    assert t._retry(flaky("database is locked", 3)) == "ok" and len(calls) == 3
    with pytest.raises(sqlite3.OperationalError):
        t._retry(flaky("database is busy", 99))
    assert len(calls) == 3 + 5                  # six attempts, then the error is passed on
    with pytest.raises(sqlite3.OperationalError):
        t._retry(flaky("disk I/O error", 1))
    assert len(calls) == 8


def test_database_settings_and_rollback(tmp_path):
    t = Tasks(tmp_path / "t.db")
    assert t.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert t.db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert t.db.execute("PRAGMA synchronous").fetchone()[0] == 2
    with pytest.raises(ZeroDivisionError):
        with t.tx():
            t.add("a")
            t.put("k", 1)
            1 / 0
    assert t.rows() == [] and t.get("k", "none") == "none" and not t.db.in_transaction
    t.add("b")
    assert [r["id"] for r in Tasks(tmp_path / "t.db").rows()] == ["b"]
    with pytest.raises(sqlite3.OperationalError):           # not a lock problem: no silent retries
        t._retry(lambda: t.db.execute("SELECT * FROM nowhere"))


# ================================================================ spend

def spend(cost=10, tokens=1000):
    t = tasks()
    t.add("a"), t.add("b")
    return t, Spend(t, cost, tokens), t.claim("w", ttl=100)


def test_reserve_settle_and_repeat():
    t, s, c = spend()
    assert s.reserve(*c, "k", {"q": 1}, 5, 100).status == "new"
    assert s.reserve(*c, "k", {"q": 1}, 5, 100).status == "unknown"         # still in flight
    assert s.settle("k", {"q": 1}, 2, 50, "r1") == ("a", False, True)
    assert s.settle("k", {"q": 1}, 2, 50, "r1") == ("a", False, False)      # delivered twice, charged once
    assert s.reserve(*c, "k", {"q": 1}, 5, 100) == ("settled", "r1")
    assert (s.totals()["cost"], s.totals()["tokens"], s.totals()["open"]) == (2, 50, 0)
    for bad in (lambda: s.reserve(*c, "k", {"q": 2}), lambda: s.settle("k", {"q": 2}, 1, 1, "r1"),
                lambda: s.settle("k", {"q": 1}, 2, 50, "r2"), lambda: s.settle("ghost", {}, 1, 1, "r")):
        with pytest.raises(HarnessError):
            bad()


def test_open_reservations_hold_the_budget():
    t, s, c = spend(cost=10, tokens=1000)
    assert s.reserve(*c, "a", 0, 6, 10).status == "new"
    assert s.reserve(*c, "b", 0, 6, 10).status == "denied"
    assert s.reserve(*c, "b", 0, 1, 991).status == "denied"
    assert s.reserve(*c, "b", 0, 4, 990).status == "new"
    s.void("b")
    assert s.reserve(*c, "b", 0, 4, 10).status == "new"     # confirmed never sent: usable again
    s.settle("a", 0, 1, 1, "r")
    with pytest.raises(HarnessError):
        s.void("a")


def test_spending_exactly_the_budget_is_allowed():
    t, s, c = spend(cost=10, tokens=1000)
    assert s.reserve(*c, "k", 0, 10, 1000).status == "new" and s.settle("k", 0, 10, 1000, "r")[1] is False
    Spend(t, 1, 1)


def test_overspend_is_recorded_in_full():
    t, s, c = spend()
    s.reserve(*c, "k", 0, 5, 100)
    assert s.settle("k", 0, 7, 100, "r") == ("a", True, True)
    assert s.totals()["cost"] == 7 and s.totals()["open"] == 0
    s.reserve(*c, "t", 0, 1, 10)
    assert s.settle("t", 0, 1, 11, "r")[1] is True
    s.reserve(*c, "u", 0, 1, 10)
    s.grant(0, 0)
    assert s.settle("u", 0, 1, 10, "r")[1] is False


def test_dead_workers_do_not_hold_the_budget_but_effects_stay_unknown():
    t, s, c = spend()
    s.reserve(*c, "call", 0, 5, 100)
    s.reserve(*c, "mail", 0, 0, 0, kind="effect")
    s.orphan("a")
    assert s.totals()["open"] == 1 and s.totals()["cost"] == 5
    assert [(e["key"], e["what"]) for e in s.unknown_effects()] == [("mail", "0")] and s.unknown_effects("b") == []
    assert s.settle("call", 0, 1, 10, "late receipt") == ("a", False, True) and s.totals()["cost"] == 1


def test_spend_argument_checks():
    t, s, c = spend()
    for bad in (dict(key=""), dict(kind="magic"), dict(cost=-1), dict(cost=math.nan), dict(cost=-math.inf, tokens=0),
                dict(cost=math.inf), dict(tokens=1.5), dict(tokens=-1)):
        with pytest.raises(HarnessError):
            s.reserve(*c, **{"key": "k", "payload": 0, **bad})
    s.reserve(*c, "k", 0, 1, 1)
    for bad in ((-1, 1, "r"), (1, -1, "r"), (1, 1.5, "r"), (1, 1, ""), (math.inf, 1, "r")):
        with pytest.raises(HarnessError):
            s.settle("k", 0, *bad)
    with pytest.raises(StaleLease):
        s.reserve("a", 99, "z", 0)
    for bad in ((0, 5), (math.inf, 5), (5, 0), (5, 1.5)):
        with pytest.raises(HarnessError):
            Spend(t, *bad)


# ================================================================ gates

def ctx(root, *ids):
    scratch = Path(root).parent / "scratch"
    scratch.mkdir(exist_ok=True)
    return GateContext(Path(root), "c", ids, scratch, hc.gate_env(scratch))


def test_command_gate(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    py = sys.executable
    out = CommandGate({"a": [py, "-c", "print('fine')"], "b": [py, "-c", "raise SystemExit(3)"],
                       "c": ["/no/such/tool"]})(ctx(root, "a", "b", "c", "d"))
    assert out["a"].ok and "fine" in out["a"].output and not out["b"].ok and "[exit 3]" in out["b"].output
    assert not out["c"].ok and "cannot start" in out["c"].output and "d" not in out


def test_command_gate_runs_a_shared_suite_once(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    cmd = [sys.executable, "-c", "open('../count','a').write('x')"]
    CommandGate({"a": cmd, "b": cmd})(ctx(root, "a", "b"))
    assert (tmp_path / "count").read_text() == "x"


def test_commands_time_out_and_leave_nothing_running(tmp_path):
    began = time.monotonic()
    code, _ = run_command(["/bin/sh", "-c", "sleep 30"], tmp_path, os.environ, 0.3)
    assert code is None and time.monotonic() - began < 5
    code, out = run_command(["/bin/sh", "-c", "(sleep 1; touch left) & echo started"], tmp_path, os.environ, 5)
    assert code == 0 and "started" in out
    time.sleep(1.3)
    assert not (tmp_path / "left").exists()


def test_gate_environment_has_no_credentials(tmp_path, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "GH_TOKEN", "MY_SECRET", "GIT_DIR", "SSH_AUTH_SOCK"):
        monkeypatch.setenv(name, "x")
    env = hc.gate_env(tmp_path)
    assert not {"ANTHROPIC_API_KEY", "GH_TOKEN", "MY_SECRET", "GIT_DIR", "SSH_AUTH_SOCK"} & set(env)
    assert "PATH" in env and "no:cacheprovider" in env["PYTEST_ADDOPTS"]


def test_artifact_checks(tmp_path):
    (tmp_path / "r.json").write_text(json.dumps({"rows": [{"id": 1, "name": "a"}, {"id": "2", "name": "b"}]}))
    (tmp_path / "p.html").write_text("<main id=top><!-- <table> --><p id='x'>table</p></main>")
    sha = hc.hashlib.sha256((tmp_path / "p.html").read_bytes()).hexdigest()
    g = ArtifactGate({"sum": checksum_check("p.html", sha), "badsum": checksum_check("p.html", "0"),
                      "rows": json_check("r.json", {"id": int, "name": str}, rows="rows"),
                      "doc": json_check("r.json", {"rows": list}),
                      "dom": dom_check("p.html", ids=["top", "x"], tags=["main"]),
                      "nodom": dom_check("p.html", ids=["y"], tags=["table"])})
    out = g(ctx(tmp_path, *g.checks))
    assert {k: v.ok for k, v in out.items()} == dict(sum=True, badsum=False, rows=False, doc=True, dom=True, nodom=False)
    assert "row 1: id" in out["rows"].output and "#y" in out["nodom"].output and "table" in out["nodom"].output
    (tmp_path / "r.json").write_text('{"rows": []}')
    assert not json_check("r.json", {"id": int}, rows="rows")(tmp_path)[0]      # no rows prove nothing


def test_secrets_are_blanked_in_traces():
    assert redact({"cmd": "curl -H sk-abcdefghijklmnop1234"}) == {"cmd": "curl -H <secret>"}
    assert redact("task-list sk-1") == "task-list sk-1"


# ================================================================ contract

@pytest.mark.parametrize("change", [
    dict(schema=1), dict(project=""), dict(goal=" "), dict(assertions=[]), dict(assertions=None), dict(tasks=[]), dict(tasks=None),
    dict(assertions=[dict(id="A", behavior="x"), dict(id="A", behavior="y")]), dict(main="../x"), dict(main="a..b"), dict(main="-x"),
    dict(assertions=[dict(id="A", behavior="")]), dict(assertions=[dict(id="A", behavior="b", cmd="pytest")]),
    dict(assertions=[dict(id="A", behavior="b", cmd=[])]), dict(assertions=[dict(id="A", behavior="b", cmd=["ls", 5])]), dict(invariants=["Z"]), dict(protected=["/etc"]),
    dict(tasks=[dict(id="t", owns=["a"], assertions=["Z"])]), dict(tasks=[dict(id="t", owns=["a"], assertions=[])]),
    dict(tasks=[dict(id="t", owns=[], assertions=["A"])]), dict(tasks=[dict(owns=["a"], assertions=["A"])]), dict(tasks=["t"]),
    dict(invariants=["A"], tasks=[dict(id="t", owns=["a"], assertions=[])]),
    dict(limits=dict(max_steps=0)), dict(budget={}), dict(budget=dict(max_cost=0, max_tokens=5)),
    dict(budget=dict(max_cost=5, max_tokens=0)), dict(budget=dict(max_cost=5, max_tokens=1.5))])
def test_bad_contracts_are_refused(change):
    validate_contract(contract("A", budget=dict(max_cost=1, max_tokens=1)))
    with pytest.raises(HarnessError):
        validate_contract(contract("A", **change))


def test_every_assertion_needs_somebody_to_prove_it():
    c = contract("AB")
    c["tasks"].pop()
    with pytest.raises(HarnessError, match="no task proves"):
        validate_contract(c)
    validate_contract(dict(c, invariants=["B"]))


def test_contract_file_cannot_be_edited_after_approval(make):
    p = make()
    path = p.state / "contract.json"
    c = json.loads(path.read_text())
    path.write_text(json.dumps(dict(c, goal="Something easier")))
    with pytest.raises(ContractChanged):
        p.open()
    path.write_text(json.dumps(c, indent=7))    # layout does not matter
    p.open().close()


def test_ledger_must_match_the_contract(make):
    p = make()
    p.h.tasks.put("ledger", Ledger([{"id": "A", "behavior": "weaker"}]).to_dict())
    with pytest.raises(ContractChanged):
        p.h.ledger()


def test_init_and_open_refuse_unsafe_starts(make, tmp_path):
    p = make()
    with pytest.raises(HarnessError, match="already holds"):
        Harness.init(p.state, p.repo, contract(), "owner")
    with pytest.raises(HarnessError, match="approve"):
        Harness.init(tmp_path / "n", p.repo, contract(), "")
    with pytest.raises(HarnessError):
        Harness.init(tmp_path / "n", p.repo, contract(main="nope"), "owner")
    with pytest.raises(HarnessError, match="no harness state"):
        Harness(tmp_path / "n", p.repo)
    assert oct((p.state).stat().st_mode)[-3:] == "700"


# ================================================================ landing

def test_land_moves_main_and_records_proof(make):
    p = make(ids="A")
    c, before = p.h.claim("w"), p.main()
    assert p.h.verify(*c, p.good("A")).status == "green" and p.main() == before
    out = p.h.land(*c, "work-A")
    assert out == ("landed", p.main()) and p.main() != before
    assert git(p.repo, "rev-parse", "main^1", "main^2").stdout.split() == [before, git(p.repo, "rev-parse", "work-A").stdout.strip()]
    assert p.row("tA")["state"] == "landed" and p.h.ledger().unit_landed("tA")
    assert git(p.repo, "for-each-ref", "refs/harness").stdout == ""
    assert json.loads((p.state / "ledger.json").read_text())["units"]["tA"]["commit"] == p.main()
    assert Checkpoint.load(p.state / "checkpoint.json").head == p.main()
    assert p.h.land(*c, "work-A").status == "stale"


def test_landing_everything_is_not_completion(make):
    """Units landed is one fact. The whole contract holding at HEAD is another."""
    p = make(ids="AB")
    a = p.h.claim("w")
    p.h.land(*a, p.good("A"))
    assert p.h.audit() == ("unfinished", "not landed: ['tB']") and not p.h.complete()
    p.h.land(*p.h.claim("w"), p.good("B"))
    assert not p.h.complete()                   # both landed, nobody has checked the whole
    assert p.h.audit() == ("done", p.main()) and p.h.complete()
    p.move_main({"A.txt": "broken\n"})
    assert not p.h.complete() and p.h.ledger().unit_landed("tA") and p.row("tA")["state"] == "landed"
    assert p.h.audit().status == "failed" and not p.h.complete()


def test_a_sibling_landing_later_does_not_undo_a_unit(make):
    p = make(ids="ABC")
    for a in "ABC":
        assert p.h.land(*p.h.claim("w", task=f"t{a}"), p.good(a)).status == "landed"
        assert all(x["landed"] for x in p.h.status()["tasks"] if x["state"] == "landed")
    assert p.h.status()["counts"] == {"landed": 3}


def test_audit_that_cannot_finish_revokes_earlier_passes(make):
    p = make(ids="A")
    p.h.land(*p.h.claim("w"), p.good("A"))
    p.h.audit()
    assert p.h.complete()

    def broken(ctx):
        raise OSError("disk full")
    assert p.h.audit(broken).status == "failed" and not p.h.complete()
    assert p.h.audit().status == "done" and p.h.complete()
    assert p.h.audit(lambda ctx: {"A": (False, "red")}).status == "failed" and not p.h.complete()


def test_red_work_never_lands_and_tries_are_bounded(make):
    p = make(ids="A", max_tries=3)
    c, before = p.h.claim("w"), p.main()
    p.branch("bad", {"A.txt": "no\n"})
    assert [p.h.land(*c, "bad").status for _ in range(3)] == ["rejected", "rejected", "poisoned"]
    assert p.main() == before and p.h.claim("w") is None
    assert len(p.h.packet("tA")["failed_approaches"]) == 3
    p.h.resume("tA", "owner", "fixed the spec")
    assert p.h.land(*p.h.claim("w"), p.good("A")).status == "landed"


def test_a_rejection_leaves_a_normal_lease(make):
    p = make(ids="A")
    c = p.h.claim("w")
    p.branch("bad", {"A.txt": "no\n"})
    p.h.land(*c, "bad")
    assert p.row("tA")["expires"] == p.clock.now + Tasks.LEASE


BROKEN_GATES = {
    "raises": lambda ctx: 1 / 0,
    "incomplete": lambda ctx: {},
    "extra": lambda ctx: {**file_gate(ctx), "zz": (True, "x")},
    "truthy": lambda ctx: {a: (1, "x") for a in ctx.required},
    "string": lambda ctx: {a: ("true", "x") for a in ctx.required},
    "silent": lambda ctx: {a: (True, " ") for a in ctx.required},
    "bare": lambda ctx: {a: True for a in ctx.required},
    "not a mapping": lambda ctx: True,
}


@pytest.mark.parametrize("name", BROKEN_GATES)
def test_untrustworthy_gates_fail_closed(make, name):
    p = make(ids="A")
    c, before = p.h.claim("w"), p.main()
    assert p.h.land(*c, p.good("A"), BROKEN_GATES[name]).status == "rejected"
    assert p.main() == before and p.row("tA")["tries"] == 1


def test_incomplete_results_name_the_missing_assertion(make):
    p = make(ids="AB", tasks=[dict(id="t", owns=["."], assertions=["A", "B"])])
    out = p.h.land(*p.h.claim("w"), p.branch("w", {"A.txt": "ok\n", "B.txt": "ok\n"}), lambda ctx: {"A": (True, "x")})
    assert out.status == "rejected" and "missing ['B']" in out.detail


def dirty(action):
    def gate(ctx):
        action(ctx.root)
        return file_gate(ctx)
    return gate


def hidden_edit(root):
    (root / "README.md").write_text("changed")
    subprocess.run(["git", "update-index", "--assume-unchanged", "README.md"], cwd=root, check=True)


@pytest.mark.parametrize("action", [
    lambda r: (r / "README.md").write_text("changed"), lambda r: (r / "README.md").unlink(),
    lambda r: (r / "new.py").write_text("x"), hidden_edit,
    lambda r: ((r / "build").mkdir(), (r / "build/app.o").write_text("x")),             # ignored by .gitignore
    lambda r: ((r / "__pycache__").mkdir(), (r / "__pycache__/evil.py").write_text("x")),
    lambda r: git(r, "commit", "-q", "--allow-empty", "-m", "sneaky")])
def test_gates_that_change_the_tree_prove_nothing(make, action):
    p = make(ids="A")
    c, before = p.h.claim("w"), p.main()
    out = p.h.land(*c, p.good("A"), dirty(action))
    assert out.status == "rejected" and ("changed or left" in out.detail or "moved HEAD" in out.detail)
    assert p.main() == before
    assert p.h.land(*c, "work-A").status == "landed"        # nothing from the bad run is left behind


def test_tool_caches_are_forgiven(make):
    def caches(r):
        for f in ("__pycache__/m.cpython-310.pyc", ".pytest_cache/v/x", "src/.mypy_cache/a.json", ".ruff_cache/0/1"):
            (r / f).parent.mkdir(parents=True, exist_ok=True)
            (r / f).write_text("x")
    p = make(ids="A")
    assert p.h.land(*p.h.claim("w"), p.good("A"), dirty(caches)).status == "landed"


def test_tracked_files_in_a_cache_folder_are_still_checked(tmp_path, seed):
    r = tmp_path / "r"
    shutil.copytree(seed, r)
    (r / ".ruff_cache").mkdir()
    (r / ".ruff_cache/kept").write_text("1")
    git(r, "add", "-f", ".")
    git(r, "commit", "-qm", "x")
    assert tree_changes(r, "HEAD", tmp_path) == []
    (r / ".ruff_cache/kept").write_text("2")
    assert tree_changes(r, "HEAD", tmp_path) == [".ruff_cache/kept"]


def test_contract_can_allow_scratch_folders(make):
    install = dirty(lambda r: ((r / "node_modules").mkdir(), (r / "node_modules/x.js").write_text("x")))
    p = make(ids="A")
    assert p.h.land(*p.h.claim("w"), p.good("A"), install).status == "rejected"
    p = make(ids="A", scratch=["node_modules"])
    assert p.h.land(*p.h.claim("w"), p.good("A"), install).status == "landed"


def test_real_pytest_gate_with_default_settings(make):
    cmd = [sys.executable, "-m", "pytest", "-q", "src"]
    p = make(ids="A", assertions=[dict(id="A", behavior="tests pass", cmd=cmd)], gate=None)
    files = {"src/A/mod.py": "def f():\n    return 1\n", "src/A/test_mod.py": "from mod import f\ndef test_f():\n    assert f() == 1\n"}
    p.branch("w", files)
    c = p.h.claim("w")
    out = p.h.land(*c, "w")
    assert out.status == "landed", out.detail
    assert "1 passed" in Path(p.h.ledger().units["tA"]["proof"]["A"]["evidence"]).read_text()


def test_artifact_gate_lands_non_code_work(make):
    p = make(ids="A", gate=ArtifactGate({"A": json_check("A.txt", {"ok": bool})}))
    c = p.h.claim("w")
    p.branch("bad", {"A.txt": '{"ok": 1}'})
    p.branch("good", {"A.txt": '{"ok": true}'})
    assert p.h.land(*c, "bad").status == "rejected" and p.h.land(*c, "good").status == "landed"


def test_scope_and_protected_files(make):
    p = make(ids="A", protected=["src/A/golden"])
    c = p.h.claim("w")
    for files, word in (({"A.txt": "ok\n", "B.txt": "ok\n"}, "scope"), ({"A.txt": "ok\n", "src/A/golden/x": "1"}, "protected")):
        out = p.h.land(*c, p.branch("w", files))
        assert out.status == "rejected" and word in out.detail


def test_deleting_or_moving_a_foreign_file_is_out_of_scope(make):
    p = make(ids="A")
    git(p.repo, "checkout", "-q", "-B", "mv", "main")
    git(p.repo, "mv", "README.md", "A.txt")
    git(p.repo, "commit", "-qm", "mv")
    git(p.repo, "checkout", "-q", "desk")
    out = p.h.land(*p.h.claim("w"), "mv")
    assert out.status == "rejected" and "README.md" in out.detail


def test_odd_branches(make):
    p = make(ids="A", max_tries=9)
    c = p.h.claim("w")
    git(p.repo, "branch", "None", p.good("A"))
    assert "nothing to land" in p.h.land(*c, "main").detail
    git(p.repo, "checkout", "-q", "--orphan", "alien")
    git(p.repo, "commit", "-qm", "alien")
    git(p.repo, "checkout", "-q", "desk")
    assert "no history" in p.h.land(*c, "alien").detail
    for bad in (None, "", "--help", "nope"):
        with pytest.raises(HarnessError):
            p.h.land(*c, bad)
    assert p.row("tA")["tries"] == 2            # a typo is not a failed try


def test_main_must_not_be_checked_out(make):
    p = make(ids="A")
    c, tip = p.h.claim("w"), p.good("A")
    git(p.repo, "checkout", "-q", "main")
    with pytest.raises(HarnessError, match="checked out"):
        p.h.land(*c, tip)
    git(p.repo, "checkout", "-q", "desk")
    assert p.h.land(*c, tip).status == "landed"


# ---------------------------------------------------------------- siblings

def test_stuck_publishing_becomes_retry(make):
    """Set 1 wedged here: two tasks approved on one base, the first lands, the second never could."""
    p = make(ids="AB", max_tries=1)
    a, b = p.h.claim("wa"), p.h.claim("wb")
    assert p.h.prepare(*a, p.good("A")).status == p.h.prepare(*b, p.good("B")).status == "prepared"
    assert p.h.publish("tA").status == "landed"
    assert p.h.publish("tB").status == "retry"
    row = p.row("tB")
    assert (row["state"], row["tries"], row["rebase_retries"], row["candidate"]) == ("leased", 0, 1, None)
    assert p.h.land(*b, "work-B").status == "landed"        # same lease, same commit, no new model run


def test_retry_after_the_lease_ended_reopens_the_task(make):
    p = make(ids="AB", max_tries=1)
    a, b = p.h.claim("wa"), p.h.claim("wb")
    p.h.prepare(*a, p.good("A")), p.h.prepare(*b, p.good("B"))
    p.h.publish("tA")
    p.clock.now = p.row("tB")["expires"]        # the exact moment the lease ends
    assert p.h.claim("x") is None               # an authorized landing is not up for grabs
    assert p.h.publish("tB").status == "retry" and p.row("tB")["state"] == "open"
    assert p.h.claim("x").task == "tB" and p.row("tB")["tries"] == 0


def test_text_conflict_is_not_a_failed_try(make):
    p = make(ids="AB", max_tries=1, tasks=[dict(id="tA", owns=["A.txt", "db:shared"], assertions=["A"]),
                                           dict(id="tB", owns=["B.txt", "shared file é.txt"], assertions=["B"])])
    b = p.h.claim("wb", task="tB")
    p.branch("w", {"B.txt": "ok\n", "shared file é.txt": "mine\n"})
    p.move_main({"shared file é.txt": "theirs\n"})
    out = p.h.land(*b, "w")
    assert out.status == "conflict" and "merge conflict in ['shared file é.txt']" in out.detail
    assert (p.row("tB")["tries"], p.row("tB")["rebase_retries"], p.row("tB")["state"]) == (0, 1, "leased")
    fixed = p.branch("w2", {"B.txt": "ok\n", "shared file é.txt": "both\n"})
    assert p.h.land(*b, fixed).status == "landed"


def test_resubmitting_the_same_conflict_does_count(make):
    p = make(ids="B", max_tries=2, tasks=[dict(id="tB", owns=["."], assertions=["B"])])
    c = p.h.claim("w")
    p.branch("w", {"B.txt": "ok\n", "s": "mine\n"})
    p.move_main({"s": "theirs\n"})
    assert [p.h.land(*c, "w").status for _ in range(3)] == ["conflict", "rejected", "poisoned"]


def test_two_green_changes_that_break_together(make):
    """Each passes alone. The pair violates an invariant. Nobody is blamed for the pair."""
    ids = [dict(id=a, behavior="x") for a in "ABI"]
    p = make(assertions=ids, invariants=["I"], max_tries=1)
    a, b = p.h.claim("wa", task="tA"), p.h.claim("wb", task="tB")
    p.branch("fa", {"A.txt": "ok\n", "flags/A": "1"})
    p.branch("fb", {"B.txt": "ok\n", "flags/B": "1"})
    assert p.h.land(*a, "fa").status == "landed"
    before = p.main()
    out = p.h.land(*b, "fb")
    assert out.status == "conflict" and "green alone" in out.detail and p.main() == before
    assert p.row("tB")["tries"] == 0
    fixed = p.branch("fb2", {"B.txt": "ok\n"})
    assert p.h.land(*b, fixed).status == "landed"


def test_bad_work_is_charged_even_when_a_sibling_landed_first(make):
    """Fairness has a limit: the change fails alone too, so main moving is no excuse."""
    p = make(ids="AB")
    b = p.h.claim("wb", task="tB")
    p.branch("bad", {"B.txt": "no\n"})
    p.h.land(*p.h.claim("wa", task="tA"), p.good("A"))
    assert p.h.land(*b, "bad").status == "rejected" and p.row("tB")["tries"] == 1 and p.row("tB")["rebase_retries"] == 0


def test_breaking_a_sibling_after_rebasing_is_your_failure(make):
    p = make(ids="AB", tasks=[dict(id="tA", owns=["A.txt"], assertions=["A"]), dict(id="tB", owns=["."], assertions=["B"])])
    p.h.land(*p.h.claim("w", task="tA"), p.good("A"))
    b = p.h.claim("w", task="tB")
    p.branch("w", {"B.txt": "ok\n", "A.txt": "broken\n"})   # starts from the new main
    out = p.h.land(*b, "w")
    assert out.status == "rejected" and "['A']" in out.detail       # landed work is always re-checked


def test_six_writers_on_one_base_with_one_try_each(make):
    p = make(ids="ABCDEF", max_tries=1)
    claims = {a: p.h.claim(f"w{a}", task=f"t{a}") for a in "ABCDEF"}
    tips = {a: p.good(a) for a in "ABCDEF"}
    lands, waiting = 0, dict(claims)
    while waiting:                              # everybody prepares on the same head, then races
        for a, c in waiting.items():
            assert p.h.prepare(*c, tips[a]).status == "prepared"
        out = {a: p.h.publish(c.task).status for a, c in waiting.items()}
        lands += list(out.values()).count("landed")
        assert set(out.values()) <= {"landed", "retry"} and "landed" in out.values()
        waiting = {a: c for a, c in waiting.items() if out[a] == "retry"}
    rows = p.h.tasks.rows()
    assert lands == 6 and {r["state"] for r in rows} == {"landed"} and {r["tries"] for r in rows} == {0}
    assert max(r["rebase_retries"] for r in rows) == 5 and {r["token"] for r in rows} == {1}
    assert p.h.audit().status == "done"


# ---------------------------------------------------------------- leases during landing

def test_stale_workers_cannot_land(make):
    p = make(ids="A")
    old, tip, before = p.h.claim("w", ttl=10), p.good("A"), p.main()
    p.clock.now += 10
    assert p.h.land(*old, tip).status == "stale"
    new = p.h.claim("w2")
    assert p.h.land(*old, tip).status == "stale" and p.main() == before
    assert p.h.land(*new, tip).status == "landed"


def test_a_long_dry_run_keeps_the_lease(make):
    p = make(ids="A")
    c, seen = p.h.claim("w"), []

    def slow(ctx):
        p.clock.now += 1800                     # longer than a lease, within what a gate may take
        seen.append(p.row("tA")["expires"])
        return file_gate(ctx)
    assert p.h.verify(*c, p.good("A"), slow).status == "green"
    assert seen[0] > p.clock.now and p.row("tA")["expires"] == p.clock.now + Tasks.LEASE


def test_a_gate_that_outlasts_the_lease_does_not_land(make):
    p = make(ids="A")

    def slow(ctx):
        p.clock.now += 10_000_000
        return file_gate(ctx)
    before = p.main()
    assert p.h.land(*p.h.claim("w"), p.good("A"), slow).status == "stale" and p.main() == before


def test_waiting_for_the_lander_reports_busy(make):
    p = make(ids="A")
    c = p.h.claim("w")
    other = p.open()
    with other.lander():
        assert p.h.land(*c, p.good("A"), lock_timeout=0.05).status == "busy"
    assert p.row("tA")["tries"] == 0 and p.h.land(*c, "work-A").status == "landed"


def test_evidence_changed_before_publishing_goes_to_a_person(make):
    for damage in (lambda f: f.write_text("forged"), lambda f: f.unlink()):
        p = make(ids="A")
        c, before = p.h.claim("w"), p.main()
        p.h.prepare(*c, p.good("A"))
        damage(Path(list(p.row("tA")["proof"].values())[0]))
        assert p.h.publish("tA").status == "escalated" and p.main() == before
        assert p.row("tA")["state"] == "escalated"
        p.h.resume("tA", "owner")
        assert p.h.land(*p.h.claim("w"), "work-A").status == "landed"


def test_publish_needs_an_authorized_landing(make):
    p = make(ids="A")
    p.h.claim("w")
    with pytest.raises(HarnessError, match="no authorized landing"):
        p.h.publish("tA")


def test_main_moving_during_the_gate_is_a_retry(make):
    p = make(ids="A", max_tries=1)
    c, tip, fired = p.h.claim("w"), p.good("A"), []

    def racing(ctx):
        if not fired:
            fired.append(1)
            p.move_main({"other": "x"})
        return file_gate(ctx)
    assert p.h.land(*c, tip, racing).status == "retry"
    assert p.h.land(*c, tip, racing).status == "landed" and p.row("tA")["tries"] == 0
    assert "other" in git(p.repo, "ls-tree", "--name-only", "main").stdout


def test_a_locked_ref_is_a_retry_too(make):
    p = make(ids="A")
    c, tip = p.h.claim("w"), p.good("A")
    lock = p.repo / ".git/refs/heads/main.lock"
    lock.write_text("")
    assert p.h.land(*c, tip).status == "retry" and p.row("tA")["state"] == "leased"
    lock.unlink()
    assert p.h.land(*c, tip).status == "landed"


def test_git_timeouts_are_ordinary_refusals(tmp_path):
    with pytest.raises(HarnessError, match="timed out"):
        git(tmp_path, "-c", "alias.nap=!sleep 5", "nap", timeout=0.2)
    with pytest.raises(HarnessError, match="failed"):
        git(tmp_path, "rev-parse", "HEAD")


# ================================================================ worker loop

def test_step_enforces_the_breaker(make):
    p = make(ids="A")
    c = p.h.claim("w")
    acts = [p.h.step(*c, "pytest", f"FAILED in 0.{i:02}s", True) for i in range(12)]
    assert [a for a in acts if a is not Act.CONTINUE] == [Act.NUDGE, Act.RESET, Act.ROLLBACK, Act.ESCALATE]
    assert p.row("tA")["state"] == "escalated"
    with pytest.raises(StaleLease):
        p.h.step(*c, "x", "y")
    assert p.h.claim("w2") is None
    with pytest.raises(HarnessError, match="approver"):
        p.h.resume("tA", "")
    p.h.resume("tA", "owner", "try the other API")
    assert p.h.claim("w2").token == 2 and p.h.breaker("tA").steps == 12


def test_steps_are_traced_raw_and_long_output_is_kept_out_of_line(make):
    p = make(ids="A")
    c = p.h.claim("w")
    p.h.step(*c, {"cmd": "cat"}, "x" * 9_000 + " sk-abcdefghijklmnop1234")
    e = [x for x in p.h.events.read() if x["kind"] == "step"][0]
    assert len(e["observation"]) < 4_100 and len(Path(e["blob"]).read_text()) > 9_000
    assert "sk-abc" not in Path(e["blob"]).read_text() and e["action"] == {"cmd": "cat"}
    p.h.step(*c, "a", "y" * 4_000), p.h.step(*c, "b", "y" * 4_001)
    assert ["blob" in x for x in p.h.events.read() if x["kind"] == "step"] == [True, False, True]


def test_overspend_settles_escalates_and_can_be_resumed(make):
    """Set 1 could never settle a call above its ceiling, so the unit was lost."""
    p = make(ids="A")
    c = p.h.claim("w")
    assert p.h.reserve(*c, "k", {"m": 1}, cost=5, tokens=100).status == "new"
    assert p.h.settle("k", {"m": 1}, 6.5, 90, "r1") is Act.ESCALATE
    assert p.h.spend.totals()["cost"] == 6.5 and p.h.spend.totals()["open"] == 0
    assert p.h.breaker("tA").cost == 6.5 and p.row("tA")["state"] == "escalated"
    assert p.h.settle("k", {"m": 1}, 6.5, 90, "r1") is Act.CONTINUE and p.h.breaker("tA").cost == 6.5
    p.h.resume("tA", "owner")
    assert p.h.land(*p.h.claim("w"), p.good("A")).status == "landed"


def test_project_budget_denies_and_only_a_person_raises_it(make):
    p = make(ids="A", budget=dict(max_cost=10, max_tokens=1000))
    c = p.h.claim("w")
    assert p.h.reserve(*c, "a", 0, cost=11).status == "denied"
    p.h.escalate(*c, "need more budget")
    p.h.resume("tA", "owner", cost=5)
    assert p.h.reserve(*p.h.claim("w"), "a", 0, cost=11).status == "new"
    assert p.h.breaker("tA").lim.max_cost == 205


def test_step_cost_reaches_the_task_budget(make):
    p = make(ids="A", limits=dict(max_tokens=100))
    c = p.h.claim("w")
    assert p.h.reserve(*c, "k", 0, tokens=100).status == "new"
    assert p.h.settle("k", 0, 0, 100, "r") is Act.ESCALATE   # within the ceiling, but the task is spent
    assert "tokens budget" in p.row("tA")["reason"]


def test_clock_stops_while_waiting_for_a_person(make):
    p = make(ids="A")
    c = p.h.claim("w")
    p.clock.now += 60
    p.h.heartbeat(*c)
    p.clock.now += 60
    p.h.escalate(*c, "which one?")
    p.clock.now += 500_000
    p.h.resume("tA", "owner")
    p.clock.now += 5_000
    c = p.h.claim("w")
    p.clock.now += 30
    p.h.step(*c, "a", "b")
    assert p.h.breaker("tA").active_seconds == 150


def test_expired_worker_stops_the_clock_and_frees_its_calls(make):
    p = make(ids="A")
    c = p.h.claim("w", ttl=100)
    p.h.reserve(*c, "call", 0, cost=3)
    p.h.reserve(*c, "mail", 0, kind="effect")
    p.clock.now += 50_000
    s = p.h.status()
    assert s["tasks"][0]["tries"] == 1 and s["spend"]["cost"] == 3 and "lease_expired" in p.kinds()
    assert p.h.breaker("tA").active_seconds == 100 and [e["key"] for e in s["unknown_effects"]] == ["mail"]
    assert not p.h.heartbeat(*c)


def test_provider_swap_repeats_no_side_effect(make):
    """429 in the middle of a task: the next CLI sees the open effect and must not send it again."""
    p = make(ids="A")
    c = p.h.claim("claude")
    key = idempotency_key("demo", "tA", "notify", {"to": "ops"})
    sent = []
    for worker in ("claude", "codex", "grok"):
        r = p.h.reserve(*c, key, {"to": "ops"}, kind="effect")
        if r.status == "new":
            sent.append(worker)                 # sent, then the provider died before settle()
        assert r.status == ("new" if worker == "claude" else "unknown")
        p.h.step(*c, "edit", worker, cost=1)
        old, c = c, p.h.handover(*c, worker="next", reason="429")
        with pytest.raises(StaleLease):
            p.h.step(*old, "late", "write")
    assert sent == ["claude"] and p.h.packet("tA")["unknown_effects"][0]["key"] == key
    assert p.h.packet("tA")["unknown_effects"][0]["what"] == '{"to":"ops"}'     # the next worker can tell what it was
    assert p.h.packet("tA")["recent"][-1] == dict(seq=p.h.packet("tA")["recent"][-1]["seq"], kind="handover", worker="next", reason="429")
    assert p.h.breaker("tA").cost == 3 and p.row("tA")["tries"] == 0
    assert [e["kind"] for e in p.h.events.read()].count("intent") == 1      # asking again is not a new intent
    p.h.settle(key, {"to": "ops"}, 0, 0, "msg-1")
    assert p.h.reserve(*c, key, {"to": "ops"}, kind="effect") == ("settled", "msg-1")
    assert p.h.events.unresolved() == {}


def test_handovers_are_bounded(make):
    p = make(ids="A")
    c = p.h.claim("w")
    for _ in range(Harness.MAX_HANDOFFS):
        c = p.h.handover(*c, worker="x", reason="429")
    with pytest.raises(HarnessError, match="too often"):
        p.h.handover(*c, worker="x", reason="429")
    assert p.row("tA")["state"] == "escalated"


def test_an_attempt_that_made_nothing_costs_one_try(make):
    p = make(ids="A", max_tries=2)
    c = p.h.claim("w")
    p.h.reserve(*c, "call", 0, cost=3)
    p.clock.now += 20
    with pytest.raises(HarnessError):
        p.h.fail(*c, "")
    assert p.h.fail(*c, "no commit") == "open" and p.h.packet("tA")["failed_approaches"] == ["no commit"]
    with pytest.raises(StaleLease):
        p.h.fail(*c, "again")
    p.clock.now += 700
    assert p.h.fail(*p.h.claim("w"), "no commit") == "poisoned"
    assert p.h.breaker("tA").active_seconds == 20 and p.h.spend.totals()["open"] == 0


def test_release_and_void(make):
    p = make(ids="A")
    c = p.h.claim("w")
    p.h.reserve(*c, "mail", 0, kind="effect")
    with pytest.raises(HarnessError):
        p.h.void("mail", "")
    p.h.void("mail", "provider shows no such request")
    p.clock.now += 10
    p.h.release(*c, "quota")
    assert p.row("tA")["state"] == "open" and p.row("tA")["tries"] == 0
    p.clock.now += 800
    p.h.claim("w")
    assert p.h.breaker("tA").active_seconds == 10 and p.h.events.unresolved() == {}


def test_submit_then_land_and_what_travels(make):
    p = make(ids="AB", tasks=[dict(id="tA", owns=["A.txt", "src"], assertions=["A"]),
                              dict(id="tB", owns=["B.txt", "src/b"], assertions=["B"], depends_on=["tA"])])
    a = p.h.claim("w")
    for bad in (dict(transcript="user: hi"), dict(next="x" * 20_000), dict(discoveries=[dict(text="no evidence", scope=["src"])]),
                dict(discoveries=["x"]), dict(discoveries=[dict(text="t", scope=["/etc"], evidence="e")]),
                dict(discoveries=[dict(text=" ", scope=["src"], evidence="e")]), dict(discoveries=[dict(text="t", scope=[], evidence="e")])):
        with pytest.raises(HarnessError):
            p.h.submit(*a, p.good("A"), bad)
    found = [dict(text="src uses tabs", scope=["src"], evidence="src/x"), dict(text="docs moved", scope=["docs"], evidence="d")]
    size = len(canonical({"next": ""}))
    p.h.submit(*a, "work-A", {"next": "x" * (16_384 - size)})
    with pytest.raises(HarnessError, match="too long"):
        p.h.submit(*a, "work-A", {"next": "x" * (16_385 - size)})
    p.h.submit(*a, "work-A", dict(failed_approaches=["regex parser"], discoveries=found, next="run B", open_risks=[]))
    p.h.step(*a, "ls", "PRIVATE OUTPUT")
    pa, pb = p.h.packet("tA"), p.h.packet("tB")
    assert pa["failed_approaches"] == ["regex parser"] and pa["notes"] == {"next": "run B", "open_risks": []}
    assert "PRIVATE OUTPUT" not in canonical(pa) and pb["discoveries"] == []        # not landed, not shared
    assert p.h.land(*a).status == "landed"
    assert [d["text"] for d in p.h.packet("tB")["discoveries"]] == ["src uses tabs"]
    assert p.h.packet("tA")["discoveries"] == []


def test_repair_tasks_can_only_prove_approved_assertions(make):
    p = make(ids="A")
    p.h.land(*p.h.claim("w"), p.good("A"))
    p.move_main({"A.txt": "broken\n"})
    assert p.h.audit().status == "failed"
    for bad in (dict(id="fix", owns=["A.txt"], assertions=["Z"]), dict(id="tA", owns=["A.txt"], assertions=["A"]),
                dict(id="fix", owns=[], assertions=["A"]), dict(id="fix", owns=["a"], assertions=["A"], depends_on=["zz"])):
        with pytest.raises(HarnessError):
            p.h.add_task(bad, "planner")
    p.h.add_task(dict(id="fix", owns=["A.txt"], assertions=["A"], depends_on=["tA"]), "planner")
    assert not p.h.complete()
    assert p.h.land(*p.h.claim("w"), p.good("A")).status == "landed" and p.h.audit().status == "done"


def test_status_shows_what_is_blocked(make):
    p = make(ids="AB", max_tries=1, tasks=[dict(id="tA", owns=["A.txt"], assertions=["A"]),
                                           dict(id="tB", owns=["B.txt"], assertions=["B"], depends_on=["tA"])])
    p.branch("bad", {"A.txt": "no\n"})
    p.h.land(*p.h.claim("w"), "bad")
    s = p.h.status()
    assert s["counts"] == {"poisoned": 1, "open": 1} and s["blocked"] == ["tB"] and not s["complete"]


def test_escalation_needs_a_reason(make):
    p = make(ids="A")
    c = p.h.claim("w")
    with pytest.raises(HarnessError):
        p.h.escalate(*c, " ")
    assert p.h.escalate(*c, "why")["id"] == "E1"


# ================================================================ crashes

CHILD = """
import json, os, sys
sys.path.insert(0, {here!r})
import harness_core as hc
from test_harness_core import file_gate, Clock
h = hc.Harness({state!r}, {repo!r}, file_gate, Clock({now!r}))
{sabotage}
print(h.land({task!r}, {token}, {tip!r}))
"""
DIE_BEFORE_REF = "h.events.intent = lambda *a, **k: os._exit(71)"
DIE_AFTER_REF = "h._ancestor = lambda *a, **k: os._exit(71)"
DIE_IN_GATE = "h.gate = lambda ctx: os._exit(71)"


def crash(p, c, tip, sabotage):
    code = CHILD.format(here=str(Path(__file__).parent), state=str(p.state), repo=str(p.repo), now=p.clock.now,
                        sabotage=sabotage, task=c.task, token=c.token, tip=tip)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 71, r.stderr


@pytest.mark.parametrize("sabotage,moved", [(DIE_BEFORE_REF, False), (DIE_AFTER_REF, True)])
def test_crash_around_the_ref_update(make, sabotage, moved):
    p = make(ids="A")
    c, before = p.h.claim("w"), p.main()
    crash(p, c, p.good("A"), sabotage)
    assert (p.main() != before) is moved and p.row("tA")["state"] == "publishing"
    p.clock.now += 100_000                      # the lease is long gone; the authorization is not
    assert p.h.recover()["landings"] == {"tA": "landed"}
    count = git(p.repo, "rev-list", "--count", f"{before}..main").stdout.strip()
    assert count == "2" and p.h.audit().status == "done"    # one commit, one merge, once


def test_crash_after_landing_with_newer_work_on_top(make):
    p = make(ids="A")
    c = p.h.claim("w")
    crash(p, c, p.good("A"), DIE_AFTER_REF)
    p.move_main({"later": "x"})
    assert p.h.recover()["landings"] == {"tA": "landed"}


def test_crash_then_main_moved_elsewhere_reopens(make):
    p = make(ids="A")
    c = p.h.claim("w")
    crash(p, c, p.good("A"), DIE_BEFORE_REF)
    p.move_main({"later": "x"})
    assert p.h.recover()["landings"] == {"tA": "retry"} and p.h.land(*c, "work-A").status == "landed"


def test_calling_land_again_finishes_an_interrupted_landing(make):
    p = make(ids="A")
    c = p.h.claim("w")
    crash(p, c, p.good("A"), DIE_AFTER_REF)
    assert p.h.land(*c, "work-A").status == "landed"


def test_crash_in_the_gate_leaves_nothing_behind(make, monkeypatch, tmp_path):
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.setattr(hc.tempfile, "tempdir", None)
    (tmp_path / "tmp").mkdir()
    p = make(ids="A")
    c, before = p.h.claim("w"), p.main()
    crash(p, c, p.good("A"), DIE_IN_GATE)
    mine = tmp_path / "tmp" / f"hv2-{os.getpid()}-live"
    mine.mkdir()
    assert len(list((tmp_path / "tmp").glob("hv2-*"))) == 2 and p.main() == before
    p.h.recover()
    assert list((tmp_path / "tmp").glob("hv2-*")) == [mine]     # running gates are left alone
    monkeypatch.setattr(hc.tempfile, "tempdir", None)


def test_reboot_keeps_every_counter(make):
    p = make(ids="AB")
    a = p.h.claim("w", task="tA")
    p.h.land(*p.h.claim("w", task="tB"), p.good("B"))
    for i in range(7):
        p.clock.now += 10
        p.h.step(*a, f"s{i}", i, cost=0.5, tokens=100)
    p.h.reserve(*a, "k", 0, cost=2, tokens=10)
    p.h.settle("k", 0, 1.25, 10, "r")
    p.h.close()
    p.clock.now += 86_400                       # power cut, back the next day
    p.h = p.open()
    b = p.h.breaker("tA")
    assert (b.steps, b.cost, b.tokens, b.active_seconds) == (7, 4.75, 710, 70)
    assert p.h.spend.totals()["cost"] == 1.25 and p.h.ledger().unit_landed("tB")
    assert p.h.recover()["landings"] == {} and p.row("tA")["tries"] == 1
    assert p.h.events.append("x") == len(p.h.events.read())


# ================================================================ real processes

def _claimer(args):
    path, n = args
    t = Tasks(path)                             # everyone races to create the schema and switch to WAL
    got = []
    while c := t.claim(f"p{n}"):
        for _ in range(5):
            assert t.heartbeat(*c)
        assert t.finish(*c, ok=True)
        got.append(c.task)
    return got


def _spender(args):
    path, c, n = args
    t = Tasks(path)
    s = Spend(t, 50, 10**9)
    return sum(s.reserve(*c, f"{n}-{i}", 0, cost=1).status == "new" for i in range(20))


def _logger(args):
    path, n = args
    log = EventLog(path)
    return [log.append("e", n=n, i=i, pad="x" * (i * 97 % 5000)) for i in range(15)]


def test_twelve_processes_claim_without_lock_errors(tmp_path):
    path = str(tmp_path / "t.db")
    with SPAWN.Pool(12) as pool:                # no tasks yet: the file does not even exist
        assert pool.map(_claimer, [(path, n) for n in range(12)], chunksize=1) == [[]] * 12
        Tasks(path).add(*[f"t{i:02}" for i in range(60)])
        got = pool.map(_claimer, [(path, n) for n in range(12)], chunksize=1)
    assert sorted(sum(got, [])) == [f"t{i:02}" for i in range(60)]


def test_twelve_processes_cannot_overspend(tmp_path):
    path = str(tmp_path / "t.db")
    t = Tasks(path)
    t.add("a")
    c = t.claim("w")
    with SPAWN.Pool(12) as pool:
        assert sum(pool.map(_spender, [(path, c, n) for n in range(12)], chunksize=1)) == 50
    assert Spend(t, 50, 10**9).totals()["cost"] == 50


def test_twelve_processes_share_one_event_log(tmp_path):
    path = str(tmp_path / "e.jsonl")
    with SPAWN.Pool(12) as pool:
        got = pool.map(_logger, [(path, n) for n in range(12)], chunksize=1)
    assert sorted(sum(got, [])) == list(range(1, 181)) and len(EventLog(path).read()) == 180


def _writer(args):
    state, repo, letter, tip, gate_open = args
    h = Harness(state, repo, file_gate)
    c = h.claim(f"w{letter}", task=f"t{letter}")
    while not os.path.exists(gate_open):
        time.sleep(0.005)
    out = h.land(*c, tip)
    while out.status == "retry":
        out = h.land(*c, tip)
    h.close()
    return out.status


def test_six_writer_storm_in_real_processes(seed, tmp_path):
    p = Project(seed, tmp_path / "p", ids="ABCDEF", max_tries=1)
    tips = {a: p.good(a) for a in "ABCDEF"}
    start = tmp_path / "go"
    with SPAWN.Pool(6) as pool:
        job = pool.map_async(_writer, [(str(p.state), str(p.repo), a, tips[a], str(start)) for a in "ABCDEF"], chunksize=1)
        time.sleep(0.5)
        start.write_text("")
        assert job.get(120) == ["landed"] * 6
    p.clock.now = time.time()
    rows = p.h.tasks.rows()
    assert {r["state"] for r in rows} == {"landed"} and {r["tries"] for r in rows} == {0}
    assert p.h.audit().status == "done" and p.h.complete()
    p.h.close()


def _holder(args):
    path, ready = args
    with file_lock(path, 5):
        Path(ready).write_text("")
        time.sleep(60)


def test_a_killed_lander_releases_the_lock(tmp_path):
    path, ready = str(tmp_path / "l"), tmp_path / "ready"
    child = SPAWN.Process(target=_holder, args=((path, str(ready)),))
    child.start()
    while not ready.exists():
        time.sleep(0.01)
    with pytest.raises(LanderBusy):
        with file_lock(path, 0.05):
            pass
    child.kill()
    child.join()
    with file_lock(path, 2):
        pass


# ================================================================ several runs in one repository, guidance, baseline

def test_two_runs_in_one_repository_keep_separate_refs(make, tmp_path):
    p = make(ids="A")
    git(p.repo, "branch", "second", "main")
    other = Harness.init(tmp_path / "second", p.repo, contract("A", main="second"), "owner", file_gate, p.clock)
    c = other.claim("w")
    assert other.prepare(*c, p.good("A")).status == "prepared"
    waiting = git(p.repo, "for-each-ref", "--format=%(objectname)", "refs/harness/candidates").stdout.split()
    assert p.h.land(*p.h.claim("w"), p.good("A")).status == "landed"        # same task id, same repository
    assert git(p.repo, "for-each-ref", "--format=%(objectname)", "refs/harness/candidates").stdout.split() == waiting
    assert other.publish("tA").status == "landed" and git(p.repo, "for-each-ref", "refs/harness").stdout == ""
    other.close()


def test_a_persons_guidance_reaches_the_next_worker(make):
    h = make(ids="AB").h
    assert h.packet("tA")["guidance"] == []
    for text in ("", "one", "two", "three", "use the v2 endpoint " + "x" * 3000):
        h.escalate(*h.claim("w", task="tA"), "which endpoint?")
        h.resume("tA", "owner", text)
    got = h.packet("tA")["guidance"]
    assert [g[:19] for g in got] == ["two", "three", "use the v2 endpoint"] and len(got[-1]) == 2000
    assert h.packet("tB")["guidance"] == []                                 # one task's answer is not another's


def test_baseline_shows_which_checks_already_hold(make):
    p = make(ids="AB")
    p.move_main({"A.txt": "ok\n"})
    before = p.main()
    b = p.h.baseline()
    assert (b["head"], b["holds"], b["fails"], b["problem"]) == (before, ["A"], ["B"], "")
    assert p.main() == before and not p.h.complete() and p.h.tasks.get("ledger") == p.h.ledger().to_dict()
    assert [r["state"] for r in p.h.tasks.rows()] == ["open", "open"] and p.h.events.read()[-1]["kind"] == "baseline"

    def broken(ctx):
        raise OSError("no such tool")
    b = p.h.baseline(broken)
    assert b["holds"] == b["fails"] == [] and "no such tool" in b["problem"]


# ================================================================ what a worker is told, and what a contract may say

def test_a_worker_gets_the_approved_spec_and_its_own_brief(make):
    tasks = [dict(id="tA", owns=["A.txt"], assertions=["A"], brief="Write A with the v2 encoder"), dict(id="tB", owns=["B.txt"], assertions=["B"])]
    h = make(ids="AB", spec="# Design\nUse one encoder.", tasks=tasks).h
    assert (h.packet("tA")["spec"], h.packet("tA")["brief"]) == ("# Design\nUse one encoder.", "Write A with the v2 encoder")
    assert h.packet("tB")["brief"] == ""
    h.add_task(dict(id="fix-1", owns=["A.txt"], assertions=["A"], brief="Reviewer: A.txt:3 ignores errors"), "reviewer")
    assert h.packet("fix-1")["brief"] == "Reviewer: A.txt:3 ignores errors"


def test_a_contract_without_a_spec_still_works(make):
    assert make().h.packet("tA")["spec"] == ""


@pytest.mark.parametrize("change, word", [
    (lambda c: c.update(protcted=["tests"]), "protcted"),               # a typo must not unprotect anything
    (lambda c: c["tasks"][0].update(title="x"), "title"),
    (lambda c: c["assertions"][0].update(timeout_sec=3), "timeout_sec"),
    (lambda c: c.update(gate=dict(timout=3)), "timout"),
    (lambda c: c.update(budget=dict(max_cost=5, max_tokens=5, max_usd=1)), "max_usd"),
    (lambda c: c.update(spec=["x"]), "spec"),
    (lambda c: c.update(spec="x" * 60_001), "spec"),
    (lambda c: c["tasks"][0].update(brief=3), "brief"),
    (lambda c: c["tasks"][0].update(brief="x" * 8_001), "brief"),
])
def test_a_contract_says_nothing_the_harness_would_ignore(change, word):
    c = contract("AB")
    change(c)
    with pytest.raises(HarnessError, match=word):
        validate_contract(c)


def test_the_longest_texts_are_accepted():
    c = contract("A", spec="x" * 60_000)
    c["tasks"][0]["brief"] = "x" * 8_000
    assert validate_contract(c)["spec"] == c["spec"]


def test_a_repair_task_is_checked_like_the_others(make):
    h = make(ids="A").h
    with pytest.raises(HarnessError, match="title"):
        h.add_task(dict(id="fix-1", owns=["A.txt"], assertions=["A"], title="x"), "reviewer")
