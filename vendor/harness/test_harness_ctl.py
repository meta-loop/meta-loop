"""Tests for harness_ctl: governor, provider fallback, approvals, CLI and MCP.

The worker CLIs are small local scripts that really exit, really print 429s and
really commit. No vendor CLI, account or network is used."""
import base64
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

import harness_ctl as ctl
from harness_core import HarnessError, SCHEMA, git
from harness_ctl import (Governor, SWARM, admit_writer, answer, check_code, classify_failure, dump_yaml, inbox, land, load_yaml, mcp_reply, next_provider, snapshot, swarm_metrics,
                         swarm_size, totp, usage, validate_governor, validate_ladder, work, write_packet)
from test_harness_core import SPAWN, Clock, Project, contract, file_gate, make, seed  # noqa: F401  (fixtures)

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "config"


def gov_config(**machine):
    return dict(schema=SCHEMA, machine=dict(dict(ram_gb=32, keep_free_gb=8, max_workers=4, grant_seconds=900), **machine),
                classes=dict(writer=dict(ram_gb=2, workers=1, max=6), build=dict(ram_gb=6, workers=0, max=1, excludes=["mlx"]),
                             mlx=dict(ram_gb=14, workers=0, max=1)),
                projects=dict(demo=dict(priority=3, min_workers=2, max_workers=4), low=dict(priority=1, min_workers=1, max_workers=4),
                              mid=dict(priority=2, min_workers=1, max_workers=2)),
                providers={p: dict(max_concurrent=3, window_minutes=60, max_requests=100, max_tokens=1000, reserve_share=0.2)
                           for p in ("claude", "codex", "grok")})


def governor(clock=None, pressure=lambda: 1, path=":memory:", **machine):
    return Governor(path, gov_config(**machine), clock or Clock(), pressure)


# ================================================================ YAML

DOC = """
---
# comment
schema: 2
name: "quoted: # not a comment"   # comment
single: 'it''s'
empty:
nothing: ~
flags: [true, false, null, -3, 2.5, 1.2.3, "a, b"]
nested:
  deep: {a: 1, b: [x, y], c: "z}"}
  list:
  - one
  - k: v
    more: 2
  -
    - inner
    - 2
  text: C:/x:y http://a/b#c
  odd: x]
  brace: x}
  tail:
  - k:
  - two
  -
  - three
"key with: colon": yes
last: 007
"""


def test_yaml_subset_agrees_with_pyyaml():
    yaml = pytest.importorskip("yaml")
    mine, theirs = load_yaml(DOC), yaml.safe_load(DOC)
    theirs["key with: colon"] = "yes"           # YAML 1.1 reads yes as true; this loader does not
    assert mine == theirs
    for f in CONFIG.glob("*.yaml"):
        assert load_yaml(f.read_text()) == yaml.safe_load(f.read_text()), f.name


def test_yaml_edges():
    assert load_yaml("") == {} and load_yaml("a:") == {"a": None} and load_yaml("a:\n  -") == {"a": [None]}
    assert dump_yaml({}) == "{}\n" and dump_yaml([]) == "[]\n" and dump_yaml("s") == '"s"\n'


def test_yaml_values_without_pyyaml():
    d = load_yaml(DOC)
    assert d["name"] == "quoted: # not a comment" and d["single"] == "it's" and d["empty"] is None
    assert d["nested"]["list"] == ["one", {"k": "v", "more": 2}, ["inner", 2]] and d["flags"][-1] == "a, b"


@pytest.mark.parametrize("bad", ["a: &x 1", "a: *x", "a: |\n  text", "\ta: 1", "a: 1\na: 2", "a: [1, 2", "just text",
                                 "a: 1\n   b: 2", "a: 'open", "a: '", "a: [1, {b: 2]", "a: [1, 'x]", "a: {b: 1", "a: [1, x}]",
                                 "a: [it's, b]", "a: !!python/object:x {}", "a: @x"])
def test_unsupported_yaml_is_refused(bad):
    with pytest.raises(ValueError):
        load_yaml(bad)


@pytest.mark.parametrize("value", [{"a": [1, {"b": None, "c d": [[], {}]}, "x: y"], "e": "", "f": "line\nbreak # é"}, [[1], [2]], [{"a": {"b": [1]}}]])
def test_yaml_round_trip(value):
    assert load_yaml(dump_yaml(value)) == value


# ================================================================ governor

def test_shipped_configs_are_valid():
    g = Governor(":memory:", load_yaml((CONFIG / "global_governor.yaml").read_text()), Clock(), lambda: 1)
    ladder = validate_ladder(load_yaml((CONFIG / "fallback_ladder.yaml").read_text()), g)
    assert ladder["order"][0] == "claude" and next_provider(ladder, "project-d", None, g) == "mlx"


@pytest.mark.parametrize("path,value", [
    (("schema",), 1), (("machine", "keep_free_gb"), 32), (("machine", "keep_free_gb"), -1),
    (("providers", "grok", "max_concurrent"), 0), (("providers", "grok", "window_minutes"), 0), (("providers", "grok", "max_requests"), 0), (("machine", "max_workers"), 3), (("classes", "mlx", "ram_gb"), 25),
    (("classes", "mlx", "max"), 0), (("classes", "build", "excludes"), ["ghost"]), (("projects", "low", "min_workers"), 0),
    (("projects", "demo", "max_workers"), 1), (("providers", "grok", "max_tokens"), 0), (("providers", "grok", "reserve_share"), 1)])
def test_impossible_configurations_are_refused(path, value):
    c = gov_config()
    validate_governor(c)
    at = c
    for k in path[:-1]:
        at = at[k]
    at[path[-1]] = value
    with pytest.raises(HarnessError):
        validate_governor(c)


def test_the_smallest_and_largest_legal_values():
    c = gov_config(keep_free_gb=0)
    c["classes"]["mlx"].update(ram_gb=32, excludes=["writer", "build", "mlx"])
    c["classes"]["writer"]["ram_gb"] = 0
    c["providers"]["grok"] = dict(max_concurrent=1, window_minutes=1, max_requests=1, max_tokens=1)
    validate_governor(c)


def test_memory_levels(monkeypatch):
    assert [ctl._level(x) for x in (0.049, 0.05, 0.119, 0.12, 0.9)] == [4, 2, 2, 1, 1]
    asked = []

    def sysctl(cmd, **kw):
        asked.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="2\n")
    monkeypatch.setattr(ctl.sys, "platform", "darwin")
    monkeypatch.setattr(ctl.subprocess, "run", sysctl)
    assert ctl.memory_pressure() == 2 and asked == [["sysctl", "-n", "kern.memorystatus_vm_pressure_level"]]
    monkeypatch.setattr(ctl.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, stdout=""))
    assert ctl._read_pressure() is None and ctl.memory_pressure() == 1


def test_guarantees_hold_and_spare_slots_are_shared():
    g = governor()
    g.admit("mid", "build"), g.admit("low", "writer")               # mid is active but holds no worker
    assert g.admit("demo", "writer")["admitted"] and g.admit("demo", "writer")["admitted"]
    r = g.admit("demo", "writer")
    assert not r["admitted"] and "guaranteed" in r["why"]           # the last slot belongs to mid
    assert g.admit("mid", "writer")["admitted"]
    assert "busy" in g.admit("low", "writer")["why"]


def test_idle_projects_do_not_hold_slots():
    c = Clock()
    g = governor(c)
    grants = [g.admit("low", "writer") for _ in range(4)]
    assert all(x["admitted"] for x in grants)                       # nobody else is around
    assert not g.admit("demo", "writer")["admitted"]
    g.release(grants[0]["grant"])
    assert "guaranteed" in g.admit("low", "writer")["why"]          # demo asked, so the free slot is demo's
    assert g.admit("demo", "writer")["admitted"]


def test_low_priority_yields_borrowed_slots():
    c = Clock()
    g = governor(c, max_workers=8)
    held = [g.admit("demo", "writer")["grant"] for _ in range(3)] + [g.admit("low", "writer")["grant"] for _ in range(3)]
    assert "slots are in use" in g.admit("demo", "writer")["why"]   # refused for lack of capacity
    g.release(held[3]), g.release(held[4])
    r = g.admit("low", "writer")
    assert not r["admitted"] and "yielding to demo" in r["why"]
    c.now += 120                                                    # demo stopped asking
    assert g.admit("low", "writer")["admitted"]


