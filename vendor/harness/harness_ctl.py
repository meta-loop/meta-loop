#!/usr/bin/env python3
"""harness: the machine-wide layer above harness_core.

  Governor   who may start work now: slots, RAM, provider quota, fairness between projects
  Fallback   what happens when a CLI hits 429, 401 or an outage in the middle of a task
  Work loop  one worker run: admit, claim, worktree, CLI, submit, land
  Packets    what a person sees on Telegram, and how the answer is checked
  CLI, MCP   the only doors for Hermes, Grok Bot or anything else. They hold no state.

Standard library only. State: $HARNESS_HOME (default ~/.harness) and one state
directory per project. Configuration: global_governor.yaml, fallback_ladder.yaml.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Iterable, Mapping

from harness_core import (Act, EventLog, Harness, HarnessError, SCHEMA, StaleLease, Store, atomic_write,
                          _is_cache, canonical, gate_env, git, overlaps, redact, require)


def home() -> Path:
    return Path(os.environ.get("HARNESS_HOME", Path.home() / ".harness")).expanduser()


# ---------------------------------------------------------------- YAML subset

def load_yaml(text: str):
    """Block mappings and lists, [flow, lists], {flow: maps}, plain and quoted scalars, comments.
    Anything else (anchors, tabs, multi-line text) is refused instead of guessed."""
    rows = []
    for n, raw in enumerate(text.split("\n"), 1):
        body = _strip_comment(raw).rstrip()
        if not body.strip() or body.strip() == "---":
            continue
        indent = len(body) - len(body.lstrip(" "))
        require("\t" not in body[:indent + 1], f"line {n}: tabs are not allowed")
        rows.append((indent, body.strip(), n))
    value, rest = _block(rows, 0, rows[0][0] if rows else 0)
    require(rest == len(rows), f"line {rows[rest][2] if rest < len(rows) else 0}: bad indentation")
    return value


def _strip_comment(line: str) -> str:
    quote = ""
    for i, ch in enumerate(line):
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i]
    return line


def _split(text: str, n: int) -> list:
    """Split on commas outside quotes and brackets."""
    out, depth, quote, start = [], 0, "", 0
    for i, ch in enumerate(text):
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append(text[start:i])
            start = i + 1
    require(depth == 0 and not quote, f"line {n}: unbalanced brackets or quotes")
    return [x.strip() for x in out + [text[start:]] if x.strip()]


def _scalar(text: str, n: int):
    text = text.strip()
    if text[:1] == "[" and text[-1:] == "]":
        return [_scalar(x, n) for x in _split(text[1:-1], n)]
    if text[:1] == "{" and text[-1:] == "}":
        return dict(_pair(x, n) for x in _split(text[1:-1], n))
    if text[:1] == '"':
        return json.loads(text)
    if text[:1] == "'":
        require(len(text) > 1 and text[-1] == "'", f"line {n}: unfinished quote")
        return text[1:-1].replace("''", "'")
    require(not text or text[0] not in "&*!|>%@`[{", f"line {n}: unsupported YAML: {text[:30]}")
    if text in ("", "~", "null"):
        return None
    if text in ("true", "false"):
        return text == "true"
    if re.fullmatch(r"[-+]?\d+", text):
        return int(text)
    if re.fullmatch(r"[-+]?\d+\.\d*", text):
        return float(text)
    return text


def _pair(text: str, n: int) -> tuple:
    m = re.match(r"""("[^"]*"|'[^']*'|[^\s'"\[{][^:]*?)\s*:(?:\s+(.*))?$""", text)
    require(m, f"line {n}: expected key: value")
    return str(_scalar(m[1], n)), _scalar(m[2] or "", n)


def _block(rows: list, i: int, indent: int) -> tuple:
    if i < len(rows) and (rows[i][1] + " ").startswith("- "):
        items = []
        while i < len(rows) and rows[i][0] == indent and (rows[i][1] + " ").startswith("- "):
            _, body, n = rows[i]
            inner = body[1:].lstrip()
            shift = indent + len(body) - len(inner)
            if not inner:
                value, i = _block(rows, i + 1, rows[i + 1][0]) if i + 1 < len(rows) and rows[i + 1][0] > indent else (None, i + 1)
            elif inner[0] not in "[{\"'" and re.search(r":(\s|$)", inner):
                rows[i] = (shift, inner, n)     # "- key: value" opens a mapping here
                value, i = _block(rows, i, shift)
            else:
                value, i = _scalar(inner, n), i + 1
            items.append(value)
        return items, i
    out: dict = {}
    while i < len(rows) and rows[i][0] == indent:
        _, body, n = rows[i]
        key, value = _pair(body, n)
        require(key not in out, f"line {n}: duplicate key {key}")
        i += 1
        if value is None and i < len(rows) and (rows[i][0] > indent or (rows[i][0] == indent and rows[i][1].startswith("- "))):
            value, i = _block(rows, i, rows[i][0])
        out[key] = value
    return out, i


def dump_yaml(value, indent: int = 0) -> str:
    """Readable YAML that load_yaml and every other YAML reader accept."""
    pad = "  " * indent
    if isinstance(value, Mapping) and value:
        return "".join(f"{pad}{json.dumps(k) if re.search(r'[^A-Za-z0-9_.-]', k) else k}:" + (
            f"\n{dump_yaml(v, indent + 1)}" if isinstance(v, (Mapping, list)) and v else f" {json.dumps(v, ensure_ascii=False)}\n")
            for k, v in value.items())
    if isinstance(value, list) and value:
        return "".join(f"{pad}-" + (f"\n{dump_yaml(v, indent + 1)}" if isinstance(v, (Mapping, list)) and v
                                    else f" {json.dumps(v, ensure_ascii=False)}\n") for v in value)
    return f"{pad}{json.dumps(value, ensure_ascii=False)}\n"


# ---------------------------------------------------------------- governor

def memory_pressure() -> int:
    """1 normal, 2 warning, 4 critical. Unknown counts as normal; `harness doctor` reports it."""
    return _read_pressure() or 1


PRESSURE = {1: "1, normal",
            2: "2, WARNING: only one thing runs at a time until this is 1. Unload local models or close heavy apps",
            4: "4, CRITICAL: only one thing runs at a time, and macOS may start ending apps"}


def _level(free: float) -> int:
    return 4 if free < 0.05 else 2 if free < 0.12 else 1


def _read_pressure() -> int | None:
    try:
        if sys.platform == "darwin":
            return int(subprocess.run(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"], capture_output=True,
                                      text=True, timeout=5).stdout)
        info = dict(re.findall(r"^(\w+):\s+(\d+)", Path("/proc/meminfo").read_text(), re.M))
        return _level(int(info["MemAvailable"]) / int(info["MemTotal"]))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return None


def validate_governor(cfg: Mapping) -> dict:
    require(cfg.get("schema") == SCHEMA, "unsupported governor schema")
    m = cfg["machine"]
    require(m["keep_free_gb"] >= 0, "keep_free_gb cannot be negative; it would hand out RAM that does not exist")
    budget = m["ram_gb"] - m["keep_free_gb"]
    for name, c in cfg["classes"].items():
        require(0 <= c["ram_gb"] <= budget and c["max"] >= 1, f"class {name} can never be admitted")
        require(set(c.get("excludes") or []) <= set(cfg["classes"]), f"class {name} excludes an unknown class")
    for name, p in cfg["projects"].items():
        require(1 <= p["min_workers"] <= p["max_workers"], f"project {name} needs 1 <= min_workers <= max_workers")
    require(sum(p["min_workers"] for p in cfg["projects"].values()) <= m["max_workers"],
            "guaranteed workers exceed the machine; nobody could be guaranteed anything")
    for name, q in cfg["providers"].items():
        require(q["max_concurrent"] >= 1 and q["window_minutes"] >= 1 and q["max_requests"] >= 1 and q["max_tokens"] >= 1,
                f"provider {name} has an empty quota")
        require(0 <= q.get("reserve_share", 0) < 1, f"provider {name}: reserve_share must be in [0, 1)")
    return dict(cfg)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


class Governor(Store):
    """Admission control for the whole machine. A grant ends when it is released, when the
    process holding it dies (pid given), or after grant_seconds without a renewal (no pid)."""

    def __init__(self, path, config: Mapping, clock: Callable[[], float] = time.time,
                 pressure: Callable[[], int] = memory_pressure):
        self.cfg, self.pressure = validate_governor(config), pressure
        super().__init__(path, clock)

    def _load(self) -> dict:
        s = self.get("governor", {"next": 1, "grants": {}, "providers": {}, "denied": {}, "seen": {}})
        now = self.clock()
        s["grants"] = {k: g for k, g in s["grants"].items()
                       if (_alive(g["pid"]) if g["pid"] else g["expires"] > now)}
        for name, q in self.cfg["providers"].items():
            p = s["providers"].setdefault(name, {"use": [], "blocked_until": 0, "why": "", "strikes": 0, "auth": False})
            p["use"] = [u for u in p["use"] if u["at"] > now - q["window_minutes"] * 60]
        return s

    def admit(self, project: str, kind: str, provider: str | None = None, tokens: int = 0, pid: int | None = None) -> dict:
        """{"admitted": True, "grant": id} or {"admitted": False, "why": ..., "retry_after": seconds}"""
        require(project in self.cfg["projects"], f"unknown project {project}")
        require(kind in self.cfg["classes"], f"unknown class {kind}")
        require(provider is None or provider in self.cfg["providers"], f"unknown provider {provider}")
        level = self.pressure()                 # may run a command: never while holding the database
        now = self.clock()
        with self.tx():
            s = self._load()
            s["seen"][project] = now
            why, wait = self._refusal(s, project, kind, provider, tokens, level, now)
            if why:
                if wait == 0:                   # waiting for machine capacity: others should yield
                    s["denied"][project] = now
                self.put("governor", s)
                return {"admitted": False, "why": why, "retry_after": wait or 30}
            s["denied"].pop(project, None)
            gid, s["next"] = f"G{s['next']}", s["next"] + 1
            s["grants"][gid] = dict(project=project, kind=kind, provider=provider, at=now, pid=pid,
                                    expires=now + self.cfg["machine"].get("grant_seconds", 900))
            if provider:
                s["providers"][provider]["use"].append(dict(at=now, grant=gid, requests=1, tokens=tokens))
            self.put("governor", s)
            return {"admitted": True, "grant": gid}

    def _refusal(self, s, project, kind, provider, tokens, level, now) -> tuple:
        cfg, m, c, grants = self.cfg, self.cfg["machine"], self.cfg["classes"][kind], list(s["grants"].values())
        classes = cfg["classes"]
        if level > m.get("max_pressure", 1) and grants:
            return "memory pressure", 0
        if sum(g["kind"] == kind for g in grants) >= c["max"]:
            return f"all {kind} slots are in use", 0
        clash = [g["kind"] for g in grants
                 if g["kind"] in (c.get("excludes") or []) or kind in (classes[g["kind"]].get("excludes") or [])]
        if clash:
            return f"{kind} cannot run beside {clash[0]}", 0
        if sum(classes[g["kind"]]["ram_gb"] for g in grants) + c["ram_gb"] > m["ram_gb"] - m["keep_free_gb"]:
            return "not enough RAM", 0
        if c.get("workers", 0):
            held = {p: sum(g["project"] == p and classes[g["kind"]].get("workers", 0) for g in grants) for p in cfg["projects"]}
            me, free = cfg["projects"][project], m["max_workers"] - sum(held.values())
            if held[project] >= me["max_workers"]:
                return "project is at its worker cap", 30
            if free < 1:
                return "all workers are busy", 0
            if held[project] >= me["min_workers"]:      # borrowing beyond the guarantee
                active = [p for p in cfg["projects"] if p != project
                          and now - s["seen"].get(p, -1e18) < m.get("active_minutes", 30) * 60]
                if free <= sum(max(0, cfg["projects"][p]["min_workers"] - held[p]) for p in active):
                    return "remaining workers are guaranteed to other projects", 0
                ahead = [p for p in active if cfg["projects"][p]["priority"] > me["priority"]
                         and now - s["denied"].get(p, -1e18) < m.get("yield_seconds", 120)]
                if ahead:
                    return f"yielding to {ahead[0]}", 0
        if provider:
            q, p = cfg["providers"][provider], s["providers"][provider]
            if p["auth"]:
                return f"{provider} needs a new sign-in", 3600
            if now < p["blocked_until"]:
                return f"{provider}: {p['why']}", max(1, round(p["blocked_until"] - now))
            if sum(g["provider"] == provider for g in grants) >= q["max_concurrent"]:
                return f"{provider} is at its concurrency cap", 30
            top = max(x["priority"] for x in cfg["projects"].values())
            share = 1.0 if cfg["projects"][project]["priority"] == top else 1.0 - q.get("reserve_share", 0)
            if (sum(u["requests"] for u in p["use"]) + 1 > q["max_requests"] * share
                    or sum(u["tokens"] for u in p["use"]) + tokens > q["max_tokens"] * share):
                return f"{provider} quota for this window is used up", 300
        return "", 0

    def renew(self, grant: str) -> bool:
        with self.tx():
            s = self._load()
            if grant not in s["grants"]:
                return False
            s["grants"][grant]["expires"] = self.clock() + self.cfg["machine"].get("grant_seconds", 900)
            self.put("governor", s)
            return True

    def release(self, grant: str, tokens: int | None = None, requests: int | None = None) -> None:
        """Give the slot back and replace the token estimate with what was really used."""
        with self.tx():
            s = self._load()
            g = s["grants"].pop(grant, None)
            for u in s["providers"][g["provider"]]["use"] if g and g["provider"] else []:
                if u["grant"] == grant:
                    u.update(tokens=u["tokens"] if tokens is None else tokens,
                             requests=u["requests"] if requests is None else requests)
            self.put("governor", s)

    def provider_failed(self, provider: str, kind: str, retry_after: float | None = None) -> float:
        """Returns the seconds until this provider may be tried again."""
        with self.tx():
            s = self._load()
            p = s["providers"][provider]
            p["strikes"] += 1
            wait = max(retry_after or 0, min(3600, 60 * 2 ** (p["strikes"] - 1)))
            p.update(why=kind, blocked_until=max(p["blocked_until"], self.clock() + wait), auth=p["auth"] or kind == "auth")
            self.put("governor", s)
            return wait

    def provider_ok(self, provider: str) -> None:
        with self.tx():
            s = self._load()
            s["providers"][provider].update(blocked_until=0, why="", strikes=0, auth=False)
            self.put("governor", s)

    def available(self, provider: str) -> bool:
        p = self._load()["providers"][provider]
        return not p["auth"] and self.clock() >= p["blocked_until"]

    def report(self) -> dict:
        s = self._load()
        return {"pressure": self.pressure(), "grants": s["grants"],
                "providers": {k: {"requests": sum(u["requests"] for u in p["use"]), "tokens": sum(u["tokens"] for u in p["use"]),
                                  "blocked_until": p["blocked_until"], "auth": p["auth"], "why": p["why"]}
                              for k, p in s["providers"].items()}}


# ---------------------------------------------------------------- how many writers

SWARM = dict(window=20, min_landings=10, cooldown_landings=5, max_writers=6,
             promote=dict(conflict=0.10, reject=0.20, wait=0.5), demote=dict(conflict=0.25, reject=0.40, wait=1.5))


def swarm_metrics(events: list, window: int) -> dict:
    """From landing events: how often work collides, fails, and waits for the lander."""
    seen = [e for e in events if e["kind"] == "landing" and e["status"] not in ("busy", "stale")][-window:]
    n = len(seen)
    share = lambda *names: sum(e["status"] in names for e in seen) / n if n else 0.0
    work = statistics.median([max(0.001, e["seconds"] - e["waited"]) for e in seen]) if n else 1.0
    last_audit = next((e["status"] for e in reversed(events) if e["kind"] == "audit"), None)
    return {"landings": n, "conflict": share("conflict", "retry"), "reject": share("rejected", "poisoned"),
            "wait": statistics.median([e["waited"] for e in seen]) / work if n else 0.0, "escaped": last_audit == "failed"}


def swarm_size(h: Harness, rules: Mapping = SWARM) -> dict:
    """Writers this project may run now. Starts at 1. Climbs one at a time on evidence,
    halves on trouble, returns to 1 when a defect got past the landing gate."""
    events = h.events.read()
    total = sum(e["kind"] == "landing" for e in events)
    with h.tasks.tx():
        now = h.tasks.get("swarm", {"writers": 1, "at": 0})
        m = swarm_metrics(events, rules["window"])
        rows = h.tasks.rows()
        landed = {r["id"] for r in rows if r["state"] == "landed"}
        apart: list = []
        for r in rows:                          # how many tasks could run side by side
            if r["state"] in ("open", "leased") and set(r["depends_on"]) <= landed and not any(
                    overlaps(r["owns"], o["owns"]) for o in apart):
                apart.append(r)
        n, why = now["writers"], "steady"
        up, down = rules["promote"], rules["demote"]
        if m["escaped"]:
            n, why = 1, "the last audit failed: a defect got past the landing gate"
        elif total - now["at"] < rules["cooldown_landings"]:
            why = "waiting for more landings since the last change"
        elif any(m[k] > down[k] for k in ("conflict", "reject", "wait")):
            n, why = max(1, n // 2), "too much " + ", ".join(k for k in ("conflict", "reject", "wait") if m[k] > down[k])
        elif (m["landings"] >= rules["min_landings"] and n < rules["max_writers"] and len(apart) > n
              and all(m[k] <= up[k] for k in ("conflict", "reject", "wait"))):
            n, why = n + 1, "clean landings and independent work waiting"
        if n != now["writers"]:
            h.tasks.put("swarm", {"writers": n, "at": total})
            h.events.append("swarm", writers=n, before=now["writers"], why=why, metrics=m)
    return {"writers": n, "why": why, "independent_tasks": len(apart), **m}


# ---------------------------------------------------------------- fallback between providers

def classify_failure(exit_code: int | None, stderr: str, result: Mapping | None, rules: list) -> str:
    """ok | auth | rate_limit | context | outage | task. Reads only the CLI's own error
    channel, so a worker that writes code about HTTP 429 is not mistaken for one."""
    result = result or {}
    reported = bool(result.get("is_error")) or result.get("status") in ("ERROR", "INVALID") or result.get("type") in (
        "error", "turn.failed")
    if exit_code == 0 and not reported:
        return "ok"
    said = "\n".join(stderr.strip().split("\n")[-20:])
    if reported:
        said += "\n" + str(result.get("result") or result.get("error") or result.get("message") or "")[-2000:]
    return next((r["kind"] for r in rules if re.search(r["match"], said, re.I)), "task")


def next_provider(ladder: Mapping, project: str, current: str | None, gov: Governor, skip: set = frozenset()) -> str | None:
    """The first rung that is allowed to see this project's data and is not blocked."""
    rule = (ladder.get("projects") or {}).get(project) or {}
    order = rule.get("order") or ladder["order"]
    return next((p for p in order if p != current and p not in skip and gov.available(p)), None)


HANDOFF = ".harness-handoff.json"               # in the worktree: the one place every sandbox lets a worker write


def snapshot(repo_tree: Path, name: str, message: str = "", scratch: Iterable[str] = ()) -> str:
    """Commit everything in a worktree, untracked files included, without touching it.
    A worker's notes, tool caches and scratch folders stay out."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        git(repo_tree, "read-tree", "HEAD", env=env)
        git(repo_tree, "add", "-A", env=env)
        new = git(repo_tree, "diff", "--cached", "--name-only", "--diff-filter=A", "-z", "HEAD", env=env).stdout.split("\0")
        for path in (HANDOFF, *(p for p in new if p and _is_cache(p, scratch))):
            git(repo_tree, "update-index", "--force-remove", "--", path, env=env)
        tree = git(repo_tree, "write-tree", env=env).stdout.strip()
    head = git(repo_tree, "rev-parse", "HEAD").stdout.strip()
    if tree == git(repo_tree, "rev-parse", "HEAD^{tree}").stdout.strip():
        return head
    wip = git(repo_tree, "commit-tree", tree, "-p", head, "-m", message or f"wip {name}").stdout.strip()
    git(repo_tree, "update-ref", f"refs/harness/wip/{name}", wip)
    return wip


def add_worktree(h: Harness, task: str, token: int, start: str) -> Path:
    """Every attempt gets its own directory. An old worker that is still alive cannot reach it."""
    path = h.dir / "trees" / f"{task}-{token}"
    path.parent.mkdir(exist_ok=True)
    git(h.repo, "worktree", "add", "-q", "--detach", str(path), start)
    return path


def drop_worktrees(h: Harness, task: str) -> None:
    """Every attempt at this task, and nothing of a task whose name merely starts the same."""
    mine = re.compile(re.escape(task) + r"-\d+").fullmatch
    for p in (h.dir / "trees").glob("*"):
        if mine(p.name):
            git(h.repo, "worktree", "remove", "--force", str(p), check=False)
            shutil.rmtree(p, ignore_errors=True)
    for ref in git(h.repo, "for-each-ref", "--format=%(refname)", f"refs/harness/wip/{h.tag}").stdout.split():
        if mine(ref.rsplit("/", 1)[1]):
            git(h.repo, "update-ref", "-d", ref, check=False)


PACKET_KEYS = {"kind", "schema", "project", "contract", "goal", "spec", "task", "brief", "base", "assertions", "may_change", "must_not_change",
               "submitted", "tries_left", "remaining", "failed_approaches", "notes", "guidance", "unknown_effects", "discoveries",
               "recent", "token", "worktree", "handoff_file", "diff_stat", "diff", "reason"}


def write_packet(h: Harness, task: str, token: int, tree: Path, reason: str = "", max_diff: int = 20_000,
                 notes: Path | None = None) -> tuple:
    """task_packet.yaml: the whole briefing for the next worker. Facts from the store and the
    diff. A transcript has no field to travel in."""
    base = git(tree, "merge-base", h.ref, "HEAD").stdout.strip()
    diff = git(tree, "diff", base).stdout
    p = dict(h.packet(task), token=token, worktree=str(tree), reason=reason,
             handoff_file=str(notes or h.dir / "packets" / f"{task}-{token}.handoff.json"),
             diff_stat=git(tree, "diff", "--stat", base).stdout, diff=redact(diff[:max_diff]) + (
                 f"\n[cut: {len(diff) - max_diff} more characters, see git diff {base[:12]}]" if len(diff) > max_diff else ""))
    require(set(p) <= PACKET_KEYS, "unexpected field in a task packet")
    path = h.dir / "packets" / f"{task}-{token}.yaml"
    atomic_write(path, dump_yaml(p))
    return path, p


def swap(h: Harness, gov: Governor, ladder: Mapping, task: str, token: int, tree: Path, current: str, kind: str,
         retry_after: float | None = None, skip: set = frozenset()) -> dict:
    """Move a task to the next provider in the middle of the work. Order matters:
    block the provider, save the files, fence the old worker, brief the new one."""
    wait = gov.provider_failed(current, kind, retry_after) if kind != "context" else 0
    wip = snapshot(tree, f"{h.tag}/{task}-{token}", scratch=h.contract["scratch"])
    h.submit(task, token, wip)                  # whoever continues, now or tomorrow, starts from here
    if kind == "context" and current not in skip:
        following = current                     # the provider is fine; a fresh session gets the packet
    else:
        following = next_provider(ladder, h.contract["project"], current, gov, skip)
    if following is None:
        h.release(task, token, f"{current}: {kind}, and no other provider is available")
        return {"provider": None, "retry_after": wait, "wip": wip}
    try:
        c = h.handover(task, token, following, f"{current}: {kind}")
    except StaleLease:
        raise
    except HarnessError as exc:                 # handed over too often: a person has it now
        return {"provider": None, "retry_after": 0, "wip": wip, "why": str(exc)}
    fresh = add_worktree(h, task, c.token, wip)
    path, _ = write_packet(h, task, c.token, fresh, f"{current} stopped: {kind}", notes=fresh / HANDOFF)
    return {"provider": following, "token": c.token, "worktree": str(fresh), "packet": str(path), "wip": wip}


# ---------------------------------------------------------------- one worker run

PROMPT = """You are one attempt at one task. The harness decides what counts as done; you do not.