def test_equals_do_not_yield_and_guarantees_lapse():
    c, cfg = Clock(), gov_config(max_workers=5, grant_seconds=10**6)
    cfg["projects"]["low"]["priority"] = 2                          # same as mid
    g = Governor(":memory:", cfg, c, lambda: 1)
    held = [g.admit("low", "writer")["grant"] for _ in range(4)]
    g.admit("mid", "writer")
    assert "busy" in g.admit("mid", "writer")["why"]
    g.release(held[0])
    assert g.admit("low", "writer")["admitted"]                     # mid was refused, but ranks no higher
    g.release(held[1])
    g.admit("demo", "build")                                        # demo is around and is owed two
    assert "guaranteed" in g.admit("low", "writer")["why"]
    c.now += 30 * 60
    assert g.admit("low", "writer")["admitted"]                     # silent for 30 minutes: no longer owed


def test_project_cap():
    g = governor(max_workers=8)
    assert [g.admit("mid", "writer")["admitted"] for _ in range(3)] == [True, True, False]


def test_builds_and_local_models_never_overlap():
    g = governor()
    m = g.admit("demo", "mlx")
    assert "beside" in g.admit("low", "build")["why"]               # declared on build
    g.release(m["grant"])
    assert g.admit("low", "build")["admitted"]
    assert "beside" in g.admit("demo", "mlx")["why"]                # and honoured the other way round
    assert "in use" in g.admit("demo", "build")["why"]


def test_ram_is_counted():
    g = governor(keep_free_gb=16)                                   # 16 GB to hand out
    assert g.admit("demo", "mlx")["admitted"] and g.admit("demo", "writer")["admitted"]
    assert g.admit("demo", "writer")["why"] == "not enough RAM"


def test_memory_pressure_stops_new_work_but_not_all_work():
    level = [2]
    g = governor(pressure=lambda: level[0])
    assert g.admit("demo", "writer")["admitted"]                    # something must be able to run
    assert g.admit("demo", "writer")["why"] == "memory pressure"
    level[0] = 1
    assert g.admit("demo", "writer")["admitted"]
    assert ctl.memory_pressure() in (1, 2, 4)


def test_grants_end_with_their_holder():
    c = Clock()
    g = governor(c)
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    g.admit("demo", "build", pid=child.pid)
    assert g.report()["grants"] == {}                               # the holder is dead
    a = g.admit("demo", "build", pid=os.getpid())
    c.now += 100_000                                                # a gate may run for as long as it needs
    assert list(g.report()["grants"]) == [a["grant"]] and g.renew(a["grant"])
    b = g.admit("demo", "writer")
    c.now += 899
    assert g.renew(b["grant"])
    c.now += 900
    assert not g.renew(b["grant"]) and b["grant"] not in g.report()["grants"]


def test_provider_quota_window_and_reserve():
    c = Clock()
    g = governor(c, max_workers=8)
    a = g.admit("low", "writer", "claude", 700)
    assert a["admitted"]
    assert "quota" in g.admit("low", "writer", "claude", 200)["why"]        # 20% is kept for the top priority
    assert g.admit("demo", "writer", "claude", 200)["admitted"]
    g.release(a["grant"], tokens=100)                                       # the estimate was too high
    assert g.report()["providers"]["claude"] == dict(requests=2, tokens=300, blocked_until=0, auth=False, why="")
    assert g.admit("low", "writer", "claude", 501)["admitted"] is False and g.admit("low", "writer", "claude", 500)["admitted"]
    c.now += 3600
    assert g.report()["providers"]["claude"]["tokens"] == 0


def test_request_quota():
    cfg = gov_config(max_workers=8)
    cfg["providers"]["grok"].update(max_requests=2, reserve_share=0)
    g = Governor(":memory:", cfg, Clock(), lambda: 1)
    assert [g.admit("demo", "writer", "grok")["admitted"] for _ in range(3)] == [True, True, False]


def test_provider_concurrency():
    g = governor(max_workers=8)
    assert [g.admit("demo", "writer", "grok")["admitted"] for _ in range(4)] == [True, True, True, False]
    assert g.admit("demo", "writer", "codex")["admitted"]


def test_failed_providers_are_blocked_and_come_back():
    c = Clock()
    g = governor(c)
    assert g.provider_failed("claude", "rate_limit", 600) == 600 and not g.available("claude")
    r = g.admit("demo", "writer", "claude")
    assert r["retry_after"] == 600 and "rate_limit" in r["why"]
    c.now += 600
    g.release(g.admit("demo", "writer", "claude")["grant"])
    assert g.available("claude") and g.provider_failed("claude", "outage") == 120     # doubles from 60
    for _ in range(9):
        last = g.provider_failed("claude", "outage")
    assert last == 3600
    g.provider_failed("codex", "auth")
    c.now += 10 ** 6
    assert not g.available("codex") and "sign-in" in g.admit("demo", "writer", "codex")["why"]
    g.provider_ok("codex")
    assert g.available("codex")


def test_unknown_names_are_refused():
    g = governor()
    for bad in (("x", "writer"), ("demo", "x"), ("demo", "writer", "x")):
        with pytest.raises(HarnessError):
            g.admit(*bad)


def _admit(args):
    path, n = args
    g = Governor(path, gov_config(), time.time, lambda: 1)
    return sum(g.admit(("demo", "low", "mid")[n % 3], "writer")["admitted"] for _ in range(10))


def test_twelve_processes_share_one_governor(tmp_path):
    path = str(tmp_path / "g.db")
    with SPAWN.Pool(12) as pool:
        got = pool.map(_admit, [(path, n) for n in range(12)], chunksize=1)
    assert sum(got) == 4 == len(Governor(path, gov_config(), time.time, lambda: 1).report()["grants"])


# ================================================================ swarm size

def landings(h, n, status="landed", waited=0.0, seconds=10.0):
    for _ in range(n):
        h.events.append("landing", status=status, waited=waited, seconds=seconds)


def grow(p, n=3):
    for _ in range(n):
        landings(p.h, 10)
        size = swarm_size(p.h)["writers"]
    return size


def test_swarm_starts_with_one_writer_and_climbs_on_evidence(make):
    p = make(ids="ABCDEF")
    assert swarm_size(p.h)["writers"] == 1
    landings(p.h, 9)
    assert swarm_size(p.h)["writers"] == 1
    landings(p.h, 1)
    assert swarm_size(p.h)["writers"] == 2 and swarm_size(p.h)["writers"] == 2      # one step per batch of evidence
    assert grow(p, 9) == 6                                                          # and never past the cap


def test_swarm_cap_and_exact_thresholds(make):
    rules = {**SWARM, "max_writers": 2}
    p = make(ids="ABCDEF")
    for _ in range(4):
        landings(p.h, 10)
        assert swarm_size(p.h, rules)["writers"] == 2
    p = make(ids="ABCDEF")
    landings(p.h, 9), landings(p.h, 1, status="conflict")
    assert swarm_size(p.h)["writers"] == 2      # 10% is still clean, and ten landings are enough
    landings(p.h, 4)
    assert swarm_size(p.h)["writers"] == 2
    landings(p.h, 1)
    assert swarm_size(p.h)["writers"] == 3      # the fifth landing ends the cooldown
    landings(p.h, 15), landings(p.h, 5, status="conflict")
    assert swarm_size(p.h)["writers"] == 3      # 25% is neither clean enough to climb nor bad enough to fall
    landings(p.h, 11, waited=90.0, seconds=100.0), landings(p.h, 5, status="conflict")
    s = swarm_size(p.h)
    assert s["conflict"] == 0.45 and s["writers"] == 1
    p = make(ids="ABCDEF")
    grow(p, 2)
    landings(p.h, 15, waited=90.0, seconds=100.0), landings(p.h, 5, status="conflict", waited=90.0, seconds=100.0)
    assert swarm_size(p.h)["why"] == "too much wait"


def test_only_work_that_can_start_counts_as_independent(make):
    p = make(ids="ABC", tasks=[dict(id="tA", owns=["A.txt"], assertions=["A"]), dict(id="tB", owns=["B.txt"], assertions=["B"]),
                               dict(id="tC", owns=["C.txt"], assertions=["C"], depends_on=["tB"])])
    assert swarm_size(p.h)["independent_tasks"] == 2
    p.h.land(*p.h.claim("w"), p.good("A"))
    assert swarm_size(p.h)["independent_tasks"] == 1


def test_swarm_needs_independent_work(make):
    p = make(ids="AB", tasks=[dict(id="tA", owns=["src"], assertions=["A"]), dict(id="tB", owns=["src/b"], assertions=["B"])])
    landings(p.h, 20)
    s = swarm_size(p.h)
    assert s["writers"] == 1 and s["independent_tasks"] == 1