Work only in the current directory. Change only the paths under may_change. Never touch must_not_change.
brief says what this task is. spec, when present, is the approved design: build that, not a variation of it.
Make every assertion true. Do not repeat anything under failed_approaches.
Anything under guidance is a person's decision about this task. Follow it; the newest one is last.
Anything listed under unknown_effects may already have happened: never do it again, report it instead.
You do not need Git. When you finish, the harness commits every change in this directory, so delete what should not ship.
If you are blocked or the task contradicts itself, stop and say so in the handoff file.

Before you finish, write JSON to handoff_file with any of these keys:
failed_approaches: ["what you tried and why it failed"], open_risks: ["..."], next: "one next step",
discoveries: [{"text": "a fact other tasks need", "scope": ["path/"], "evidence": "file:line or commit"}]

Task packet:
"""


def briefing(h: Harness, packet: str) -> str:
    """Fixed instructions, then what the optimizer has learned, then the task."""
    t = tuned(h)
    rules = [t.get("prompts", {}).get("worker_rules", ""), *(f"{k}: {v}" for part in ("skills", "lint")
                                                             for k, v in sorted(t.get(part, {}).items()))]
    head, tail = PROMPT.rsplit("Task packet:", 1)
    return head + "".join(f"- {r}\n" for r in rules if r) + "\nTask packet:" + tail + packet


def with_checks(h: Harness, rung: Mapping) -> dict:
    """Fill {checks} with one permission rule per approved check, so a worker can run
    exactly what the gate will run. A command a rule could misread is left out."""
    rules = [f"Bash({' '.join(a['cmd'])})" for a in h.contract["assertions"] if a.get("cmd")]
    text = ",".join(r for r in rules if not re.search(r"[*,()]", r[5:-1]))
    return dict(rung, run=[x.replace(",{checks}", "," + text if text else "").replace("{checks}", text) for x in rung["run"]])


def run_cli(rung: Mapping, tree: Path, extra: Mapping, beat: Callable[[], bool], every: float = 30) -> dict:
    """Run one headless CLI session. beat() keeps the lease alive; False stops the worker."""
    text = Path(extra["HARNESS_PROMPT"]).read_text(encoding="utf-8")
    fill = lambda s: text if s == "{prompt}" else s.replace("{worktree}", str(tree)).replace("{prompt_file}", extra["HARNESS_PROMPT"])
    clean = {k: v for k, v in gate_env(Path(tempfile.gettempdir())).items() if not re.match(r"CLAUDECODE$|CLAUDE_CODE_", k)}
    env = {**clean, **{k: os.environ[k] for k in rung.get("env", []) if k in os.environ}, **extra}
    for k in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX", "PYTEST_ADDOPTS", "COVERAGE_FILE"):
        env.pop(k, None)
    out, err = tempfile.TemporaryFile("w+"), tempfile.TemporaryFile("w+")
    with out, err, open(extra["HARNESS_PROMPT"]) as stdin:
        try:
            p = subprocess.Popen([fill(x) for x in rung["run"]], cwd=tree, env=env, stdout=out, stderr=err, start_new_session=True,
                                 stdin=stdin if rung.get("prompt", "stdin") == "stdin" else subprocess.DEVNULL)
        except OSError as exc:
            return dict(code=127, stdout="", stderr=f"cannot start: {exc}", lost=False)
        deadline, lost = time.monotonic() + rung.get("max_minutes", 45) * 60, False
        while True:
            try:
                code = p.wait(min(every, max(0.05, deadline - time.monotonic())))
                break
            except subprocess.TimeoutExpired:
                lost = not beat()
                if lost or time.monotonic() >= deadline:
                    code = None
                    break
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(p.pid, signal.SIGKILL)    # also ends helpers the CLI left running
        p.wait()
        out.seek(0), err.seek(0)
        return dict(code=code, stdout=out.read(), stderr=err.read()[-20_000:], lost=lost)


def read_result(stdout: str) -> dict:
    """The final JSON object of a headless run: a single document or the last JSON line."""
    for text in (stdout, *reversed(stdout.strip().split("\n")[-50:])):
        with contextlib.suppress(ValueError):
            data = json.loads(text)
            if isinstance(data, dict):
                return data
    return {}


def usage(result: Mapping) -> tuple:
    """(cost in USD, new tokens). New means input the model had not read before, plus output. Every CLI reports
    this differently, and a session re-reads its own past at each step, so totals can be ten times too high.
    Missing numbers are zero, so set ceilings for CLIs that do not report."""
    u = result.get("usage")
    u = {k: v for k, v in u.items() if type(v) is int} if isinstance(u, Mapping) else {}
    n = lambda *keys: sum(u.get(k, 0) for k in keys)
    if "input_tokens" in u or "output_tokens" in u:
        tokens = (max(0, n("input_tokens") - n("cached_input_tokens"))          # Codex counts re-read text as input
                  + n("cache_creation_input_tokens", "output_tokens", "thinking_tokens"))
    else:
        tokens = max(0, n("total_tokens") - n("cache_read_input_tokens"))
    cost = result.get("total_cost_usd") or 0
    return (max(0.0, float(cost)) if type(cost) in (int, float) else 0.0), tokens


def admit_writer(h: Harness, gov: Governor, provider: str | None, rung: Mapping, pid: int | None) -> dict:
    """The project's own writer limit first, then the machine. {"grants": [...]} or {"why": ...}"""
    project = h.contract["project"]
    active = sum(r["state"] == "leased" for r in h.tasks.rows())
    size = swarm_size(h, {**SWARM, **(gov.cfg.get("swarm") or {}), **tuned(h).get("swarm", {})})
    if active >= size["writers"]:
        return {"why": f"{active} of {size['writers']} writers are busy ({size['why']})", "retry_after": 30}
    return admit_machine(gov, project, provider, rung, pid)


def admit_machine(gov: Governor, project: str, provider: str | None, rung: Mapping, pid: int | None) -> dict:
    slot = gov.admit(project, "writer", provider, rung.get("expect_tokens", 0), pid)
    if not slot["admitted"]:
        return slot
    if not rung.get("needs"):                   # e.g. mlx: also occupies the local model
        return {"grants": [slot["grant"]]}
    extra = gov.admit(project, rung["needs"], pid=pid)
    if extra["admitted"]:
        return {"grants": [slot["grant"], extra["grant"]]}
    gov.release(slot["grant"], 0, 0)
    return extra


def work(h: Harness, gov: Governor, ladder: Mapping, provider: str | None = None, task: str | None = None,
         every: float = 30) -> dict:
    """One task from claim to verdict, falling back between CLIs on the way."""
    project, pid = h.contract["project"], os.getpid()
    provider = provider or next_provider(ladder, project, None, gov)
    if provider is None:
        return {"status": "waiting", "why": "no provider is available"}
    require(provider in ladder["providers"], f"unknown provider {provider}")
    slot = admit_writer(h, gov, provider, ladder["providers"][provider], pid)
    if "grants" not in slot:
        return {"status": "waiting", **slot}
    grants, tried = slot["grants"], set()

    def give_back(tokens=None, requests=None):
        while grants:
            gov.release(grants.pop(0), tokens, requests)

    def finish(token):
        """Land the submitted commit. If only the queue was in the way, the next run lands it without a model."""
        tip = h.tasks.row(c.task)["tip"]
        out = land(h, gov, c.task, token)
        h.tasks.put(f"ready:{c.task}", tip if out["status"] in ("busy", "retry") else "")
        if out["status"] == "landed":
            drop_worktrees(h, c.task)
        elif h.tasks.row(c.task)["state"] == "leased":
            h.release(c.task, token, out["detail"])     # the next run starts from the submitted commit
        return {**out, "task": c.task, "provider": provider}
    try:
        c = h.claim(provider, task=task)
        if c is None:
            return {"status": "idle", "why": "no task is ready"}
        token = c.token
        row = h.tasks.row(c.task)
        if row["tip"] and h.tasks.get(f"ready:{c.task}") == row["tip"]:
            give_back(0, 0)
            return finish(token)
        tree = add_worktree(h, c.task, token, row["tip"] or h.head())
        packet, _ = write_packet(h, c.task, token, tree, notes=tree / HANDOFF)
        while True:
            rung = with_checks(h, ladder["providers"][provider])
            prompt = h.dir / "packets" / f"{c.task}-{token}.prompt.txt"
            atomic_write(prompt, briefing(h, Path(packet).read_text(encoding="utf-8")))
            notes = tree / HANDOFF
            run = run_cli(rung, tree, {"HARNESS_PROMPT": str(prompt), "HARNESS_HANDOFF": str(notes)},
                          lambda: h.heartbeat(c.task, token), every)
            if run["lost"]:
                return {"status": "stale", "task": c.task}
            result = read_result(run["stdout"])
            cost, tokens = usage(result)
            h.events.append("session", task=c.task, token=token, provider=provider, code=run["code"],
                            usage={k: v for k, v in (result.get("usage") or {}).items() if type(v) is int} if isinstance(
                                result.get("usage"), dict) else {}, blob=h._store("blobs", redact(run["stdout"]) or "(empty)"))
            verdict = classify_failure(run["code"], run["stderr"], result, ladder["failures"])  # a timeout counts as "task"
            act = h.step(c.task, token, f"session:{provider}", run["stderr"][-3000:] or str(result.get("result", ""))[-3000:],
                         verdict != "ok", cost, tokens)
            if act is Act.ESCALATE:
                return {"status": "escalated", "task": c.task, "why": h.tasks.row(c.task)["reason"]}
            if verdict in ("ok", "task"):
                break
            give_back(tokens)
            out = swap(h, gov, ladder, c.task, token, tree, provider, verdict, _retry_after(run["stderr"]), tried)
            tried.add(provider)                 # a second full context, or any other failure, moves on
            if out["provider"] is None:
                waits = h.tasks.row(c.task)["state"] == "escalated"
                return {"status": "escalated" if waits else "parked", "task": c.task, **out}
            provider, token, tree, packet = out["provider"], out["token"], Path(out["worktree"]), out["packet"]
            slot = admit_machine(gov, project, provider, ladder["providers"][provider], pid)
            if "grants" not in slot:
                h.release(c.task, token, slot["why"])
                return {"status": "waiting", "task": c.task, **slot}
            grants.extend(slot["grants"])
        if verdict == "ok":
            gov.provider_ok(provider)
        give_back(tokens)
        # The harness commits, not the worker: Codex, for one, may not write to .git at all.
        tip = snapshot(tree, f"{h.tag}/{c.task}-{token}", f"{c.task} by {provider}", h.contract["scratch"])
        h.submit(c.task, token, tip, _read_notes(notes))
        why = ""
        if git(tree, "merge-base", h.ref, tip).stdout.strip() == tip:
            why = "no change"
            h.fail(c.task, token, f"{provider}: the session ended without changing anything")
        elif verdict != "ok" and tip != git(tree, "rev-parse", "HEAD").stdout.strip():
            why = f"{provider} stopped before it was finished; the next attempt starts from its files"
            h.fail(c.task, token, why)
        return {"status": "rejected", "task": c.task, "detail": why} if why else finish(token)
    except StaleLease as exc:
        return {"status": "stale", "why": str(exc)}
    finally:
        give_back()