@pytest.mark.parametrize("bad,why", [(dict(status="conflict"), "conflict"), (dict(status="retry"), "conflict"),
                                     (dict(status="rejected"), "reject"), (dict(status="poisoned"), "reject"),
                                     (dict(waited=30.0, seconds=40.0), "wait")])
def test_swarm_halves_on_trouble(make, bad, why):
    p = make(ids="ABCDEF")
    assert grow(p) == 4
    landings(p.h, 4, **bad)
    assert swarm_size(p.h)["writers"] == 4      # cooling down
    landings(p.h, 7, **bad)
    s = swarm_size(p.h)
    assert s["writers"] == 2 and why in s["why"]


def test_an_escaped_defect_returns_to_one_writer(make):
    p = make(ids="ABCDEF")
    assert grow(p) == 4
    p.h.events.append("audit", status="failed")
    assert swarm_size(p.h)["writers"] == 1
    landings(p.h, 20)
    assert swarm_size(p.h)["writers"] == 1      # until an audit passes again
    p.h.events.append("audit", status="done")
    assert swarm_size(p.h)["writers"] == 2


def test_metrics_ignore_landings_that_never_ran():
    e = [dict(kind="landing", status=s, waited=0, seconds=1) for s in ("busy", "stale", "landed", "conflict")]
    assert swarm_metrics(e, 20)["landings"] == 2 and swarm_metrics(e, 20)["conflict"] == 0.5
    assert swarm_metrics([], 20)["landings"] == 0


# ================================================================ failures and fallback

RULES = load_yaml((CONFIG / "fallback_ladder.yaml").read_text())["failures"]


@pytest.mark.parametrize("code,err,result,kind", [
    (0, "HTTP 429", None, "ok"), (1, "HTTP 429 Too Many Requests", None, "rate_limit"), (1, "Error: rate_limit", None, "rate_limit"),
    (1, "authentication required", None, "auth"), (1, "401 Unauthorized", None, "auth"), (1, "503 overloaded", None, "outage"),
    (1, "prompt is too long", None, "context"), (1, "AssertionError", None, "task"), (None, "", None, "task"),
    (0, "", {"is_error": True, "result": "You've hit your session limit"}, "rate_limit"),
    (0, "", {"is_error": False, "result": "I fixed the HTTP 429 handler"}, "ok"),
    (1, "", {"is_error": False, "result": "the 401 page works"}, "task"),
    (0, "", {"status": "ERROR", "error": "authentication required"}, "auth"),
    (0, "", {"type": "turn.failed", "error": {"message": "stream error: 429"}}, "rate_limit"),
    (1, "\n".join(["429"] + ["line"] * 30), None, "task")])
def test_failure_classes(code, err, result, kind):
    assert classify_failure(code, err, result, RULES) == kind


@pytest.mark.parametrize("u, tokens", [            # real answers. New input + output, nothing twice
    (dict(input_tokens=16, cache_creation_input_tokens=237658, cache_read_input_tokens=873003, output_tokens=24387,
          cache_creation=dict(ephemeral_1h_input_tokens=237658), service_tier="standard"), 262_061),                   # claude
    (dict(input_tokens=76867, cached_input_tokens=58901, cache_write_input_tokens=0, output_tokens=1528, reasoning_output_tokens=0), 19_494),
    (dict(input_tokens=148665, cache_read_input_tokens=1842560, cache_creation_input_tokens=0, output_tokens=16394, reasoning_tokens=5279,
          total_tokens=2007619, inputTokens=148665, outputTokens=16394, cacheReadTokens=1842560, reasoningTokens=5279), 165_059),   # grok
    (dict(input_tokens=100, output_tokens=20, thinking_tokens=7, cache_read_tokens=50, total_tokens=127), 127),       # agy: thinking is separate
    (dict(total_tokens=90, cache_read_input_tokens=30), 60),            # a CLI that gives only a total
    (dict(total_tokens=90), 90),
    (dict(total_tokens=10, cache_read_input_tokens=30), 0),
    (dict(input_tokens=5, cached_input_tokens=9, output_tokens=2), 2),
    (dict(output_tokens=4), 4),
    (dict(input_tokens=True, output_tokens="9"), 0),
    ({}, 0),
])
def test_usage_counts_what_was_new(u, tokens):
    assert usage(dict(total_cost_usd=0.5, usage=u)) == (0.5, tokens)


def test_usage_survives_nonsense():
    assert usage({}) == (0.0, 0) and usage(dict(total_cost_usd="free", usage=[1])) == (0.0, 0)
    assert usage(dict(total_cost_usd=-3)) == (0.0, 0)


def test_snapshot_takes_everything_and_changes_nothing(make):
    p = make(ids="A")
    tree = ctl.add_worktree(p.h, "tA", 1, "main")
    assert snapshot(tree, "x") == git(tree, "rev-parse", "HEAD").stdout.strip()
    (tree / "README.md").write_text("edited")
    (tree / "new.txt").write_text("untracked")
    before = git(tree, "status", "--porcelain").stdout
    wip = snapshot(tree, "x")
    assert git(tree, "status", "--porcelain").stdout == before and git(p.repo, "show", f"{wip}:new.txt").stdout == "untracked"
    assert git(p.repo, "rev-parse", "refs/harness/wip/x").stdout.strip() == wip


CLI = '''
import json, os, subprocess, sys, time
sys.path.insert(0, HERE)
from pathlib import Path
from harness_ctl import load_yaml
mode, log = sys.argv[1], Path(sys.argv[2])
packet = load_yaml(Path(os.environ["HARNESS_PROMPT"]).read_text().split("Task packet:")[1])
letter = packet["task"][1:]
with open(log, "a") as f:
    f.write(json.dumps({"mode": mode, "token": packet["token"], "cwd": os.getcwd(), "files": sorted(os.listdir(".")),
                        "effects": packet["unknown_effects"], "failed": packet["failed_approaches"], "stdin": sys.stdin.read()[:20]}) + "\\n")

def git(*a):
    subprocess.run(["git", "-c", "user.name=w", "-c", "user.email=w@x", *a], check=True, capture_output=True)

def notify():
    """Ask the harness first, then send, exactly once whoever runs this."""
    r = subprocess.run([sys.executable, HERE + "/harness_ctl.py", "reserve", "--project", "demo", "--task", packet["task"],
                        "--token", str(packet["token"]), "--key", "notify-ops", "--payload", '{"to": "ops"}', "--kind", "effect"],
                       capture_output=True, text=True)
    status = json.loads(r.stdout)["status"]
    if status == "new":
        with open(str(log) + ".sent", "a") as f:
            f.write(mode + "\\n")
    return status

if mode.startswith("limit"):                      # did half the work, then ran out of quota
    Path(f"src/{letter}").mkdir(parents=True, exist_ok=True)
    Path(f"src/{letter}/half.txt").write_text("partial")
    if "notify" in mode:
        notify()
    print("HTTP 429 Too Many Requests; retry-after: 120", file=sys.stderr)
    sys.exit(1)
if mode == "auth":
    print("authentication required", file=sys.stderr)
    sys.exit(1)
if mode == "context":
    print("prompt is too long", file=sys.stderr)
    sys.exit(1)
if mode == "hang":
    time.sleep(60)
if mode == "good-notify":
    assert notify() == "unknown"
if mode.startswith("sandboxed"):                  # like Codex: may write files here, may not touch Git
    Path(f"{letter}.txt").write_text("ok\\n")
    Path("__pycache__").mkdir(exist_ok=True)
    Path("__pycache__/x.pyc").write_text("cache")
    if "stray" in mode:
        Path("elsewhere.txt").write_text("x")
    if "slow" in mode:
        time.sleep(60)
elif mode != "idle":
    Path(f"{letter}.txt").write_text("no\\n" if mode == "bad" else "ok\\n")
    if mode == "commits-notes":
        Path(packet["handoff_file"]).write_text("{}")
    git("add", "-A")
    git("commit", "-qm", "work")
assert os.environ["HARNESS_HANDOFF"] == packet["handoff_file"] and Path(packet["handoff_file"]).parent.samefile(".")
Path(packet["handoff_file"]).write_text(json.dumps({"next": "nothing", "transcript": "user: secret chat", "failed_approaches": ["f1"],
    "discoveries": [{"text": "t", "scope": [f"src/{letter}"], "evidence": "e"}, {"text": "bad"}, {"text": "t", "scope": ["/etc"], "evidence": "e"}]}))
print("chatter")
print(json.dumps({"result": "done", "total_cost_usd": 0.5, "usage": {"input_tokens": 100, "output_tokens": 20}}))
if "crash" in mode:
    sys.exit(3)
'''