def _retry_after(text: str) -> float | None:
    m = re.search(r"retry[- ]after[\"':=\s]+(\d+)", text, re.I)
    return float(m[1]) if m else None


def _read_notes(path: Path) -> dict:
    """Notes come from a model. Keep what fits the schema; never let bad notes block a landing."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        good = {k: [str(x)[:600] for x in data[k]][:10] for k in ("failed_approaches", "open_risks") if isinstance(data.get(k), list)}
        if isinstance(data.get("next"), str):
            good["next"] = data["next"][:600]
        good["discoveries"] = [d for d in data.get("discoveries", [])[:8] if isinstance(d, dict) and all(
            (isinstance(d.get("text"), str) and d["text"], isinstance(d.get("evidence"), str) and d["evidence"],
             isinstance(d.get("scope"), list) and d["scope"]))]
        for d in list(good["discoveries"]):
            try:
                overlaps(d["scope"], ["."])
            except HarnessError:
                good["discoveries"].remove(d)
        return good
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def gated(h: Harness, gov: Governor, run: Callable, lease: tuple = (), patience: float = 900) -> dict:
    """Every gate runs in the machine's build slot, so it never meets local inference."""
    give_up = time.monotonic() + patience
    while True:
        slot = gov.admit(h.contract["project"], "build", pid=os.getpid())
        if slot["admitted"]:
            break
        if time.monotonic() >= give_up or (lease and not h.heartbeat(*lease)):
            return {"status": "busy", "detail": slot["why"]}
        time.sleep(min(2.0, slot["retry_after"]))
    try:
        out = run()
        return out if isinstance(out, dict) else out._asdict()
    finally:
        gov.release(slot["grant"])


def land(h: Harness, gov: Governor, task: str, token: int, tip: str | None = None, patience: float = 900) -> dict:
    def run():
        for _ in range(5):                      # the target moved: same commit, no model involved
            out = h.land(task, token, tip)
            if out.status != "retry":
                break
        return out
    return gated(h, gov, run, (task, token), patience)


# ---------------------------------------------------------------- people

def escalation_packet(h: Harness, eid: str) -> dict:
    """What a person needs to decide. The choices and amounts come from here, not from the client."""
    e = next((x for x in h.events.read() if x["kind"] == "escalate" and x["id"] == eid), None)
    require(e, f"unknown escalation {eid}")
    row, b, led = h.tasks.row(e["task"]), h.breaker(e["task"]), h.contract["limits"]
    cap = led.get("max_cost", 200.0)
    options = {"A": {"label": "Resume, same budget", "grant": {}},
               "B": {"label": f"Resume with 25% more budget (+${cap * 0.25:g})",
                     "grant": {"cost": cap * 0.25, "tokens": led.get("max_tokens", 50_000_000) // 4,
                               "seconds": led.get("max_seconds", 28800) * 0.25, "steps": led.get("max_steps", 2000) // 4}},
               "C": {"label": "Keep it stopped", "grant": None}}
    left, failed = b.remaining(), h.tasks.get(f"failed:{e['task']}", [])
    text = [f"{h.contract['project']} / {e['task']} needs you ({eid})", "", e["reason"], "",
            f"Tried: {failed[-1][:200]}" if failed else "No failed approach recorded.",
            f"Spent ${b.cost:.2f} and {b.active_seconds / 60:.0f} min. Left: ${left['cost']:.2f}, {left['seconds'] / 60:.0f} min.",
            "Other tasks keep running.", "", *(f"{k}: {v['label']}" for k, v in options.items()), "",
            f"Reply: {eid} <letter> <code from your authenticator>"]
    return {"kind": "escalation_packet", "schema": SCHEMA, "id": eid, "project": h.contract["project"], "task": e["task"],
            "open": row["state"] in ("escalated", "poisoned") and not h.tasks.get(f"answered:{eid}"), "raised_at": e["ts"],
            "reason": e["reason"], "state": row["state"], "last_commit": row["tip"], "failed_approaches": failed[-3:],
            "spent": {"cost": b.cost, "tokens": b.tokens, "active_seconds": round(b.active_seconds)}, "remaining": left,
            "unknown_effects": h.spend.unknown_effects(e["task"]), "options": options,
            "telegram": {"text": "\n".join(text)[:4096], "reply_format": f"{eid} <A|B|C> <6 digits>"}}


def inbox(h: Harness) -> list:
    h.ask_about_dead_tasks()
    ids = [e["id"] for e in h.events.read() if e["kind"] == "escalate"]
    return [p for p in (escalation_packet(h, i) for i in ids) if p["open"]]


def totp(secret: str, counter: int) -> str:
    """RFC 6238, SHA-1, 6 digits, 30 seconds: what every authenticator app shows."""
    mac = hmac.new(base64.b32decode(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    at = mac[-1] & 15
    return f"{(struct.unpack('>I', mac[at:at + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def check_code(gov: Governor, secret: str, code: str) -> None:
    """Each code works once, and five wrong ones lock approvals for 15 minutes.
    A cockpit can carry an answer but cannot make one up."""
    now = gov.clock()
    with gov.tx():
        s = gov.get("totp", {"used": 0, "wrong": []})
        s["wrong"] = [t for t in s["wrong"] if t > now - 900]
        locked = len(s["wrong"]) >= 5
        step = int(now // 30)
        hit = next((c for c in (step, step - 1, step + 1) if c > s["used"] and hmac.compare_digest(totp(secret, c), str(code))), None)
        if hit:
            s["used"] = hit
        elif not locked:
            s["wrong"].append(now)
        gov.put("totp", s)
    require(not locked, "too many wrong codes; approvals are locked for 15 minutes")
    require(hit, "wrong or used code")


def answer(h: Harness, gov: Governor, eid: str, choice: str, code: str) -> dict:
    """Apply a person's decision. Only the listed choices exist."""
    key = home() / "approver.key"
    require(key.is_file(), "no approver key; run: harness approver-setup")
    p = escalation_packet(h, eid)
    require(p["open"], f"{eid} is already closed")
    require(choice in p["options"], f"choose one of {sorted(p['options'])}")
    check_code(gov, key.read_text().strip(), code)
    grant = p["options"][choice]["grant"]
    h.tasks.put(f"answered:{eid}", choice)
    h.events.append("answer", id=eid, choice=choice)
    if grant is None:
        return {"id": eid, "choice": choice, "state": p["state"]}
    h.resume(p["task"], "approver", **grant)
    return {"id": eid, "choice": choice, "state": "open"}


# ---------------------------------------------------------------- opening things

def tuned(h: Harness) -> dict:
    """The optimizer's configuration this run started with. Frozen in the contract at init."""
    return h.contract.get("tuned") or {}


def adopt_tuning(contract: dict) -> dict:
    """Give a new run the active (or canary) configuration. The contract's own limits win,
    and nothing here can touch a budget: the optimizer has no field for one."""
    from harness_opt import Archive
    root = home() / "optimizer"
    if not (root / "active.json").is_file():
        return contract
    run, config = Archive(root).pick(f"{contract.get('project')}:{canonical(contract.get('goal'))}")
    return dict(contract, limits={**config["limits"], **(contract.get("limits") or {})}, harness_run=run,
                tuned={k: config[k] for k in ("context", "swarm", "prompts", "skills", "lint")})


def _config(name: str) -> dict:
    for d in (home(), Path(__file__).resolve().parent / "config"):
        if (d / name).is_file():
            return load_yaml((d / name).read_text(encoding="utf-8"))
    raise HarnessError(f"{name} not found in {home()}")


def open_governor() -> Governor:
    home().mkdir(parents=True, exist_ok=True, mode=0o700)
    return Governor(home() / "governor.db", _config("global_governor.yaml"))


def validate_ladder(ladder: Mapping, gov: Governor) -> dict:
    require(ladder.get("schema") == SCHEMA, "unsupported ladder schema")
    known = set(ladder["providers"])
    require(known <= set(gov.cfg["providers"]), f"no quota configured for {sorted(known - set(gov.cfg['providers']))}")
    orders = [ladder["order"], *((r or {}).get("order") or [] for r in (ladder.get("projects") or {}).values())]
    require(all(set(o) <= known for o in orders), "the ladder names an unknown provider")
    require(all(isinstance(p.get("run"), list) and p["run"] for p in ladder["providers"].values()), "every provider needs a run command")
    for name, p in ladder["providers"].items():
        q = gov.cfg["providers"][name]
        require(p.get("expect_tokens", 0) <= q["max_tokens"] * (1 - q.get("reserve_share", 0)),
                f"{name}: expect_tokens is larger than the whole quota, so it could never start")
    require({r["kind"] for r in ladder["failures"]} <= {"auth", "rate_limit", "context", "outage"}, "unknown failure kind")
    return dict(ladder)


def projects() -> dict:
    p = home() / "projects.json"
    return json.loads(p.read_text()) if p.is_file() else {}


def open_project(name: str) -> Harness:
    known = projects()
    require(name in known, f"unknown project {name}; known: {sorted(known)}")
    return Harness(known[name]["state"], known[name]["repo"])


def doctor(project: str | None = None) -> dict:
    """What this machine really has. Run it on the Mac itself, before anything else."""
    def attempt(call):
        try:
            return call()
        except Exception as exc:
            return f"PROBLEM: {type(exc).__name__}: {exc}"

    def wal():
        with tempfile.TemporaryDirectory(dir=home()) as d:
            s = Store(Path(d) / "x.db")
            mode = s.db.execute("PRAGMA journal_mode").fetchone()[0]
            s.close()
            return "ok" if mode == "wal" else f"PROBLEM: journal mode is {mode}; keep state on a local disk"

    home().mkdir(parents=True, exist_ok=True)
    out = {"python": sys.version.split()[0], "platform": sys.platform,
           "git": attempt(lambda: git(".", "--version").stdout.strip()), "sqlite_wal": attempt(wal),
           "event_log": attempt(lambda: "ok" if EventLog(Path(tempfile.mkdtemp()) / "e").append("probe") == 1 else "PROBLEM"),
           "memory_pressure": PRESSURE.get(_read_pressure(), "PROBLEM: cannot read it; the governor relies on RAM accounting alone"),
           "config": attempt(lambda: "ok" if validate_ladder(_config("fallback_ladder.yaml"), open_governor()) else ""),
           "approver": "ok" if (home() / "approver.key").is_file() else "PROBLEM: run harness approver-setup",
           "clis": {n: shutil.which(p["run"][0]) or "not found" for n, p in _config("fallback_ladder.yaml")["providers"].items()}}
    if project:
        h = open_project(project)
        out["project"] = {"target_free": attempt(lambda: h._target_free() or "ok"),
                          "commands": {a["id"]: shutil.which(a["cmd"][0]) or f"PROBLEM: {a['cmd'][0]} not found"
                                       for a in h.contract["assertions"] if a.get("cmd")}}
        h.close()
    out["ok"] = "PROBLEM" not in canonical(out)
    return out


# ---------------------------------------------------------------- operations shared by CLI and MCP

S, N, O = {"type": "string"}, {"type": "integer"}, {"type": "object"}
TASK = {"task": S, "token": N}
OPS: dict = {
    # name: (who may call it over MCP, description, properties, required)
    "status": ("both", "Tasks, spend, blocked work and whether the contract is complete", {}, []),
    "packet": ("both", "The briefing for one task", {"task": S}, ["task"]),
    "claim": ("cockpit", "Lease the next ready task and create its worktree. worker is the provider that will run it",
              {"worker": S, "task": S}, ["worker"]),
    "heartbeat": ("worker", "Keep the lease. False means stop: the task has a new owner", TASK, ["task", "token"]),
    "step": ("worker", "Report one tool call. Obey the answer: CONTINUE, NUDGE, RESET, ROLLBACK or ESCALATE",
             {**TASK, "action": {}, "observation": {}, "is_error": {"type": "boolean"}, "cost": {"type": "number"}, "tokens": N},
             ["task", "token", "action", "observation"]),
    "reserve": ("worker", "Ask before a paid call or an external effect. Go ahead only on status new",
                {**TASK, "key": S, "payload": {}, "cost": {"type": "number"}, "tokens": N, "kind": {"type": "string", "enum": ["call", "effect"]}},
                ["task", "token", "key", "payload"]),
    "settle": ("worker", "Record what a reserved call really cost, with the provider's receipt",
               {"key": S, "payload": {}, "cost": {"type": "number"}, "tokens": N, "receipt": S}, ["key", "payload", "cost", "tokens", "receipt"]),
    "submit": ("worker", "Freeze a commit for landing, with structured notes. Transcripts are refused",
               {**TASK, "tip": S, "handoff": O}, ["task", "token", "tip"]),
    "verify": ("worker", "Dry run of the landing gate", TASK, ["task", "token"]),
    "land": ("cockpit", "Merge, test and publish the submitted commit", TASK, ["task", "token"]),
    "baseline": ("cockpit", "Which checks already hold before any work. Run it once, right after init", {}, []),
    "audit": ("cockpit", "Re-prove the whole contract at the current head", {}, []),
    "escalate": ("both", "Stop the task and ask a person", {**TASK, "reason": S}, ["task", "token", "reason"]),
    "release": ("cockpit", "Hand a task back unharmed", {**TASK, "reason": S}, ["task", "token", "reason"]),
    "inbox": ("cockpit", "Open questions, each with ready-to-send Telegram text", {}, []),
    "answer": ("cockpit", "Pass on a person's reply word for word. Needs the code from their authenticator",
               {"id": S, "choice": S, "code": S}, ["id", "choice", "code"]),
    "work": ("cockpit", "Run one worker from claim to verdict, with provider fallback", {"provider": S, "task": S}, []),
    "recover": ("cockpit", "After a crash or reboot: finish or release interrupted landings", {}, []),
}


def call(h: Harness, name: str, a: Mapping):
    """Every client request ends here. Clients keep nothing between calls."""
    who, _, props, needed = OPS[name]
    require(set(a) <= set(props) and set(needed) <= set(a), f"{name} takes {sorted(props)}, needs {needed}")
    ids = (a["task"], a["token"]) if "token" in props else ()
    if name == "status":
        return h.status()
    if name == "packet":
        return h.packet(a["task"])
    if name == "step":
        return {"act": h.step(*ids, a["action"], a["observation"], a.get("is_error", False), a.get("cost", 0.0), a.get("tokens", 0)).name}
    if name == "reserve":
        return h.reserve(*ids, a["key"], a["payload"], a.get("cost", 0.0), a.get("tokens", 0), a.get("kind", "call"))._asdict()
    if name == "settle":
        return {"act": h.settle(a["key"], a["payload"], a["cost"], a["tokens"], a["receipt"]).name}
    if name == "submit":
        return {"commit": h.submit(*ids, a["tip"], a.get("handoff"))}
    if name == "inbox":
        return {"open": inbox(h)}
    if name == "recover":
        return h.recover()
    gov = open_governor()

    def free(task):
        for g in h.tasks.get(f"grants:{task}", []):
            gov.release(g)
        h.tasks.put(f"grants:{task}", [])
    try:
        if name == "claim":
            rung = _config("fallback_ladder.yaml")["providers"].get(a["worker"], {})
            slot = admit_writer(h, gov, a["worker"], rung, None)
            c = h.claim(a["worker"], task=a.get("task")) if "grants" in slot else None
            if c is None:
                for g in slot.get("grants", []):
                    gov.release(g, 0, 0)
                return {"task": None, "why": slot.get("why", "no task is ready"), "retry_after": slot.get("retry_after", 30)}
            h.tasks.put(f"grants:{c.task}", slot["grants"])
            tree = add_worktree(h, c.task, c.token, h.tasks.row(c.task)["tip"] or h.head())
            return {"task": c.task, "token": c.token, "worktree": str(tree), "packet": str(write_packet(h, c.task, c.token, tree)[0])}
        if name == "heartbeat":
            return {"alive": h.heartbeat(*ids) and all([gov.renew(g) for g in h.tasks.get(f"grants:{a['task']}", [])])}
        if name == "escalate":
            e = h.escalate(*ids, a["reason"])
            free(a["task"])
            return escalation_packet(h, e["id"])
        if name == "release":
            h.release(*ids, a["reason"])
            free(a["task"])
            return {"released": a["task"]}
        if name == "verify":
            return gated(h, gov, lambda: h.verify(*ids), ids)
        if name == "audit":
            return gated(h, gov, h.audit)
        if name == "baseline":
            return gated(h, gov, h.baseline)
        if name == "answer":
            return answer(h, gov, a["id"], a["choice"].upper(), a["code"])
        if name == "land":
            h.tasks.live(*ids) if h.tasks.row(a["task"])["state"] != "publishing" else None
            free(a["task"])                     # the model is done; the gate needs the memory
            out = land(h, gov, *ids)
            if out["status"] == "landed":
                drop_worktrees(h, a["task"])
            return out
        return work(h, gov, validate_ladder(_config("fallback_ladder.yaml"), gov), a.get("provider"), a.get("task"))
    finally:
        gov.close()


# ---------------------------------------------------------------- MCP over stdio

MODERN, LEGACY = "2026-07-28", ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
INFO = {"name": "harness", "version": "2.0"}


def mcp_reply(h: Harness, role: str, msg: Mapping) -> dict | None:
    """One JSON-RPC message in, one out. Speaks the stateless 2026-07-28 protocol and
    still answers the initialize handshake that older clients open with."""
    if "id" not in msg:
        return None                             # notifications need no answer
    method, params = msg.get("method"), msg.get("params") or {}
    reply = lambda **kw: {"jsonrpc": "2.0", "id": msg["id"], **kw}
    done = lambda **kw: reply(result={"resultType": "complete", "_meta": {"io.modelcontextprotocol/serverInfo": INFO}, **kw})
    asked = (params.get("_meta") or {}).get(VERSION_KEY)
    if asked and asked != MODERN and asked not in LEGACY:
        return reply(error={"code": -32022, "message": "Unsupported protocol version",
                            "data": {"supported": [MODERN, *LEGACY], "requested": asked}})
    allowed = {n: o for n, o in OPS.items() if o[0] in (role, "both")}
    if method == "server/discover":
        return done(supportedVersions=[MODERN, *LEGACY], capabilities={"tools": {}}, ttlMs=3_600_000, cacheScope="private",
                    instructions="The harness holds all state. Never report work as finished unless status says complete.")
    if method == "initialize":
        want = params.get("protocolVersion")
        return done(protocolVersion=want if want in LEGACY else LEGACY[0], capabilities={"tools": {}}, serverInfo=INFO)
    if method == "ping":
        return done()
    if method == "tools/list":
        return done(ttlMs=3_600_000, cacheScope="private", tools=[
            {"name": n, "description": d, "inputSchema": {"type": "object", "properties": p, "required": r, "additionalProperties": False}}
            for n, (_, d, p, r) in sorted(allowed.items())])
    if method == "tools/call":
        name = params.get("name")
        if name not in allowed:
            return reply(error={"code": -32602, "message": f"unknown tool for role {role}: {name}"})
        try:
            data, bad = call(h, name, params.get("arguments") or {}), False
        except (HarnessError, KeyError, TypeError, ValueError) as exc:
            data, bad = {"error": type(exc).__name__, "message": str(exc)}, True
        return done(content=[{"type": "text", "text": canonical(data)}], structuredContent=data, isError=bad)
    return reply(error={"code": -32601, "message": f"method not found: {method}"})


def mcp_serve(h: Harness, role: str, source=sys.stdin, sink=sys.stdout) -> None:
    require(role in ("worker", "cockpit"), "role must be worker or cockpit")
    for line in source:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
            out = mcp_reply(h, role, msg) if isinstance(msg, dict) else None
        except ValueError:
            out = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        if out is not None:
            sink.write(canonical(out) + "\n")
            sink.flush()


# ---------------------------------------------------------------- command line

def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(prog="harness", description="Local control plane for coding agents")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init", help="freeze a contract and register the project")
    p.add_argument("--state", required=True), p.add_argument("--repo", required=True)
    p.add_argument("--contract", required=True), p.add_argument("--approver", required=True)
    p.add_argument("--name", help="what --project will call this run; several runs may share one project and its quota")
    p = sub.add_parser("doctor", help="check this machine")
    p.add_argument("--project")
    sub.add_parser("governor", help="slots, RAM and quotas in use")
    sub.add_parser("approver-setup", help="create the key for your authenticator app")
    p = sub.add_parser("provider-ok", help="unblock a provider after signing in again")
    p.add_argument("provider")
    p = sub.add_parser("resume", help="for a person at this keyboard")
    p.add_argument("--project", required=True), p.add_argument("--task", required=True), p.add_argument("--approver", required=True)
    p.add_argument("--note", default=""), p.add_argument("--code", default="", help="needed once approver-setup has run")
    p.add_argument("--cost", type=float, default=0), p.add_argument("--tokens", type=int, default=0)
    p.add_argument("--seconds", type=float, default=0), p.add_argument("--steps", type=int, default=0)
    p = sub.add_parser("mcp", help="serve one project over stdio")
    p.add_argument("--project", required=True), p.add_argument("--role", choices=("worker", "cockpit"), required=True)
    for name, (_, text, props, needed) in OPS.items():
        p = sub.add_parser(name, help=text)
        p.add_argument("--project", required=True)
        for k, t in props.items():
            kind = {"integer": int, "number": float}.get(t.get("type"), str if t.get("type") == "string" else json.loads)
            if t.get("type") == "boolean":
                p.add_argument("--" + k.replace("_", "-"), action="store_true", default=None)
            else:
                p.add_argument("--" + k.replace("_", "-"), type=kind, required=k in needed)
    a = vars(ap.parse_args(argv))
    cmd, name = a.pop("cmd"), a.pop("project", None)
    try:
        if cmd == "init":
            text = Path(a["contract"]).read_text(encoding="utf-8")
            c = json.loads(text) if a["contract"].endswith(".json") else load_yaml(text)
            known = projects()
            key = a["name"] or c.get("project")
            old = known.get(key)
            require(c.get("project") in _config("global_governor.yaml")["projects"],
                    f"{c.get('project')} is not listed under projects in global_governor.yaml")
            require(not old or not (Path(old["state"]) / "tasks.db").exists(), f"already registered: {old}")
            Harness.init(a["state"], a["repo"], adopt_tuning(c), a["approver"]).close()
            known[key] = {"state": str(Path(a["state"]).resolve()), "repo": str(Path(a["repo"]).resolve())}
            atomic_write(home() / "projects.json", json.dumps(known, indent=1))
            out = {"name": key, "project": c["project"], **known[key]}
        elif cmd == "doctor":
            out = doctor(name)
        elif cmd in ("governor", "provider-ok"):
            gov = open_governor()
            if cmd == "provider-ok":
                gov.provider_ok(a["provider"])
            out = gov.report()
        elif cmd == "approver-setup":
            key = home() / "approver.key"
            require(not key.exists(), f"{key} exists; delete it yourself to replace it")
            secret = base64.b32encode(secrets.token_bytes(20)).decode()
            atomic_write(key, secret + "\n")
            os.chmod(key, 0o600)
            out = {"KEEP_PRIVATE": "Whoever sees the next line can approve for you. Do not paste, share or screenshot it.",
                   "add_to_authenticator": f"otpauth://totp/harness?secret={secret}&issuer=harness",
                   "if_exposed": f"rm {key}, run this again, and delete the old entry in your authenticator"}
        else:
            h = open_project(name)
            try:
                if cmd == "mcp":
                    mcp_serve(h, a["role"])
                    return 0
                if cmd == "resume":
                    key = home() / "approver.key"
                    if key.is_file():           # a client with a shell must not be able to approve itself
                        gov = open_governor()
                        check_code(gov, key.read_text().strip(), a["code"])
                        gov.close()
                    h.resume(a["task"], a["approver"], a["note"], cost=a["cost"], tokens=a["tokens"],
                             seconds=a["seconds"], steps=a["steps"])
                    out = {"task": a["task"], "state": "open"}
                else:
                    out = call(h, cmd, {k: v for k, v in a.items() if v is not None})
            finally:
                h.close()
    except (HarnessError, OSError, KeyError, TypeError, ValueError) as exc:
        print(json.dumps({"error": type(exc).__name__, "message": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(out, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