@pytest.fixture
def rig(make, tmp_path, monkeypatch):
    """A registered project, a governor and a ladder of fake CLIs."""
    monkeypatch.setenv("HARNESS_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    script, log = tmp_path / "cli.py", tmp_path / "calls.jsonl"
    script.write_text(f"HERE = {str(HERE)!r}\n" + CLI)

    class Rig:
        def __init__(self, ids="A", **over):
            self.p = make(ids=ids, **over)
            self.p.clock.now = time.time()
            self.gov = Governor(tmp_path / "home/governor.db", gov_config(), self.p.clock, lambda: 1)
            (tmp_path / "home/projects.json").write_text(json.dumps({"demo": dict(state=str(self.p.state), repo=str(self.p.repo))}))

        def ladder(self, **modes):
            return dict(schema=SCHEMA, order=list(modes), failures=RULES, providers={
                k: dict(run=[sys.executable, str(script), m, str(log)], max_minutes=1, expect_tokens=10) for k, m in modes.items()})

        def calls(self):
            return [json.loads(x) for x in log.read_text().splitlines()]
        sent = property(lambda self: Path(str(log) + ".sent").read_text().split())
    return Rig


def test_work_from_claim_to_landing(rig):
    r = rig()
    out = work(r.p.h, r.gov, r.ladder(claude="good"))
    assert out["status"] == "landed" and out["detail"] == r.p.main() and r.p.h.audit().status == "done"
    b = r.p.h.breaker("tA")
    assert (b.cost, b.tokens, b.steps) == (0.5, 120, 1) and r.gov.report()["grants"] == {}
    s = [e for e in r.p.h.events.read() if e["kind"] == "session"][0]
    assert s["usage"] == {"input_tokens": 100, "output_tokens": 20} and "chatter" in Path(s["blob"]).read_text()
    assert r.gov.report()["providers"]["claude"]["tokens"] == 120 and r.calls()[0]["stdin"].startswith("You are one attempt")
    assert r.p.h.packet("tA")["failed_approaches"] == ["f1"] and len(r.p.h.tasks.get("discoveries")) == 1
    assert not list((r.p.state / "trees").iterdir()) and "secret chat" not in (r.p.state / "events.jsonl").read_text()
    assert work(r.p.h, r.gov, r.ladder(claude="good"))["status"] == "idle"


def test_429_moves_to_the_next_cli_without_repeating_the_effect(rig):
    r = rig()
    out = work(r.p.h, r.gov, r.ladder(claude="limit-notify", codex="limit-notify", grok="good-notify"))
    assert (out["status"], out["provider"]) == ("landed", "grok")
    a, b, c = r.calls()
    assert [x["token"] for x in (a, b, c)] == [1, 2, 3] and len({x["cwd"] for x in (a, b, c)}) == 3
    assert "src" not in a["files"] and "src" in b["files"] and "src" in c["files"]      # half-done files travel
    assert a["effects"] == [] and b["effects"][0]["key"] == c["effects"][0]["key"] == "notify-ops"
    assert r.sent == ["limit-notify"]                                                   # sent once, by the first CLI
    assert git(r.p.repo, "for-each-ref", "refs/harness").stdout == ""                   # snapshots are cleaned up
    row = r.p.row("tA")
    assert (row["tries"], row["handoffs"]) == (0, 2) and not r.gov.available("claude") and r.p.h.breaker("tA").steps == 3
    assert r.gov.report()["grants"] == {}


def test_nobody_left_parks_the_work_and_the_next_run_continues_it(rig):
    r = rig()
    out = work(r.p.h, r.gov, r.ladder(claude="limit", codex="auth"))
    assert out["status"] == "parked" and r.p.row("tA")["state"] == "open" and r.p.row("tA")["tries"] == 0
    assert work(r.p.h, r.gov, r.ladder(claude="good", codex="good")) == {"status": "waiting", "why": "no provider is available"}
    r.gov.provider_ok("codex")
    assert work(r.p.h, r.gov, r.ladder(claude="good", codex="good"))["status"] == "landed"
    assert "src" in r.calls()[-1]["files"]


def test_full_context_gets_a_fresh_session_on_the_same_provider(rig):
    r = rig()
    assert work(r.p.h, r.gov, r.ladder(claude="context", codex="good"))["status"] == "landed"
    assert [(c["mode"], c["token"]) for c in r.calls()] == [("context", 1), ("context", 2), ("good", 3)]
    assert r.gov.available("claude")            # a full window is not the provider's fault


def test_too_many_handovers_end_with_a_person(rig):
    r = rig()
    r.p.h.MAX_HANDOFFS = 1
    out = work(r.p.h, r.gov, r.ladder(claude="limit", codex="limit", grok="limit"))
    assert out["status"] == "escalated" and "too often" in out["why"] and len(inbox(r.p.h)) == 1
    assert r.p.row("tA")["tip"] == out["wip"] and r.gov.report()["grants"] == {}


def test_no_commit_and_bad_commit_cost_tries(rig):
    r = rig(max_tries=2)
    assert work(r.p.h, r.gov, r.ladder(claude="idle"))["detail"] == "no change" and r.p.row("tA")["tries"] == 1
    out = work(r.p.h, r.gov, r.ladder(claude="bad"))
    assert out["status"] == "poisoned" and r.p.row("tA")["state"] == "poisoned"
    assert any("without changing anything" in f for f in r.calls()[-1]["failed"])


def test_a_worker_without_access_to_git_lands_like_any_other(rig):
    r = rig()
    git(r.p.repo, "checkout", "-q", "main"), (r.p.repo / ".gitignore").unlink(), git(r.p.repo, "commit", "-qam", "no ignore file")
    git(r.p.repo, "checkout", "-q", "desk")
    out = work(r.p.h, r.gov, r.ladder(codex="sandboxed"))
    assert out["status"] == "landed" and r.p.h.audit().status == "done"
    files = git(r.p.repo, "ls-tree", "-r", "--name-only", "main").stdout.split()
    assert sorted(files) == ["A.txt", "README.md"]                          # no notes, no caches
    assert r.p.h.packet("tA")["failed_approaches"] == ["f1"]                # and the notes arrived
    assert "tA by codex" in git(r.p.repo, "log", "--format=%s", "main").stdout


def test_notes_a_worker_committed_do_not_ship(rig):
    r = rig()
    assert work(r.p.h, r.gov, r.ladder(claude="commits-notes"))["status"] == "landed"
    assert ctl.HANDOFF not in git(r.p.repo, "ls-tree", "-r", "--name-only", "main").stdout


def test_files_outside_the_scope_are_named_not_dropped(rig):
    r = rig()
    out = work(r.p.h, r.gov, r.ladder(codex="sandboxed-stray"))
    assert out["status"] == "rejected" and "elsewhere.txt" in out["detail"]


def test_folders_the_contract_calls_scratch_are_not_committed(rig):
    r = rig(scratch=["elsewhere.txt"])
    assert work(r.p.h, r.gov, r.ladder(codex="sandboxed-stray"))["status"] == "landed"


def test_a_session_cut_off_keeps_its_files_but_does_not_land(rig):
    r = rig()
    ladder = r.ladder(codex="sandboxed-slow")
    ladder["providers"]["codex"]["max_minutes"] = 0.05
    out = work(r.p.h, r.gov, ladder, every=0.02)
    assert (out["status"], r.p.row("tA")["state"], r.p.row("tA")["tries"]) == ("rejected", "open", 1) and "stopped" in out["detail"]
    assert work(r.p.h, r.gov, r.ladder(claude="idle"))["status"] == "landed" and "A.txt" in r.calls()[-1]["files"]


def test_a_worker_that_committed_everything_and_then_crashed_still_counts(rig):
    r = rig()
    assert work(r.p.h, r.gov, r.ladder(claude="good-crash"))["status"] == "landed"


@pytest.mark.parametrize("status", ["busy", "retry"])
def test_finished_work_that_had_to_wait_lands_without_another_session(rig, monkeypatch, status):
    r = rig()
    keep = ctl.land
    monkeypatch.setattr(ctl, "land", lambda *a, **k: {"status": status, "detail": "later"})
    assert work(r.p.h, r.gov, r.ladder(claude="good"))["status"] == status and r.p.row("tA")["state"] == "open"
    monkeypatch.setattr(ctl, "land", keep)
    used = r.gov.report()["providers"]["claude"]
    assert work(r.p.h, r.gov, r.ladder(claude="good"))["status"] == "landed" and len(r.calls()) == 1
    now = r.gov.report()
    assert (now["providers"]["claude"]["tokens"], now["grants"]) == (used["tokens"], {}) and not list((r.p.state / "trees").iterdir())


def test_only_the_commit_that_waited_skips_the_session(rig, monkeypatch):
    r = rig()
    keep = ctl.land
    monkeypatch.setattr(ctl, "land", lambda *a, **k: {"status": "busy", "detail": "later"})
    work(r.p.h, r.gov, r.ladder(claude="bad"))
    monkeypatch.setattr(ctl, "land", keep)
    assert work(r.p.h, r.gov, r.ladder(claude="good"))["status"] == "rejected" and len(r.calls()) == 1      # the waiting commit was bad
    assert work(r.p.h, r.gov, r.ladder(claude="good"))["status"] == "landed" and len(r.calls()) == 2


def test_rejected_work_is_released_for_the_next_run(rig):
    r = rig()
    assert work(r.p.h, r.gov, r.ladder(claude="bad"))["status"] == "rejected" and r.p.row("tA")["state"] == "open"
    assert work(r.p.h, r.gov, r.ladder(claude="good"))["status"] == "landed"


def test_a_worker_that_lost_its_lease_is_stopped(rig):
    r = rig()

    class Jump(Clock):
        calls = 0

        def __call__(self):
            self.calls += 1
            return time.time() + (10_000 if self.calls > 60 else 0)
    r.p.h.clock = r.p.h.tasks.clock = r.p.h.events.clock = Jump()
    began = time.time()
    out = work(r.p.h, r.gov, r.ladder(claude="hang"), every=0.02)
    assert out == {"status": "stale", "task": "tA"} and time.time() - began < 30


def test_a_session_that_never_ends_is_cut_off(rig):
    r, began = rig(), time.time()
    ladder = r.ladder(claude="hang")
    ladder["providers"]["claude"]["max_minutes"] = 0.01
    assert work(r.p.h, r.gov, ladder)["detail"] == "no change" and time.time() - began < 20
    assert r.gov.available("claude")            # slow is not an outage


def test_a_spent_budget_ends_the_run_with_a_person(rig):
    r = rig(limits=dict(max_steps=1))
    out = work(r.p.h, r.gov, r.ladder(claude="good"))
    assert out["status"] == "escalated" and "steps budget" in out["why"]


def test_no_slot_for_the_next_provider_waits_without_losing_work(rig):
    r = rig()
    r.gov.cfg["providers"]["codex"]["max_concurrent"] = 1
    r.gov.admit("low", "build", "codex")
    out = work(r.p.h, r.gov, r.ladder(claude="limit", codex="good"))
    assert out["status"] == "waiting" and "concurrency" in out["why"] and r.p.row("tA")["state"] == "open"
    assert "src/A/half.txt" in git(r.p.repo, "ls-tree", "-r", "--name-only", r.p.row("tA")["tip"]).stdout


def test_success_clears_a_providers_record(rig):
    r = rig()
    for _ in range(3):
        r.gov.provider_failed("claude", "outage")
    r.p.clock.now += 3600
    assert work(r.p.h, r.gov, r.ladder(claude="good"))["status"] == "landed"
    assert r.gov.provider_failed("claude", "outage") == 60
    with pytest.raises(HarnessError, match="unknown provider"):
        work(r.p.h, r.gov, r.ladder(claude="good"), provider="zz")


def test_model_written_notes_are_filtered(tmp_path):
    f = tmp_path / "n.json"
    f.write_text(json.dumps(dict(next=5, failed_approaches="x", open_risks=[1], transcript="no", discoveries=[5, dict(text="t")])))
    assert ctl._read_notes(f) == dict(open_risks=["1"], discoveries=[])
    f.write_text(json.dumps(dict(next="run B", discoveries=[dict(text="t", scope=["a"], evidence="e")])))
    assert ctl._read_notes(f) == dict(next="run B", discoveries=[dict(text="t", scope=["a"], evidence="e")])
    for bad in ("not json", "[]", '"x"'):
        f.write_text(bad)
        assert ctl._read_notes(f) == {}
    assert ctl._read_notes(tmp_path / "missing") == {}


def test_a_missing_cli_is_a_failed_session_not_a_crash(rig):
    r = rig()
    ladder = r.ladder(claude="good")
    ladder["providers"]["claude"]["run"] = ["/no/such/cli"]
    assert work(r.p.h, r.gov, ladder)["status"] == "rejected" and r.gov.report()["grants"] == {}


def test_work_respects_the_writer_limit_and_the_machine(rig):
    r = rig(ids="AB")
    c = r.p.h.claim("someone")
    out = work(r.p.h, r.gov, r.ladder(claude="good"))
    assert out["status"] == "waiting" and "1 of 1 writers" in out["why"]
    r.p.h.release(*c, "done")
    r.gov.pressure = lambda: 4
    r.gov.admit("low", "build")
    assert work(r.p.h, r.gov, r.ladder(claude="good"))["why"] == "memory pressure"
    assert r.p.row("tA")["state"] == "open"


def test_a_local_model_needs_the_model_slot_too(rig):
    r = rig()
    rung = dict(needs="mlx")
    held = r.gov.admit("low", "build")
    assert "beside" in admit_writer(r.p.h, r.gov, None, rung, None)["why"]
    assert list(r.gov.report()["grants"]) == [held["grant"]]        # the writer slot was handed back
    r.gov.release(held["grant"])
    assert len(admit_writer(r.p.h, r.gov, None, rung, None)["grants"]) == 2


def test_landing_waits_for_a_build_slot(rig):
    r = rig()
    c, tip = r.p.h.claim("w"), r.p.good("A")
    held = r.gov.admit("low", "mlx", pid=os.getpid())
    assert land(r.p.h, r.gov, *c, tip, patience=0)["status"] == "busy" and r.p.row("tA")["tries"] == 0
    r.p.clock.now += 10_000                     # the lease ends while it queues: stop waiting at once
    began = time.time()
    assert land(r.p.h, r.gov, *c, tip, patience=6)["status"] == "busy" and time.time() - began < 3
    r.gov.release(held["grant"])
    assert land(r.p.h, r.gov, *r.p.h.claim("w"), tip)["status"] == "landed" and r.gov.report()["grants"] == {}


def test_no_gate_runs_without_the_build_slot(rig, capsys, monkeypatch):
    r = rig()
    monkeypatch.setattr(ctl.Governor.__init__, "__defaults__", (time.time, lambda: 1))
    write_config()
    c = r.p.h.claim("w")
    r.p.h.submit(*c, r.p.good("A"))
    seen = []
    monkeypatch.setattr(ctl.time, "sleep", lambda s: (seen.append(s), ctl.open_governor().release(held["grant"])))
    for args in (("verify", "--task", "tA", "--token", c.token), ("audit",)):
        held = ctl.open_governor().admit("low", "mlx", pid=os.getpid())
        out = cli(capsys, args[0], "--project", "demo", *args[1:])
        assert out["status"] in ("rejected", "unfinished", "green")
    assert seen.count(2.0) == 2                 # both waited for the local model to leave


def test_landing_retries_when_the_target_moves(rig):
    r = rig()
    left = [3]

    def racing(ctx):
        if left[0]:
            left[0] -= 1
            r.p.move_main({f"o{left[0]}": "x"})
        return file_gate(ctx)
    r.p.h.gate = racing
    assert land(r.p.h, r.gov, *r.p.h.claim("w"), r.p.good("A"))["status"] == "landed"
    assert r.p.row("tA")["rebase_retries"] == 3 and r.p.row("tA")["tries"] == 0


def test_packets_carry_facts_not_conversations(make):
    p = make(ids="A")
    c = p.h.claim("claude")
    p.h.step(*c, "say", "RAW MODEL OUTPUT")
    tree = ctl.add_worktree(p.h, "tA", 1, "main")
    (tree / "A.txt").write_text("x" * 50 + "\n")
    git(tree, "add", "A.txt")
    path, packet = write_packet(p.h, "tA", 1, tree, "because", max_diff=60)
    text = path.read_text()
    assert "RAW MODEL OUTPUT" not in text and load_yaml(text) == packet and "[cut:" in packet["diff"]
    assert packet["remaining"]["steps"] == 1999 and set(packet) <= ctl.PACKET_KEYS
    whole = git(tree, "diff", "main").stdout
    assert "[cut" not in write_packet(p.h, "tA", 1, tree, max_diff=len(whole))[1]["diff"]
    p.h.packet = lambda task: {"transcript": "..."}
    with pytest.raises(HarnessError, match="unexpected field"):
        write_packet(p.h, "tA", 1, tree)


@pytest.mark.parametrize("change", [dict(schema=1), dict(order=["ghost"]), dict(projects={"demo": {"order": ["ghost"]}}),
                                    dict(failures=[dict(kind="magic", match="x")]), dict(providers={"claude": {"run": []}}),
                                    dict(providers={"claude": {"run": "claude"}}),
                                    dict(providers={"claude": {"run": ["x"]}, "zz": {"run": ["x"]}}),
                                    dict(providers={"claude": {"run": ["x"], "expect_tokens": 801}})])
def test_bad_ladders_are_refused(change):
    good = dict(schema=SCHEMA, order=["claude"], failures=RULES, providers={"claude": {"run": ["x"], "expect_tokens": 800}})
    validate_ladder(good, governor())
    with pytest.raises(HarnessError):
        validate_ladder({**good, **change}, governor())


def test_private_projects_stay_on_their_own_ladder():
    g = governor()
    ladder = dict(order=["claude", "codex"], projects={"secret": {"order": ["grok"]}})
    assert next_provider(ladder, "demo", None, g) == "claude" and next_provider(ladder, "demo", "claude", g) == "codex"
    assert next_provider(ladder, "secret", None, g) == "grok"
    g.provider_failed("grok", "outage")
    assert next_provider(ladder, "secret", None, g) is None


# ================================================================ approvals

KEY = base64.b32encode(b"12345678901234567890").decode()


def test_totp_matches_rfc_6238():
    assert [totp(KEY, t // 30) for t in (59, 1111111109, 1234567890, 20000000000)] == ["287082", "081804", "005924", "353130"]


def test_codes_work_once_and_wrong_ones_lock():
    c = Clock()
    g = governor(c)
    now = int(c.now // 30)
    check_code(g, KEY, totp(KEY, now))
    for used in (now, now - 1):
        with pytest.raises(HarnessError, match="wrong or used"):
            check_code(g, KEY, totp(KEY, used))
    c.now += 90
    for _ in range(3):
        with pytest.raises(HarnessError, match="wrong or used"):
            check_code(g, KEY, "000000")
    with pytest.raises(HarnessError, match="locked"):
        check_code(g, KEY, totp(KEY, int(c.now // 30)))
    c.now += 900
    check_code(g, KEY, totp(KEY, int(c.now // 30)))
    g = governor(c)
    for _ in range(5):
        with pytest.raises(HarnessError, match="wrong"):
            check_code(g, KEY, "000000")
    c.now += 899
    with pytest.raises(HarnessError, match="locked"):
        check_code(g, KEY, "000000")
    c.now += 1                                  # exactly 15 minutes
    check_code(g, KEY, totp(KEY, int(c.now // 30)))


def test_an_answer_from_telegram(rig):
    r = rig(limits=dict(max_cost=100))
    h = r.p.h
    c = h.claim("w")
    h.escalate(*c, "Which date format do existing importers expect?")
    p = inbox(h)[0]
    assert p["id"] == "E1" and "Which date format" in p["telegram"]["text"] and "E1 <letter> <code" in p["telegram"]["text"]
    assert len(p["telegram"]["text"]) <= 4096 and load_yaml(dump_yaml(p)) == json.loads(json.dumps(p))
    code = lambda: totp(KEY, int(r.p.clock.now // 30))
    with pytest.raises(HarnessError, match="approver-setup"):
        answer(h, r.gov, "E1", "A", code())
    (ctl.home() / "approver.key").write_text(KEY)
    for eid, choice, given, why in (("E9", "A", code(), "unknown"), ("E1", "Z", code(), "choose one"), ("E1", "A", "123", "wrong")):
        with pytest.raises(HarnessError, match=why):
            answer(h, r.gov, eid, choice, given)
    assert r.p.row("tA")["state"] == "escalated"
    assert answer(h, r.gov, "E1", "B", code())["state"] == "open"
    assert h.breaker("tA").lim.max_cost == 125 and inbox(h) == []       # the amount comes from the packet
    r.p.clock.now += 60
    with pytest.raises(HarnessError, match="already closed"):
        answer(h, r.gov, "E1", "B", code())
    h.escalate(*h.claim("w"), "again")
    assert answer(h, r.gov, "E2", "C", code())["state"] == "escalated" and inbox(h) == []


def test_a_task_that_ran_out_of_tries_reaches_a_person_once(rig):
    r = rig(ids="AB", max_tries=1)
    h = r.p.h

    def lose():
        c = h.claim("w", task="tA")
        assert h.land(*c, r.p.branch("bad", {"A.txt": "no\n"})).status == "poisoned"
    lose()
    first = inbox(h)
    assert [(p["id"], p["task"], p["state"]) for p in first] == [("E1", "tA", "poisoned")]
    assert "1 tries failed" in first[0]["reason"] and "failed ['A']" in first[0]["telegram"]["text"]
    assert inbox(h) == first                                                # asking again raises nothing new
    (ctl.home() / "approver.key").write_text(KEY)
    code = lambda: totp(KEY, int(r.p.clock.now // 30))
    answer(h, r.gov, "E1", "A", code())
    assert inbox(h) == [] and r.p.row("tA")["state"] == "open"
    lose()
    assert [p["id"] for p in inbox(h)] == ["E2"]                            # it failed again: a new question
    r.p.clock.now += 60
    assert answer(h, r.gov, "E2", "C", code())["state"] == "poisoned" and inbox(h) == []


def test_a_worker_that_vanished_on_the_last_try_is_reported_too(rig):
    r = rig(max_tries=1)
    r.p.h.claim("w")
    r.p.clock.now += 10 ** 5                                                # nobody calls status or claim in between
    assert "1 tries failed" in inbox(r.p.h)[0]["reason"]


def test_an_answer_code_is_not_passed_to_the_worker_as_guidance(rig):
    r = rig()
    (ctl.home() / "approver.key").write_text(KEY)
    r.p.h.escalate(*r.p.h.claim("w"), "help")
    answer(r.p.h, r.gov, "E1", "A", totp(KEY, int(r.p.clock.now // 30)))
    assert r.p.h.packet("tA")["guidance"] == []
    assert [(e["id"], e["choice"]) for e in r.p.h.events.read() if e["kind"] == "answer"] == [("E1", "A")]


# ================================================================ worktrees, checks and the worker's environment

def test_cleaning_one_task_leaves_its_namesakes_alone(make):
    p = make(ids="A", tasks=[dict(id=i, owns=[f"src/{i}"], assertions=["A"]) for i in ("api", "api-tests", "api-1")])
    trees = {}
    for i in ("api", "api-tests", "api-1"):
        c = p.h.claim("w", task=i)
        trees[i] = ctl.add_worktree(p.h, i, c.token, p.h.head())
        (trees[i] / "draft.txt").write_text(i)
        snapshot(trees[i], f"{p.h.tag}/{i}-{c.token}")
    ctl.drop_worktrees(p.h, "api")
    assert [t.exists() for t in trees.values()] == [False, True, True]
    assert (trees["api-tests"] / "draft.txt").read_text() == "api-tests"    # uncommitted work of a running task
    assert git(p.repo, "for-each-ref", "--format=%(refname:lstrip=4)", "refs/harness/wip").stdout.split() == ["api-1-1", "api-tests-1"]


def test_snapshots_of_two_runs_do_not_meet(make, tmp_path):
    p = make(ids="A")
    other = ctl.Harness.init(tmp_path / "second", p.repo, contract("A"), "owner", file_gate, p.clock)
    assert other.tag != p.h.tag
    tree = ctl.add_worktree(other, "tA", other.claim("w").token, other.head())
    (tree / "draft.txt").write_text("x")
    wip = snapshot(tree, f"{other.tag}/tA-1")
    ctl.drop_worktrees(p.h, "tA")
    assert git(p.repo, "rev-parse", f"refs/harness/wip/{other.tag}/tA-1").stdout.strip() == wip and tree.exists()
    other.close()


def test_a_swap_files_its_snapshot_under_its_own_run(rig):
    r = rig()
    work(r.p.h, r.gov, r.ladder(claude="limit"))
    assert git(r.p.repo, "for-each-ref", "--format=%(refname)", "refs/harness").stdout.split() == [f"refs/harness/wip/{r.p.h.tag}/tA-1"]


def test_workers_may_run_exactly_the_approved_checks(rig):
    r = rig(ids="AB", assertions=[dict(id="A", behavior="ok", cmd=["uv", "run", "pytest", "-q"]),
                                  dict(id="B", behavior="ok", cmd=["npm", "test"])])
    rung = dict(run=["claude", "--allowedTools", "Bash(git add *),{checks}", "-p"], max_minutes=3)
    assert ctl.with_checks(r.p.h, rung) == dict(rung, run=["claude", "--allowedTools", "Bash(git add *),Bash(uv run pytest -q),Bash(npm test)", "-p"])
    assert rung["run"][2].endswith("{checks}")                              # the shared ladder is not edited


@pytest.mark.parametrize("cmd", [None, ["a", "x,y"], ["sh", "-c", "f(x)"], ["ls", "*"]])
def test_a_check_that_could_widen_the_rule_is_left_out(rig, cmd):
    r = rig(ids="A", assertions=[dict(id="A", behavior="ok", cmd=cmd)])
    assert ctl.with_checks(r.p.h, dict(run=["Bash(git add *),{checks}"]))["run"] == ["Bash(git add *)"]


def test_the_approved_checks_reach_the_worker_command(rig):
    r = rig(assertions=[dict(id="A", behavior="ok", cmd=["true"])])
    ladder = r.ladder(claude="good")
    ladder["providers"]["claude"]["run"].append("{checks}")
    seen = []
    keep = ctl.run_cli
    ctl.run_cli = lambda rung, *a: seen.append(rung["run"][-1]) or keep(rung, *a)
    try:
        work(r.p.h, r.gov, ladder)
    finally:
        ctl.run_cli = keep
    assert seen == ["Bash(true)"]


def test_a_worker_does_not_inherit_the_callers_session(tmp_path, monkeypatch):
    for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SAFE_MODE", "CLAUDE_CODE_OAUTH_TOKEN", "KEEP_ME"):
        monkeypatch.setenv(k, "1")
    (tmp_path / "p").write_text("x")
    show = [sys.executable, "-c", "import os; print(*sorted(k for k in os.environ if k.startswith(('CLAUDECODE', 'CLAUDE_CODE_', 'KEEP'))))"]
    out = ctl.run_cli(dict(run=show, env=["CLAUDE_CODE_OAUTH_TOKEN"]), tmp_path, {"HARNESS_PROMPT": str(tmp_path / "p")}, lambda: True)
    assert out["stdout"].split() == ["CLAUDE_CODE_OAUTH_TOKEN", "KEEP_ME"]


def test_the_shipped_claude_worker_loads_no_personal_plugins():
    run = load_yaml((CONFIG / "fallback_ladder.yaml").read_text())["providers"]["claude"]["run"]
    assert run[run.index("--setting-sources") + 1] == "project" and run[run.index("--allowedTools") + 1].endswith(",{checks}")
    assert "--ignore-user-config" in load_yaml((CONFIG / "fallback_ladder.yaml").read_text())["providers"]["codex"]["run"]


# ================================================================ MCP and CLI

def rpc(h, role, method, rid=1, **params):
    return mcp_reply(h, role, {"jsonrpc": "2.0", "id": rid, "method": method, "params": params})


def test_mcp_speaks_both_protocol_generations(make):
    h = make(ids="A").h
    d = rpc(h, "worker", "server/discover", _meta={ctl.VERSION_KEY: "2026-07-28"})["result"]
    assert d["resultType"] == "complete" and "2026-07-28" in d["supportedVersions"] and d["ttlMs"] and d["cacheScope"] == "private"
    assert rpc(h, "worker", "initialize", protocolVersion="2025-06-18")["result"]["protocolVersion"] == "2025-06-18"
    assert rpc(h, "worker", "initialize", protocolVersion="1999-01-01")["result"]["protocolVersion"] == "2025-11-25"
    assert "tools" in rpc(h, "worker", "tools/list", _meta={ctl.VERSION_KEY: "2025-11-25"})["result"]
    with pytest.raises(HarnessError, match="role"):
        ctl.mcp_serve(h, "root", [], None)
    e = rpc(h, "worker", "tools/list", _meta={ctl.VERSION_KEY: "2099-01-01"})["error"]
    assert e["code"] == -32022 and "2026-07-28" in e["data"]["supported"]
    assert mcp_reply(h, "worker", {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert rpc(h, "worker", "nope")["error"]["code"] == -32601 and "result" in rpc(h, "worker", "ping")


def test_mcp_roles_see_different_tools(make):
    h = make(ids="A").h
    tools = {role: [t["name"] for t in rpc(h, role, "tools/list")["result"]["tools"]] for role in ("worker", "cockpit")}
    assert tools["worker"] == sorted(tools["worker"]) and "submit" in tools["worker"] and "land" in tools["cockpit"]
    assert not {"land", "answer", "claim", "audit"} & set(tools["worker"]) and "resume" not in tools["worker"] + tools["cockpit"]
    assert rpc(h, "worker", "tools/call", name="land", arguments={})["error"]["code"] == -32602


def test_mcp_worker_session(rig, monkeypatch):
    p = rig().p
    monkeypatch.setattr(ctl.Governor.__init__, "__defaults__", (time.time, lambda: 1))
    write_config()
    c = p.h.claim("w")
    ids = dict(task=c.task, token=c.token)

    def tool(name, **a):
        r = rpc(p.h, "worker", "tools/call", name=name, arguments=a)["result"]
        assert json.loads(r["content"][0]["text"]) == r["structuredContent"]
        return r["structuredContent"] if not r["isError"] else r["structuredContent"]["message"]
    assert tool("step", **ids, action="ls", observation="x") == {"act": "CONTINUE"}
    assert tool("reserve", **ids, key="k", payload={"a": 1}, tokens=5)["status"] == "new"
    assert tool("settle", key="k", payload={"a": 1}, cost=0, tokens=5, receipt="r") == {"act": "CONTINUE"}
    assert tool("submit", **ids, tip=p.good("A"))["commit"] and tool("verify", **ids)["status"] == "green"
    assert "needs" in tool("submit", **ids) and "takes" in tool("step", **ids, action=1, observation=1, extra=1)
    assert "another worker" in tool("step", task="tA", token=9, action=1, observation=1)
    assert tool("packet", task="tA")["task"] == "tA" and tool("status")["complete"] is False


def write_config():
    c = gov_config()
    for q in c["providers"].values():
        q["max_tokens"] = 10 ** 7
    (ctl.home() / "global_governor.yaml").write_text(dump_yaml(c))
    (ctl.home() / "fallback_ladder.yaml").write_text(dump_yaml(dict(schema=SCHEMA, order=["claude"], failures=RULES, providers={
        "claude": dict(run=["claude"], expect_tokens=1000)})))


def cli(capsys, *argv):
    code = ctl.main([str(a) for a in argv])
    out = capsys.readouterr()
    return json.loads(out.out if code == 0 else out.err)


def test_cli_end_to_end(rig, capsys, tmp_path, monkeypatch):
    r = rig()
    monkeypatch.setattr(ctl, "memory_pressure", lambda: 1)
    monkeypatch.setattr(ctl.Governor.__init__, "__defaults__", (time.time, lambda: 1))
    write_config()
    c = contract("A", project="low", assertions=[dict(id="A", behavior="ok", cmd=["grep", "-qx", "ok", "A.txt"])])
    (tmp_path / "c.yaml").write_text(dump_yaml(c))
    init = ("init", "--state", tmp_path / "low", "--repo", r.p.repo, "--contract", tmp_path / "c.yaml", "--approver", "owner")
    assert cli(capsys, *init)["project"] == "low" and "already registered" in cli(capsys, *init)["message"]
    shutil.rmtree(tmp_path / "low")
    assert cli(capsys, *init)["project"] == "low"                           # a deleted run can be started again
    assert "tuned" not in json.loads((tmp_path / "low/contract.json").read_text()) and not (ctl.home() / "optimizer").exists()
    assert cli(capsys, "doctor", "--project", "low")["project"]["target_free"] == "ok" and "project" not in cli(capsys, "doctor")
    on = ("--project", "low")
    got = cli(capsys, "claim", *on, "--worker", "claude")
    ids = (*on, "--task", got["task"], "--token", got["token"])
    assert len(cli(capsys, "governor")["grants"]) == 1 and cli(capsys, "heartbeat", *ids) == {"alive": True}
    assert "writers are busy" in cli(capsys, "claim", *on, "--worker", "codex")["why"]
    tree = Path(got["worktree"])
    (tree / "A.txt").write_text("ok\n")
    git(tree, "add", "-A"), git(tree, "commit", "-qm", "x")
    assert cli(capsys, "step", *ids, "--action", '"edit"', "--observation", '"fine"') == {"act": "CONTINUE"}
    assert [cli(capsys, "step", *ids, "--action", '"t"', "--observation", f'"odd {x}"', "--is-error")["act"] for x in "xyz"][-1] == "NUDGE"
    assert cli(capsys, "submit", *ids, "--tip", git(tree, "rev-parse", "HEAD").stdout.strip())["commit"]
    assert cli(capsys, "verify", *ids)["status"] == "green" and cli(capsys, "land", *ids)["status"] == "landed"
    assert cli(capsys, "governor")["grants"] == {} and not tree.exists()
    assert cli(capsys, "audit", *on)["status"] == "done" and cli(capsys, "status", *on)["complete"] is True
    assert cli(capsys, "claim", *on, "--worker", "claude")["task"] is None and cli(capsys, "governor")["grants"] == {}
    assert cli(capsys, "recover", *on)["landings"] == {} and cli(capsys, "inbox", *on) == {"open": []}
    assert "unknown project" in cli(capsys, "status", "--project", "zz")["message"]


def test_several_runs_of_one_project_side_by_side(rig, capsys, tmp_path, monkeypatch):
    r = rig()
    monkeypatch.setattr(ctl.Governor.__init__, "__defaults__", (time.time, lambda: 1))
    write_config()
    git(r.p.repo, "branch", "one", "main"), git(r.p.repo, "branch", "two", "main")

    def init(name, project="low", *more):
        c = contract("A", project=project, main=name, assertions=[dict(id="A", behavior="ok", cmd=["grep", "-qx", "ok", "A.txt"])])
        (tmp_path / f"{name}.json").write_text(json.dumps(c))
        return cli(capsys, "init", "--state", tmp_path / name, "--repo", r.p.repo, "--contract", tmp_path / f"{name}.json", "--approver", "j", *more)
    assert init("one", "low", "--name", "low.run-1")["name"] == "low.run-1" and init("two", "low", "--name", "low.run-2")["project"] == "low"
    assert "already registered" in init("one", "low", "--name", "low.run-1")["message"]
    assert cli(capsys, "claim", "--project", "low.run-1", "--worker", "claude")["task"] == "tA"
    assert cli(capsys, "claim", "--project", "low.run-2", "--worker", "claude")["task"] == "tA"
    assert [g["project"] for g in cli(capsys, "governor")["grants"].values()] == ["low", "low"]     # one project, one quota
    b = cli(capsys, "baseline", "--project", "low.run-2")
    assert b["fails"] == ["A"] and b["holds"] == [] and "build" not in str(cli(capsys, "governor")["grants"])
    bad = init("three", "nobody")
    assert "nobody" in bad["message"] and "global_governor.yaml" in bad["message"] and not (tmp_path / "three").exists()


def test_cli_escalation_and_release_free_the_slot(rig, capsys, monkeypatch):
    r = rig(ids="AB")
    monkeypatch.setattr(ctl.Governor.__init__, "__defaults__", (time.time, lambda: 1))
    write_config()
    on = ("--project", "demo")
    got = cli(capsys, "claim", *on, "--worker", "claude", "--task", "tA")
    e = cli(capsys, "escalate", *on, "--task", "tA", "--token", got["token"], "--reason", "help")
    assert e["kind"] == "escalation_packet" and cli(capsys, "governor")["grants"] == {}
    got = cli(capsys, "claim", *on, "--worker", "claude")
    assert got["task"] == "tB"
    cli(capsys, "release", *on, "--task", "tB", "--token", got["token"], "--reason", "stop")
    assert cli(capsys, "governor")["grants"] == {}
    assert cli(capsys, "resume", *on, "--task", "tA", "--approver", "owner", "--cost", "5")["state"] == "open"
    r.gov.provider_failed("codex", "auth")
    assert cli(capsys, "provider-ok", "codex")["providers"]["codex"]["auth"] is False
    h = ctl.open_project("demo")
    h.escalate(*h.claim("w", task="tA"), "again")
    h.close()
    shown = cli(capsys, "approver-setup")
    key = shown["add_to_authenticator"]
    assert "Do not paste" in shown["KEEP_PRIVATE"] and "approver.key" in shown["if_exposed"]
    back = ("resume", *on, "--task", "tA", "--approver", "owner")
    assert "wrong or used" in cli(capsys, *back)["message"]                 # an agent with a shell gets no further
    now = totp((ctl.home() / "approver.key").read_text().strip(), int(time.time() // 30))
    assert cli(capsys, *back, "--code", now)["state"] == "open"
    h = ctl.open_project("demo")
    e = h.escalate(*h.claim("w", task="tA"), "third")["id"]
    h.close()
    assert "closed" not in cli(capsys, "answer", *on, "--id", e, "--choice", "a", "--code", now)["message"]     # used code
    later = totp((ctl.home() / "approver.key").read_text().strip(), int(time.time() // 30) + 1)
    assert cli(capsys, "answer", *on, "--id", e, "--choice", "a", "--code", later) == {"id": e, "choice": "A", "state": "open"}
    assert key.startswith("otpauth://totp/") and oct((ctl.home() / "approver.key").stat().st_mode)[-3:] == "600"
    assert "exists" in cli(capsys, "approver-setup")["message"]


def test_new_runs_adopt_the_promoted_configuration(rig, capsys, tmp_path, monkeypatch):
    from harness_opt import Archive
    from test_harness_opt import live, passed
    r = rig()
    write_config()
    ar = Archive(ctl.home() / "optimizer")
    run = passed(ar, {"skills.wal": "Open SQLite with busy_timeout."})
    ar.start_canary(run), ar.finish_canary(live(20), live(20))
    second = passed(ar, {"limits.same_error": 2}, parent=run)
    ar.start_canary(second), ar.finish_canary(live(20), live(20))

    def init(name, **over):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(contract("A", project=name, **over)))
        cli(capsys, "init", "--state", tmp_path / name, "--repo", r.p.repo, "--contract", path, "--approver", "owner")
        return ctl.open_project(name)
    a, b = init("low"), init("mid", limits=dict(same_error=5, max_cost=7))
    assert a.contract["harness_run"] == second and a.breaker("tA").lim.same_error == 2
    assert b.breaker("tA").lim.same_error == 5 and b.breaker("tA").lim.max_cost == 7       # the contract wins
    text = ctl.briefing(a, "PACKET")
    assert "- wal: Open SQLite with busy_timeout.\n\nTask packet:\nPACKET" in text and text.startswith(ctl.PROMPT[:60])
    assert ctl.briefing(r.p.h, "PACKET").endswith("Task packet:\nPACKET")
    ar.rollback("test")
    assert ctl.open_project("low").breaker("tA").lim.same_error == 2                        # running work is not changed
    a.close(), b.close()


def test_doctor_reports_real_problems(rig, capsys, monkeypatch):
    rig()
    write_config()
    d = cli(capsys, "doctor")
    assert d["sqlite_wal"] == "ok" and d["event_log"] == "ok" and d["config"] == "ok" and "PROBLEM" in d["approver"] and not d["ok"]
    for level, word in ((1, "normal"), (2, "one thing runs at a time"), (4, "CRITICAL"), (None, "PROBLEM")):
        monkeypatch.setattr(ctl, "_read_pressure", lambda: level)
        assert word in ctl.doctor()["memory_pressure"]
    (ctl.home() / "global_governor.yaml").write_text("schema: 1\n")
    assert "PROBLEM" in cli(capsys, "doctor")["config"]


def test_mcp_server_over_real_pipes(rig):
    r = rig()
    r.p.h.close()
    lines = [{"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {}}, "not json", "",
             {"jsonrpc": "2.0", "method": "notifications/initialized"},
             {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "status", "arguments": {}}}]
    p = subprocess.run([sys.executable, str(HERE / "harness_ctl.py"), "mcp", "--project", "demo", "--role", "cockpit"],
                       input="\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines) + "\n",
                       capture_output=True, text=True, timeout=30)
    out = [json.loads(x) for x in p.stdout.splitlines()]
    assert [o["id"] for o in out] == [1, None, 2] and out[1]["error"]["code"] == -32700
    assert out[2]["result"]["structuredContent"]["project"] == "demo" and p.returncode == 0
    r.p.h = r.p.open()
