"""harness_core v2: a local control plane for long-running coding agents.

Standard library only. Python 3.9+, Git 2.34+, macOS or Linux.

One project = one state directory + one Git target branch. Everything that must
survive a crash lives in tasks.db (SQLite, WAL). events.jsonl is the append-only
trace. ledger.json and checkpoint.json are exports for people and for handoffs.

The rules this file enforces:
  * The model proposes. Only the harness records passes, moves the branch,
    spends budget or closes a run.
  * A worker may act only while its lease is live: right token, not expired.
  * A candidate is tested as the exact commit that lands, in a disposable clone.
  * Nothing gets stuck. Every state has a way out through the public API.

This is not a sandbox. Gates execute code the workers wrote. Put that behind a
separate OS user, container or VM if the code is not trusted.
"""
from __future__ import annotations

import contextlib
import copy
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import Counter, deque
from dataclasses import asdict, dataclass, field, fields, replace
from enum import Enum
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Mapping, NamedTuple, Protocol, Sequence

SCHEMA = 2


# ---------------------------------------------------------------- basics

class HarnessError(RuntimeError, ValueError):
    """The operation was refused. Nothing was changed."""


class StaleLease(HarnessError):
    """The caller no longer owns the task. Discard its work."""


class ContractChanged(HarnessError):
    """The approved definition of done differs from the one on hand."""


class LanderBusy(HarnessError):
    """Another process holds the landing lock."""


def require(condition, message, error=HarnessError):
    """Every safety check goes through here, so one audit can switch each off."""
    if not condition:
        raise error(message)


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def idempotency_key(*parts) -> str:
    """Same logical action, same key: on any provider, after any restart.
    Never include a worker, token or timestamp in the parts."""
    return digest(list(parts))[:32]


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _number(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _fsync(fd: int) -> None:
    if hasattr(fcntl, "F_FULLFSYNC"):          # macOS: plain fsync can stop at the drive cache
        with contextlib.suppress(OSError):
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            return
    os.fsync(fd)


def atomic_write(path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            _fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _expect(data, kind: str) -> dict:
    require(isinstance(data, Mapping) and data.get("kind") == kind, f"not a {kind} record")
    require(data.get("schema") == SCHEMA, f"unsupported {kind} schema {data.get('schema')!r}")
    return copy.deepcopy(dict(data))


@contextlib.contextmanager
def file_lock(path, timeout: float):
    """Exclusive between processes. The kernel releases it if the holder dies."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        give_up = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, PermissionError):
                require(time.monotonic() < give_up, f"lock is held: {path}", LanderBusy)
                time.sleep(0.02)
        yield
    finally:
        os.close(fd)


# ---------------------------------------------------------------- 1. event log and checkpoint

class EventLog:
    """Append-only JSONL with gap-free sequence numbers, safe across processes.

    Write an intent before an external action and a result after it. An intent
    without a result means the outcome is unknown: look it up, never replay it."""

    def __init__(self, path, clock: Callable[[], float] = time.time):
        self.path, self.clock = Path(path), clock
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, kind: str, **data) -> int:
        require(_text(kind) and not {"seq", "ts", "kind"} & set(data), "bad event")
        with file_lock(str(self.path) + ".lock", 30), open(self.path, "a+b") as f:
            seq, torn = self._tail(f)
            lines = []
            if torn:                            # a crash cut the last write short
                f.truncate(f.seek(0, os.SEEK_END) - len(torn))
                seq += 1
                lines.append(dict(seq=seq, ts=self.clock(), kind="torn_tail",
                                  bytes=len(torn), sha256=hashlib.sha256(torn).hexdigest()))
            seq += 1
            lines.append(dict(data, seq=seq, ts=self.clock(), kind=kind))
            f.write("".join(canonical(x) + "\n" for x in lines).encode())
            f.flush()
            _fsync(f.fileno())
            return seq

    @staticmethod
    def _tail(f):
        """(last complete sequence number, bytes of an unfinished last line)"""
        size = f.seek(0, os.SEEK_END)
        span = 4096
        while True:
            start = max(0, size - span)
            f.seek(start)
            chunk = f.read(size - start)
            body, newline, torn = chunk.rpartition(b"\n")
            if start == 0 or b"\n" in body:
                break
            span *= 4
        if not newline:
            return 0, torn
        try:
            return int(json.loads(body.rpartition(b"\n")[2])["seq"]), torn
        except (ValueError, KeyError, TypeError) as exc:
            raise HarnessError(f"event log is damaged: {exc}") from exc

    def read(self, after: int = 0) -> list:
        """Complete events with seq > after. Raises if the sequence has a gap."""
        if not self.path.exists():
            return []
        out, expected = [], 0
        with open(self.path, "rb") as f:
            for line in f:
                if not line.endswith(b"\n"):
                    break
                event = json.loads(line)
                expected += 1
                require(event["seq"] == expected, f"event log gap at {expected}")
                if expected > after:
                    out.append(event)
        return out

    def intent(self, key: str, action: str, **data) -> int:
        return self.append("intent", key=key, action=action, **data)

    def result(self, key: str, outcome: str, **data) -> int:
        return self.append("result", key=key, outcome=outcome, **data)

    def unresolved(self) -> dict:
        """Intents whose outcome was never recorded, by idempotency key."""
        waiting = {}
        for e in self.read():
            if e["kind"] == "intent":
                waiting[e["key"]] = e
            elif e["kind"] == "result":
                waiting.pop(e["key"], None)
        return waiting


@dataclass
class Checkpoint:
    """A self-verifying snapshot: enough to brief a fresh worker or a person."""
    project: str
    contract: str
    seq: int
    head: str
    tasks: list
    ledger: dict
    breakers: dict
    spend: dict
    created: float

    def to_dict(self) -> dict:
        body = asdict(self)
        return dict(body, kind="checkpoint", schema=SCHEMA, sha256=digest(body))

    @classmethod
    def from_dict(cls, data) -> "Checkpoint":
        data = _expect(data, "checkpoint")
        body = {f.name: data.get(f.name) for f in fields(cls)}
        require(digest(body) == data.get("sha256"), "checkpoint is damaged")
        return cls(**body)

    def save(self, path) -> None:
        atomic_write(path, json.dumps(self.to_dict(), indent=1, sort_keys=True) + "\n")

    @classmethod
    def load(cls, path) -> "Checkpoint":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


# ---------------------------------------------------------------- 2. circuit breaker

class Act(Enum):
    CONTINUE = 0
    NUDGE = 1       # tell the model what is repeating
    RESET = 2       # fresh context from the task packet
    ROLLBACK = 3    # last green commit, then replan with the failed approach recorded
    ESCALATE = 4    # stop and hand a person the packet


@dataclass(frozen=True)
class Limits:
    same_result: int = 4            # identical action and observation
    same_error: int = 3             # same action, an error each time
    error_recurrence: int = 5       # same normalized error, whatever the action
    alternating: int = 6            # A B A B A B
    cycle3: int = 6                 # A B C A B C
    stale_sessions: int = 3         # sessions with no newly passed assertion
    denials_in_row: int = 3
    denials_recent: int = 10        # within the last 50 permission reviews
    compaction_thrash: int = 3      # window refills right after compaction
    max_steps: int = 2000
    max_tokens: int = 50_000_000    # the budget that matters on flat-rate plans
    max_cost: float = 200.0
    max_seconds: float = 8 * 3600   # active time only
    max_gap_seconds: float = 900.0  # silence longer than this counts as this much

    def __post_init__(self):
        for f in fields(self):
            value = getattr(self, f.name)
            require(_number(value) and value >= 1, f"{f.name} must be a number >= 1")
            require(f.name in ("max_cost", "max_seconds", "max_gap_seconds") or type(value) is int,
                    f"{f.name} must be an integer")
        require(self.alternating >= 4 and self.alternating % 2 == 0, "alternating must be even and >= 4")
        require(self.cycle3 >= 6 and self.cycle3 % 3 == 0, "cycle3 must be a multiple of 3 and >= 6")


_TMP = r"(?:/private)?/(?:tmp|var/tmp|var/folders)/[^\s:'\",)\]}>]+"
_NOISE = [(re.compile(p, re.I), r) for p, r in (
    (r"\x1b\[[0-9;]*[A-Za-z]", ""),
    (_TMP, "<tmp>"),
    (r"\b\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:[.,]\d+)?)?(?:\s?(?:Z|UTC|[+-]\d\d:?\d\d))?", "<time>"),
    (r"\b\d{1,2}:\d\d:\d\d(?:[.,]\d+)?\b", "<time>"),
    (r"\b1[5-9]\d{8}(?:\d{3}|\.\d+)?\b", "<time>"),
    (r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", "<uuid>"),
    (r"\b0x[0-9a-f]{6,}\b", "<addr>"),
    (r"\b(p?pid|process|thread|tid)\b[\s=:#]*\d+", r"\1 <n>"),
    (r"(?<=\w)\[\d{2,7}\](?=:)", "[<n>]"),
    (r"\b(localhost|127\.0\.0\.1|0\.0\.0\.0):\d{2,5}\b", r"\1:<port>"),
    (r"\b(?:\d+h\s?)?(?:\d+m\s?)?\d+(?:\.\d+)?\s?"
     r"(?:ms|µs|us|ns|s|secs?|seconds?|mins?|minutes?|hours?)\b", "<dur>"),
    (r"([=\-_*#~])\1{3,}", "<rule>"),            # rulers resize with the text beside them
    (r"[ \t]+", " "),
)]
_NOISY_KEYS = {"pid", "ppid", "tid", "ts", "time", "timestamp", "started_at", "finished_at", "created_at",
               "duration", "duration_ms", "duration_s", "elapsed", "elapsed_ms", "seconds", "wall_time",
               "request_id", "session_id", "uuid"}


_KEY_SHAPES = re.compile(r"\b(?:sk-|ghp_|gho_|github_pat_|xox[abp]-|xai-|AKIA|AIza)[A-Za-z0-9_-]{12,}")


def redact(value):
    """Blank out things shaped like API keys before a trace is written."""
    return json.loads(_KEY_SHAPES.sub("<secret>", canonical(value)))


def scrub(text: str) -> str:
    """Remove what changes between two runs of the same failure. Counts stay:
    '40 failed' turning into '39 failed' is progress."""
    for pattern, replacement in _NOISE:
        text = pattern.sub(replacement, text)
    return text.strip()


def normalize(value):
    if isinstance(value, Mapping):
        return {str(k): "<noise>" if str(k).lower() in _NOISY_KEYS else normalize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalize(v) for v in value]
    return scrub(str(value))


def _sig(value) -> str:
    return digest(normalize(value))


def error_signature(observation) -> str:
    """The last line that names an error, without line numbers."""
    text = observation if isinstance(observation, str) else canonical(normalize(observation))
    lines = [x for x in (scrub(y) for y in text.splitlines()) if x] or [""]
    named = [x for x in lines if re.search(r"error|exception|failed|fatal|panic|denied|timeout", x, re.I)]
    line = (named or lines)[-1]
    return digest(re.sub(r":\d+(?::\d+)?\b|\bline \d+", ":<line>", line))


class Breaker:
    """A ladder, not a kill switch. Survives restarts through to_dict/from_dict.

    Time counts only while the worker shows signs of life. It stops during
    ESCALATE waits, and a gap (sleep, reboot, crash) counts max_gap_seconds at most."""

    def __init__(self, lim: Limits | None = None, clock: Callable[[], float] = time.time):
        self.lim, self.clock = lim or Limits(), clock
        self.steps = self.tokens = 0
        self.cost = self.active_seconds = 0.0
        self.strikes = self.stale = self.thrash = self.denied_row = 0
        self.mark: float | None = None
        self.paused = False
        self.reason = ""
        self._make_windows([], [])

    def _make_windows(self, window, denials):
        L = self.lim                            # never shorter than the pattern it must hold
        size = max(20, L.same_result, L.same_error, L.alternating, L.cycle3, 2 * L.error_recurrence)
        self.window = deque((tuple(x) for x in window), maxlen=size)
        self.denials = deque(denials, maxlen=max(50, L.denials_recent))

    # -- time
    def touch(self, at: float | None = None) -> None:
        now = self.clock() if at is None else at
        if self.paused:
            return
        if self.mark is not None:
            self.active_seconds += min(max(0.0, now - self.mark), self.lim.max_gap_seconds)
        self.mark = now

    def stop_clock(self, at: float | None = None) -> None:
        self.touch(at)
        self.mark = None

    # -- decisions
    def _escalate(self, reason: str) -> Act:
        self.stop_clock()
        self.paused, self.reason = True, reason
        return Act.ESCALATE

    def _strike(self, reason: str) -> Act:
        self.strikes += 1
        self.window.clear()                     # new detection window after each intervention
        self.reason = reason
        act = Act(min(self.strikes, Act.ESCALATE.value))
        return self._escalate(reason) if act is Act.ESCALATE else act

    def over_budget(self) -> str:
        L = self.lim
        for name, used, cap in (("steps", self.steps, L.max_steps), ("tokens", self.tokens, L.max_tokens),
                                ("cost", self.cost, L.max_cost), ("active time", self.active_seconds, L.max_seconds)):
            if used >= cap:
                return f"{name} budget reached: {used:g} of {cap:g}"
        return ""

    def charge(self, cost: float = 0.0, tokens: int = 0) -> Act:
        require(_number(cost) and cost >= 0 and type(tokens) is int and tokens >= 0, "bad charge")
        self.cost += cost
        self.tokens += tokens
        over = self.over_budget()
        if self.paused or over:
            return self._escalate(over or self.reason)
        return Act.CONTINUE

    def on_step(self, action, observation, is_error: bool = False, cost: float = 0.0, tokens: int = 0) -> Act:
        self.touch()
        self.steps += 1
        if self.charge(cost, tokens) is Act.ESCALATE:
            return Act.ESCALATE
        self.window.append((_sig(action), _sig(observation), bool(is_error),
                            error_signature(observation) if is_error else ""))
        w, L = list(self.window), self.lim

        def tail(n):
            return w[-n:] if len(w) >= n else []

        t = tail(L.same_result)
        if len(set(t)) == 1:
            return self._strike("same action, same result")
        t = tail(L.same_error)
        if all(x[2] for x in t) and len({x[0] for x in t}) == 1:
            return self._strike("same action keeps failing")
        t = tail(L.alternating)
        if t and t[0] != t[1] and len(set(t[0::2])) == 1 and len(set(t[1::2])) == 1:
            return self._strike("alternating between two steps")
        t = tail(L.cycle3)
        if len(set(t)) > 1 and all(len(set(t[i::3])) == 1 for i in range(3)):
            return self._strike("repeating a three-step cycle")
        if is_error and sum(x[3] == w[-1][3] for x in w) >= L.error_recurrence:
            return self._strike("same error through different actions")
        return Act.CONTINUE

    def on_permission(self, denied: bool) -> Act:
        self.denials.append(bool(denied))
        self.denied_row = self.denied_row + 1 if denied else 0
        if self.denied_row >= self.lim.denials_in_row or sum(self.denials) >= self.lim.denials_recent:
            return self._escalate("repeated permission denials")
        return Act.CONTINUE

    def on_compaction(self, steps_since_last: int) -> Act:
        self.thrash = self.thrash + 1 if steps_since_last <= 1 else 0
        if self.thrash >= self.lim.compaction_thrash:
            return self._escalate("context refills right after compaction")
        return Act.CONTINUE

    def on_session_end(self, newly_passed: int) -> Act:
        self.stop_clock()
        if newly_passed:
            self.stale = self.strikes = 0       # only verified progress resets the ladder
            return Act.CONTINUE
        self.stale += 1
        if self.stale > self.lim.stale_sessions:
            return self._escalate("sessions without verified progress")
        return Act.ROLLBACK if self.stale == self.lim.stale_sessions else Act.CONTINUE

    def resume(self, *, steps: int = 0, tokens: int = 0, cost: float = 0.0, seconds: float = 0.0) -> None:
        """A person answered. Spend is kept; only an explicit grant raises a cap."""
        require(all(x >= 0 for x in (steps, tokens, cost, seconds)), "bad grant")     # Limits refuses infinity
        L = self.lim
        self.lim = replace(L, max_steps=L.max_steps + steps, max_tokens=L.max_tokens + tokens,
                           max_cost=L.max_cost + cost, max_seconds=L.max_seconds + seconds)
        self.strikes = self.stale = self.thrash = self.denied_row = 0
        self.window.clear()
        self.denials.clear()
        self.paused, self.reason, self.mark = False, "", None

    def remaining(self) -> dict:
        L = self.lim
        return {"steps": max(0, L.max_steps - self.steps), "tokens": max(0, L.max_tokens - self.tokens),
                "cost": round(max(0.0, L.max_cost - self.cost), 6),
                "seconds": round(max(0.0, L.max_seconds - self.active_seconds), 3)}

    _PLAIN = ("steps", "tokens", "cost", "active_seconds", "strikes", "stale", "thrash", "denied_row",
              "mark", "paused", "reason")

    def to_dict(self) -> dict:
        out = {k: getattr(self, k) for k in self._PLAIN}
        return dict(out, kind="breaker", schema=SCHEMA, limits=asdict(self.lim),
                    window=[list(x) for x in self.window], denials=list(self.denials))

    @classmethod
    def from_dict(cls, data, clock: Callable[[], float] = time.time) -> "Breaker":
        data = _expect(data, "breaker")
        self = cls(Limits(**data["limits"]), clock)
        for k in cls._PLAIN:
            setattr(self, k, data[k])
        require(all(_number(getattr(self, k)) and getattr(self, k) >= 0
                    for k in ("steps", "tokens", "cost", "active_seconds")), "damaged breaker totals")
        self._make_windows(data["window"], data["denials"])
        return self


# ---------------------------------------------------------------- 3. contract ledger

class Ledger:
    """The definition of done, frozen before any code is written.

    units:  proof that a task landed. A sibling landing later does not undo it.
    passed: proof from the last whole-run audit. done(head) needs all of it at head."""

    def __init__(self, assertions: Iterable[Mapping], root=None):
        items = copy.deepcopy([dict(a) for a in assertions])
        require(items, "a contract needs at least one assertion")
        require(all(_text(a.get("id")) for a in items), "every assertion needs an id")
        require(len({a["id"] for a in items}) == len(items), "duplicate assertion id")
        self.items = {a["id"]: a for a in items}
        self.root = Path(root).resolve() if root is not None else None
        self.passed: dict = {}
        self.units: dict = {}
        self.digest = digest(self.items)

    def verify(self) -> None:
        require(digest(self.items) == self.digest, "contract changed after approval", ContractChanged)

    def _seal(self, evidence) -> dict:
        require(isinstance(evidence, (str, os.PathLike)), "missing evidence")
        path = Path(evidence)
        if self.root is not None:
            path = (self.root / path).resolve()
            require(self.root in path.parents, "evidence is outside the evidence store")
        require(path.is_file() and path.stat().st_size > 0, f"evidence does not exist or is empty: {evidence}")
        return {"evidence": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    @staticmethod
    def _intact(proof: Mapping) -> bool:
        try:
            return hashlib.sha256(Path(proof["evidence"]).read_bytes()).hexdigest() == proof["sha256"]
        except OSError:
            return False

    def record(self, results: Mapping, commit: str, expect: Iterable[str] | None = None) -> None:
        """results: {id: (ok, evidence_path)} from the gate runner, never from the agent.
        All of it is checked before any of it is written."""
        self.verify()
        require(_text(commit), "results need a commit")
        require(set(results) <= set(self.items), "result for an unknown assertion")
        require(expect is None or set(results) == set(expect), "incomplete or extra gate results")
        require(all(type(ok) is bool for ok, _ in results.values()), "a verdict must be true or false")
        sealed = {aid: self._seal(ev) if ok else None for aid, (ok, ev) in results.items()}
        for aid, proof in sealed.items():
            if proof:
                self.passed[aid] = dict(proof, commit=commit)
            else:
                self.passed.pop(aid, None)      # a regression un-passes the item

    def record_unit(self, task: str, results: Mapping, commit: str) -> None:
        self.verify()
        require(results and set(results) <= set(self.items), "a unit needs known assertions")
        require(all(ok is True for ok, _ in results.values()), "a unit lands only with every check green")
        self.units[task] = {"commit": commit, "proof": {a: self._seal(ev) for a, (_, ev) in results.items()}}

    def revoke(self) -> None:
        """An audit that could not finish proves nothing. Drop earlier passes."""
        self.passed.clear()

    def unit_landed(self, task: str) -> bool:
        self.verify()
        unit = self.units.get(task)
        return bool(unit) and all(self._intact(p) for p in unit["proof"].values())

    def done(self, head: str) -> bool:
        """The whole contract holds at this exact commit and the evidence is unaltered."""
        self.verify()
        return all((p := self.passed.get(i)) is not None and p["commit"] == head and self._intact(p)
                   for i in self.items)

    def to_dict(self) -> dict:
        return copy.deepcopy({"kind": "ledger", "schema": SCHEMA, "assertions": list(self.items.values()),
                              "digest": self.digest, "root": str(self.root) if self.root else None,
                              "passed": self.passed, "units": self.units})

    @classmethod
    def from_dict(cls, data) -> "Ledger":
        data = _expect(data, "ledger")
        self = cls(data["assertions"], data["root"])
        require(self.digest == data["digest"], "contract changed while stored", ContractChanged)
        self.passed, self.units = data["passed"], data["units"]
        return self


# ---------------------------------------------------------------- 4. context policy

@dataclass(frozen=True)
class ContextPolicy:
    """Clear old tool output in large batches first. Summarise only when that
    is not enough. Every rewrite breaks the prompt cache, so rewrite rarely."""
    window: int
    reserve: int                    # output budget plus the largest expected tool result
    protect_recent: int = 50_000    # newest tool output is never cleared
    min_clear: int = 30_000         # do not break the prompt cache for less than this
    clear_at: float = 0.60
    compact_at: float = 0.80

    def __post_init__(self):
        require(0 < self.reserve < self.window, "reserve must be between 0 and the window")
        require(self.protect_recent >= 0 and self.min_clear >= 1, "bad clearing sizes")
        require(self.protect_recent + self.min_clear < self.window, "clearing sizes do not fit this window")
        require(0 < self.clear_at <= self.compact_at < 1, "need 0 < clear_at <= compact_at < 1")

    @classmethod
    def for_window(cls, window: int, reserve: int) -> "ContextPolicy":
        """Scaled for small local models, where the 200k defaults cannot fit."""
        return cls(window, reserve, min(50_000, window // 4), min(30_000, max(1, window * 3 // 20)))

    @property
    def limit(self) -> float:
        return min(self.compact_at * self.window, self.window - self.reserve)

    def plan(self, used: int, tool_output_tokens: int) -> str:
        clearable = max(0, tool_output_tokens - self.protect_recent)
        if clearable >= self.min_clear and used >= min(self.clear_at * self.window, self.limit):
            return "clear_tool_output"
        return "compact" if used >= self.limit else "keep"


class ContextView:
    """Applies a ContextPolicy with a sticky watermark.

    Between batches the rendered history only grows at the end, so the provider's
    prompt cache keeps working. Recomputing the cut on every turn would not."""
    STUB = 20                       # tokens left behind by a cleared result

    def __init__(self, policy: ContextPolicy, pinned_tokens: int = 0):
        self.policy, self.pinned_tokens = policy, pinned_tokens
        self.cleared_through = self.compacted_through = self.summary_tokens = self.rewrites = 0
        self.summary = ""

    def _live(self, history):
        for n, h in enumerate(history, 1):
            require(h.get("seq") == n, "history must be complete and in order")
            require(not h.get("tool_tokens") or _text(h.get("ref")), "tool output needs a stored reference")
        return [h for h in history if h["seq"] > self.compacted_through]

    def used(self, history) -> int:
        total = self.pinned_tokens + self.summary_tokens
        for h in self._live(history):
            cleared = h["seq"] <= self.cleared_through and h.get("tool_tokens")
            total += h["tokens"] - h["tool_tokens"] + self.STUB if cleared else h["tokens"]
        return total

    def advance(self, history) -> str:
        """Call once per turn. Applies at most one batch and says what it did.
        On "compact", write a summary and pass it to compact()."""
        live = self._live(history)
        tool = [h for h in live if h.get("tool_tokens") and h["seq"] > self.cleared_through]
        action = self.policy.plan(self.used(history), sum(h["tool_tokens"] for h in tool))
        if action != "clear_tool_output":
            return action
        kept = tool[-1]["tool_tokens"]          # the newest result always stays
        for h in reversed(tool[:-1]):
            kept += h["tool_tokens"]
            if kept > self.policy.protect_recent:
                self.cleared_through = h["seq"]
                self.rewrites += 1
                return action
        return self.policy.plan(self.used(history), 0)      # one huge result: nothing older to clear

    def compact(self, history, through: int, summary: str, anchors: Sequence[str], summary_tokens: int) -> tuple:
        old = sum(h["tokens"] for h in self._live(history) if h["seq"] <= through) + self.summary_tokens
        ok, missing = summary_ok(summary, anchors, old, summary_tokens)
        if ok:
            self.compacted_through, self.summary, self.summary_tokens = through, summary, summary_tokens
            self.rewrites += 1
        return ok, missing

    def render(self, history) -> list:
        head = [{"summary": self.summary, "through": self.compacted_through}] if self.summary else []
        return head + [{"seq": h["seq"], "cleared": h["ref"]}
                       if h.get("tool_tokens") and h["seq"] <= self.cleared_through
                       else {"seq": h["seq"], "content": h.get("content")} for h in self._live(history)]

    def to_dict(self) -> dict:
        return {"kind": "context_view", "schema": SCHEMA, "policy": asdict(self.policy),
                **{k: getattr(self, k) for k in ("pinned_tokens", "cleared_through", "compacted_through",
                                                 "summary_tokens", "rewrites", "summary")}}

    @classmethod
    def from_dict(cls, data) -> "ContextView":
        data = _expect(data, "context_view")
        self = cls(ContextPolicy(**data["policy"]))
        for k in ("pinned_tokens", "cleared_through", "compacted_through", "summary_tokens", "rewrites", "summary"):
            setattr(self, k, data[k])
        return self


def summary_ok(summary: str, anchors: Sequence[str], old_tokens: int, new_tokens: int) -> tuple:
    """anchors: task id, contract digest, HEAD, next step, open failures, copied from the
    store. Each must appear as a whole token: T1 is not found in T10 or sub/T1."""
    if not anchors or not all(_text(a) for a in anchors):
        return False, ["no usable anchors"]
    missing = [a for a in anchors
               if not re.search(r"(?<![\w./-])" + re.escape(a) + r"(?![\w/-]|\.\w)", summary)]
    return (not missing and 0 < new_tokens < 0.5 * old_tokens), missing


# ---------------------------------------------------------------- 5. resources and SQLite tasks

def resource(name: str) -> tuple:
    """'src/billing' is a path and covers everything below it. 'db:orders' is a
    logical lock. Case-folded, because macOS volumes usually ignore case."""
    require(_text(name), "empty resource name")
    name = unicodedata.normalize("NFC", name.strip()).casefold()
    if ":" in name:
        return (name,)
    path = PurePosixPath(name)
    require(not path.is_absolute() and ".." not in path.parts and not re.search(r"[*?\\]", name),
            f"not a plain relative path: {name}")
    return ("/", *path.parts)


def overlaps(a: Iterable[str], b: Iterable[str]) -> bool:
    return any(x[:min(len(x), len(y))] == y[:min(len(x), len(y))]
               for x in map(resource, a) for y in map(resource, b))


def covers(owned: Iterable[str], path: str) -> bool:
    """Is this changed file inside the owned paths? Any file name is legal here."""
    target = ("/", *PurePosixPath(unicodedata.normalize("NFC", path).casefold()).parts)
    return any(target[:len(o)] == o for o in map(resource, owned))


class Claim(NamedTuple):
    task: str
    token: int


class Store:
    """One SQLite connection. WAL, bounded waits, rollback on any error."""

    def __init__(self, path=":memory:", clock: Callable[[], float] = time.time):
        self.path, self.clock = str(path), clock
        self.db = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        try:
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA busy_timeout=5000")
            self._retry(lambda: self.db.execute("PRAGMA journal_mode=WAL").fetchone())
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA fullfsync=ON")          # no effect outside macOS
            with self.tx():
                self._create()
        except BaseException:
            self.db.close()
            raise

    def _create(self) -> None:
        self.db.execute("CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def _retry(self, call, attempts: int = 6):
        """busy_timeout does not cover the switch to WAL, and 12 processes on a loaded
        laptop can outlast 5 s. Nothing has been written yet, so waiting again is safe."""
        for n in range(attempts):
            try:
                return call()
            except sqlite3.OperationalError as exc:
                if n == attempts - 1 or not re.search("locked|busy", str(exc)):
                    raise
                time.sleep(0.05 * 2 ** n)

    @contextlib.contextmanager
    def tx(self):
        """BEGIN IMMEDIATE. A nested block joins the outer transaction."""
        if self.db.in_transaction:
            yield self.db
            return
        self._retry(lambda: self.db.execute("BEGIN IMMEDIATE"))
        try:
            yield self.db
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def get(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key: str, value) -> None:
        with self.tx():
            self.db.execute("INSERT INTO kv VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (key, canonical(value)))

    def close(self) -> None:
        self.db.close()


class Tasks(Store):
    """Leases with fencing tokens over a dependency graph.

    open -> leased -> publishing -> landed
              |  ^        |
              |  +--------+  retry: main moved. Counts in rebase_retries, not tries.
              +-> open       failed, expired or handed back
              +-> escalated  waiting for a person; resume() reopens it
              +-> poisoned   tries used up; resume() reopens it
    """
    LEASE = 900.0

    def __init__(self, path=":memory:", max_tries: int = 3, clock: Callable[[], float] = time.time):
        require(type(max_tries) is int and max_tries >= 1, "max_tries must be >= 1")
        self.max_tries = max_tries
        super().__init__(path, clock)

    def _create(self) -> None:
        super()._create()
        self.db.execute("""CREATE TABLE IF NOT EXISTS t(
            id TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'open', owner TEXT, token INTEGER NOT NULL DEFAULT 0,
            expires REAL NOT NULL DEFAULT 0, tries INTEGER NOT NULL DEFAULT 0, rebase_retries INTEGER NOT NULL DEFAULT 0,
            handoffs INTEGER NOT NULL DEFAULT 0, priority INTEGER NOT NULL DEFAULT 0,
            depends_on TEXT NOT NULL DEFAULT '[]', owns TEXT NOT NULL DEFAULT '[]', assertions TEXT NOT NULL DEFAULT '[]',
            base TEXT, tip TEXT, candidate TEXT, seal TEXT, proof TEXT, commit_id TEXT, conflict_tip TEXT, reason TEXT)""")

    # -- graph
    def add(self, *ids: str, depends_on: Sequence[str] = (), owns: Sequence[str] = (),
            assertions: Sequence[str] = (), priority: int = 0) -> None:
        """Dependencies must already exist, so a cycle cannot be written."""
        for i in ids:
            require(isinstance(i, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", i), f"bad task id: {i!r}")
        for o in owns:
            resource(o)
        with self.tx():
            known = {r[0] for r in self.db.execute("SELECT id FROM t")}
            require(set(depends_on) <= known, f"unknown dependency in {list(depends_on)}")
            for i in ids:
                self.db.execute("INSERT OR IGNORE INTO t(id,depends_on,owns,assertions,priority) VALUES(?,?,?,?,?)",
                                (i, canonical(list(depends_on)), canonical(list(owns)),
                                 canonical(list(assertions)), priority))

    def load(self, specs: Sequence[Mapping]) -> None:
        """Add a whole graph in dependency order. Rejects cycles and unknown names."""
        waiting = {s["id"]: s for s in specs}
        require(len(waiting) == len(specs), "duplicate task id")
        with self.tx():
            while waiting:
                ready = [s for s in waiting.values() if not set(s.get("depends_on", ())) & set(waiting)]
                require(ready, f"dependency cycle among {sorted(waiting)}")
                for s in ready:
                    self.add(s["id"], depends_on=s.get("depends_on", ()), owns=s.get("owns", ()),
                             assertions=s.get("assertions", ()), priority=s.get("priority", 0))
                    del waiting[s["id"]]

    def row(self, task: str) -> dict:
        r = self.db.execute("SELECT * FROM t WHERE id=?", (task,)).fetchone()
        require(r, f"unknown task: {task}")
        out = dict(r)
        for k in ("depends_on", "owns", "assertions"):
            out[k] = json.loads(out[k])
        out["proof"] = json.loads(out["proof"]) if out["proof"] else None
        return out

    def rows(self) -> list:
        return [self.row(r[0]) for r in self.db.execute("SELECT id FROM t ORDER BY id").fetchall()]

    def _set(self, task: str, **values) -> None:
        with self.tx():
            self.db.execute(f"UPDATE t SET {','.join(k + '=?' for k in values)} WHERE id=?", (*values.values(), task))

    # -- leases
    def _now(self, now):
        return self.clock() if now is None else now

    def _fail(self, row: dict, reason: str, stay: bool = False, now: float | None = None) -> str:
        """One more failed try. With stay, the worker keeps a normal-length lease to repair it."""
        tries = row["tries"] + 1
        state = "poisoned" if tries >= self.max_tries else ("leased" if stay else "open")
        self._set(row["id"], state=state, tries=tries, reason=reason, candidate=None, proof=None, seal=None,
                  expires=self._now(now) + self.LEASE if state == "leased" else 0)
        return state

    def sweep(self, now: float | None = None) -> list:
        """Expired leases count as failed tries. The last one ends in 'poisoned', visibly."""
        now = self._now(now)
        with self.tx():
            gone = [r for r in self.rows() if r["state"] == "leased" and r["expires"] <= now]
            for r in gone:
                self._fail(r, "lease expired")
        return gone

    def claim(self, worker: str, ttl: float = LEASE, now: float | None = None, task: str | None = None) -> Claim | None:
        """Highest priority first, then the task that lost the most landing races."""
        require(_text(worker) and _number(ttl) and ttl > 0, "bad claim")
        now = self._now(now)
        with self.tx():
            self.sweep(now)
            rows = self.rows()
            landed = {r["id"] for r in rows if r["state"] == "landed"}
            busy = [o for r in rows if r["state"] in ("leased", "publishing") for o in r["owns"]]
            for r in sorted(rows, key=lambda r: (-r["priority"], -r["rebase_retries"], r["id"])):
                if r["state"] != "open" or (task is not None and r["id"] != task):
                    continue
                if not set(r["depends_on"]) <= landed or overlaps(r["owns"], busy):
                    continue
                self._set(r["id"], state="leased", owner=worker, token=r["token"] + 1, expires=now + ttl)
                return Claim(r["id"], r["token"] + 1)
        return None

    def live(self, task: str, token: int, now: float | None = None) -> dict:
        """The row, if this caller still owns it. The one check behind every worker action."""
        row = self.row(task)
        require(row["state"] == "leased", f"{task} is {row['state']}", StaleLease)
        require(row["token"] == token, f"{task} was handed to another worker", StaleLease)
        require(self._now(now) < row["expires"], f"lease on {task} expired", StaleLease)
        return row

    def heartbeat(self, task: str, token: int, ttl: float = LEASE, now: float | None = None) -> bool:
        require(_number(ttl) and ttl > 0, "bad ttl")
        now = self._now(now)
        with self.tx():
            try:
                row = self.live(task, token, now)
            except StaleLease:
                return False
            self._set(task, expires=max(row["expires"], now + ttl))
            return True

    def finish(self, task: str, token: int, ok: bool, now: float | None = None, reason: str = "") -> bool:
        """For work without a Git landing. False means the lease was lost: discard it."""
        with self.tx():
            try:
                row = self.live(task, token, now)
            except StaleLease:
                return False
            if ok:
                self._set(task, state="landed")
            else:
                self._fail(row, reason or "worker reported failure")
            return True

    def release(self, task: str, token: int, reason: str = "", now: float | None = None) -> None:
        """Hand the task back unharmed: quota, outage, shutdown. Not a failed try."""
        with self.tx():
            self.live(task, token, now)
            self._set(task, state="open", reason=reason)

    def handover(self, task: str, token: int, worker: str, ttl: float = LEASE, now: float | None = None) -> Claim:
        """Fence the old worker and lease to the next one in a single step."""
        require(_text(worker), "bad worker")
        with self.tx():
            row = self.live(task, token, now)
            self._set(task, owner=worker, token=token + 1, handoffs=row["handoffs"] + 1,
                      expires=self._now(now) + ttl)
            return Claim(task, token + 1)

    def escalate(self, task: str, token: int, reason: str, now: float | None = None) -> None:
        with self.tx():
            self.live(task, token, now)
            self._set(task, state="escalated", reason=reason)

    def resume(self, task: str) -> None:
        with self.tx():
            require(self.row(task)["state"] in ("escalated", "poisoned"), f"{task} is not waiting for a person")
            self._set(task, state="open", tries=0, reason=None, conflict_tip=None)

    # -- landing transitions
    def publishing(self, task: str, token: int, now: float | None = None, **intent) -> None:
        with self.tx():
            self.live(task, token, now)
            self._set(task, state="publishing", **intent)

    def landed(self, task: str, commit: str) -> None:
        with self.tx():
            require(self.row(task)["state"] == "publishing", f"{task} has no authorized landing")
            self._set(task, state="landed", commit_id=commit, reason=None)

    def retry(self, task: str, reason: str, now: float | None = None) -> str:
        """main moved. Not the worker's fault, so it never touches tries."""
        now = self._now(now)
        with self.tx():
            row = self.row(task)
            require(row["state"] in ("leased", "publishing"), f"{task} is {row['state']}")
            state = "leased" if now < row["expires"] else "open"
            self._set(task, state=state, rebase_retries=row["rebase_retries"] + 1, reason=reason,
                      candidate=None, proof=None, seal=None, expires=now + self.LEASE if state == "leased" else 0)
            return state

    def reject(self, task: str, token: int, reason: str, now: float | None = None) -> str:
        with self.tx():
            return self._fail(self.live(task, token, now), reason, stay=True, now=now)


# ---------------------------------------------------------------- 6. spend

class Reservation(NamedTuple):
    status: str                     # new | settled | unknown | denied
    receipt: str | None = None


class Spend:
    """Reserve before the call, settle after it. Keys make repeats harmless.

    new      go ahead and make the call
    settled  it already happened; use the receipt
    unknown  it was started and never confirmed: ask the provider, then settle or void
    denied   the project budget cannot cover it"""

    def __init__(self, tasks: Tasks, max_cost: float, max_tokens: int):
        require(_number(max_cost) and max_cost >= 1 and type(max_tokens) is int and max_tokens >= 1, "bad budget")
        self.tasks, self.max_cost, self.max_tokens = tasks, max_cost, max_tokens
        with tasks.tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS spend(key TEXT PRIMARY KEY, task TEXT, kind TEXT, payload TEXT,
                what TEXT, cost REAL, tokens INTEGER, state TEXT, receipt TEXT, at REAL)""")

    def _budget(self) -> tuple:
        extra = self.tasks.get("grant", {"cost": 0, "tokens": 0})
        return self.max_cost + extra["cost"], self.max_tokens + extra["tokens"]

    def grant(self, cost: float, tokens: int) -> None:
        with self.tasks.tx():
            old = self.tasks.get("grant", {"cost": 0, "tokens": 0})
            self.tasks.put("grant", {"cost": old["cost"] + cost, "tokens": old["tokens"] + tokens})

    def totals(self) -> dict:
        """Open reservations count in full until they are settled."""
        cost, tokens, held = self.tasks.db.execute(
            "SELECT coalesce(sum(cost),0), coalesce(sum(tokens),0), coalesce(sum(state='reserved'),0) FROM spend").fetchone()
        max_cost, max_tokens = self._budget()
        return {"cost": cost, "tokens": tokens, "open": held, "max_cost": max_cost, "max_tokens": max_tokens}

    def reserve(self, task: str, token: int, key: str, payload, cost: float = 0.0, tokens: int = 0,
                kind: str = "call") -> Reservation:
        require(_text(key) and kind in ("call", "effect"), "bad reservation")
        require(_number(cost) and cost >= 0 and type(tokens) is int and tokens >= 0, "bad ceiling")
        with self.tasks.tx() as db:
            self.tasks.live(task, token)
            old = db.execute("SELECT payload,state,receipt FROM spend WHERE key=?", (key,)).fetchone()
            if old:
                require(old["payload"] == digest(payload), "same key, different request")
                return Reservation("unknown" if old["state"] == "reserved" else "settled", old["receipt"])
            now = self.totals()
            if now["cost"] + cost > now["max_cost"] or now["tokens"] + tokens > now["max_tokens"]:
                return Reservation("denied", "project budget")
            db.execute("INSERT INTO spend VALUES(?,?,?,?,?,?,?,'reserved',NULL,?)",
                       (key, task, kind, digest(payload), canonical(redact(payload))[:300], cost, tokens, self.tasks.clock()))
            return Reservation("new")

    def settle(self, key: str, payload, cost: float, tokens: int, receipt: str) -> tuple:
        """Record what really happened, even above the ceiling and after the lease ended.
        Returns (task, overspent, newly_settled)."""
        require(_number(cost) and cost >= 0 and type(tokens) is int and tokens >= 0 and _text(receipt), "bad settlement")
        with self.tasks.tx() as db:
            row = db.execute("SELECT * FROM spend WHERE key=?", (key,)).fetchone()
            require(row, "settling a call that was never reserved")
            require(row["payload"] == digest(payload), "same key, different request")
            if row["state"] == "settled" and row["receipt"] != "orphaned":
                require(row["receipt"] == receipt, "conflicting receipt")
                return row["task"], False, False
            over = cost > row["cost"] or tokens > row["tokens"]
            db.execute("UPDATE spend SET state='settled',cost=?,tokens=?,receipt=? WHERE key=?",
                       (cost, tokens, receipt, key))
            now = self.totals()
            return row["task"], over or now["cost"] > now["max_cost"] or now["tokens"] > now["max_tokens"], True

    def void(self, key: str) -> None:
        """The provider confirmed the request never executed. The key can be used again."""
        with self.tasks.tx() as db:
            gone = db.execute("DELETE FROM spend WHERE key=? AND state='reserved'", (key,)).rowcount
            require(gone == 1, "no open reservation under that key")

    def orphan(self, task: str) -> None:
        """The worker is gone. Charge its open model calls at the ceiling so they stop
        blocking the budget. External effects stay unknown until somebody looks."""
        with self.tasks.tx() as db:
            db.execute("UPDATE spend SET state='settled',receipt='orphaned' WHERE task=? AND kind='call' AND state='reserved'",
                       (task,))

    def unknown_effects(self, task: str | None = None) -> list:
        return [dict(r) for r in self.tasks.db.execute(
            "SELECT key,task,what,at FROM spend WHERE kind='effect' AND state='reserved' AND (? IS NULL OR task=?) ORDER BY at",
            (task, task))]


# ---------------------------------------------------------------- 7. gates

class GateResult(NamedTuple):
    ok: bool
    output: str


@dataclass(frozen=True)
class GateContext:
    root: Path                      # disposable checkout of the exact candidate
    commit: str
    required: tuple                 # assertion ids that need a result
    scratch: Path                   # caches and temporary files belong here
    env: Mapping[str, str]


class Gate(Protocol):
    """Returns one GateResult (or (ok, output)) for every id in ctx.required."""
    version: str
    seconds: float                  # worst-case run time, used to size the lease

    def __call__(self, ctx: GateContext) -> Mapping[str, GateResult]: ...


_SECRET = re.compile(r"TOKEN|SECRET|PASSW|API_?KEY|CREDENTIAL|PRIVATE_KEY|SSH_AUTH", re.I)
CACHES = (".pytest_cache", ".mypy_cache", ".ruff_cache")


def gate_env(scratch: Path) -> dict:
    """The caller's environment without credentials, with tool caches sent elsewhere."""
    env = {k: v for k, v in os.environ.items() if not _SECRET.search(k) and not k.startswith("GIT_")}
    env.update(TMPDIR=str(scratch), PYTHONDONTWRITEBYTECODE="1", PYTHONPYCACHEPREFIX=str(scratch / "pycache"),
               MYPY_CACHE_DIR=str(scratch / "mypy"), RUFF_CACHE_DIR=str(scratch / "ruff"),
               COVERAGE_FILE=str(scratch / "coverage"), GIT_TERMINAL_PROMPT="0",
               PYTEST_ADDOPTS=(env.get("PYTEST_ADDOPTS", "") + " -p no:cacheprovider").strip())
    return env


def run_command(argv: Sequence[str], cwd, env: Mapping[str, str], timeout: float, keep: int = 65536) -> tuple:
    """(exit code or None on timeout, last part of the output). Leaves no process behind."""
    with tempfile.TemporaryFile() as out:
        try:
            p = subprocess.Popen(list(argv), cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=out,
                                 stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as exc:
            return 127, f"cannot start {argv[0]}: {exc}"
        try:
            code = p.wait(timeout)
        except subprocess.TimeoutExpired:
            code = None
        finally:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(p.pid, signal.SIGKILL)
            p.wait()
        out.seek(max(0, out.seek(0, os.SEEK_END) - keep))
        return code, out.read().decode("utf-8", "replace")


@dataclass(frozen=True)
class CommandGate:
    """One command per assertion. Exit code 0 passes. wrapper can add a sandbox."""
    commands: Mapping[str, Sequence[str]]
    timeout: float = 900.0
    version: str = "command-1"
    wrapper: tuple = ()

    @property
    def seconds(self) -> float:
        return self.timeout * max(1, len(self.commands))

    def __call__(self, ctx: GateContext) -> dict:
        done, results = {}, {}
        for aid in ctx.required:
            argv = tuple(self.commands.get(aid, ()))
            if not argv:
                continue                        # the runner rejects the missing result
            if argv not in done:                # several assertions may share one suite
                code, out = run_command([*self.wrapper, *argv], ctx.root, ctx.env, self.timeout)
                done[argv] = GateResult(code == 0, f"$ {' '.join(argv)}\n{out}\n[exit {code}]")
            results[aid] = done[argv]
        return results


@dataclass(frozen=True)
class ArtifactGate:
    """Checks for reports, data and pages: each is a function of the checkout root."""
    checks: Mapping[str, Callable[[Path], tuple]]
    version: str = "artifact-1"
    seconds: float = 300.0

    def __call__(self, ctx: GateContext) -> dict:
        return {aid: GateResult(*self.checks[aid](ctx.root)) for aid in ctx.required if aid in self.checks}


def checksum_check(path: str, sha256: str) -> Callable[[Path], tuple]:
    def check(root):
        actual = hashlib.sha256((root / path).read_bytes()).hexdigest()
        return actual == sha256, f"{path} sha256={actual} expected={sha256}"
    return check


def json_check(path: str, types: Mapping[str, type], rows: str | None = None) -> Callable[[Path], tuple]:
    """Required keys and their types, on the document or on every row of one list."""
    def check(root):
        data = json.loads((root / path).read_text(encoding="utf-8"))
        items = data[rows] if rows else [data]
        bad = [f"row {n}: {k}" for n, item in enumerate(items) for k, t in types.items()
               if type(item.get(k)) is not t]
        return bool(items) and not bad, f"{path}: {len(items)} item(s), problems: {bad[:20]}"
    return check


def dom_check(path: str, ids: Iterable[str] = (), tags: Iterable[str] = ()) -> Callable[[Path], tuple]:
    """Elements a page must contain, found by parsing rather than by searching the text."""
    def check(root):
        seen_ids, seen_tags = set(), set()

        class Reader(HTMLParser):
            def handle_starttag(self, tag, attrs):
                seen_tags.add(tag)
                seen_ids.update(v for k, v in attrs if k == "id")

        Reader().feed((root / path).read_text(encoding="utf-8"))
        missing = sorted({f"#{i}" for i in ids} - {f"#{i}" for i in seen_ids}) + sorted(set(tags) - seen_tags)
        return not missing, f"{path}: missing {missing}"
    return check


# ---------------------------------------------------------------- 8. git

def git(repo, *args: str, check: bool = True, timeout: float = 120.0, env: Mapping[str, str] | None = None):
    """Fixed identity, no hooks, no prompts, no user config, always a timeout.
    Set HARNESS_GIT_CONFIG to a file if a repo needs filters such as Git LFS."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    clean.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.environ.get("HARNESS_GIT_CONFIG", os.devnull),
                 GIT_TERMINAL_PROMPT="0", LC_ALL="C", **(env or {}))
    cmd = ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
           "-c", "user.name=harness", "-c", "user.email=harness@localhost", "-c", "gc.auto=0", *args]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=clean, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        raise HarnessError(f"git {args[0]} timed out after {timeout:g} s") from exc
    require(not check or r.returncode == 0, f"git {args[0]} failed: {r.stderr.strip()[:300]}")
    return r


def _is_cache(path: str, extra: Iterable[str]) -> bool:
    parts = PurePosixPath(path).parts
    if "__pycache__" in parts:
        return bool(re.search(r"\.py[co](\.\d+)?$", path))
    return bool({*CACHES, *extra} & set(parts))


def tree_changes(root, commit: str, scratch, extra: Iterable[str] = ()) -> list:
    """What a gate left behind. Edited, deleted, untracked and ignored files all count;
    only untracked tool caches are forgiven. A fresh index defeats assume-unchanged."""
    env = {"GIT_INDEX_FILE": str(Path(scratch) / "check.index")}
    git(root, "read-tree", commit, env=env)
    out = git(root, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all",
              "--ignored=traditional", env=env).stdout
    entries = [(e[:2], e[3:]) for e in out.split("\0") if e]
    return [p for code, p in entries if not (code in ("??", "!!") and _is_cache(p, extra))]


# ---------------------------------------------------------------- 9. contract

CONTRACT_KEYS = {"schema", "project", "goal", "spec", "main", "assertions", "invariants", "tasks", "protected", "scratch",
                 "limits", "max_tries", "budget", "gate", "tuned", "harness_run"}
TASK_KEYS = {"id", "owns", "assertions", "depends_on", "priority", "brief"}


def _only(value: Mapping, known: set, where: str) -> None:
    """A field nobody reads is a promise nobody keeps."""
    require(set(value) <= known, f"{where}: unknown fields {sorted(set(value) - known)}")


def validate_contract(raw: Mapping) -> dict:
    c = copy.deepcopy(dict(raw))
    require(c.get("schema") == SCHEMA, "unsupported contract schema")
    _only(c, CONTRACT_KEYS, "contract")
    spec = c.get("spec", "")
    require(isinstance(spec, str) and len(spec) <= 60_000, "spec must be text of at most 60,000 characters")
    require(_text(c.get("project")) and _text(c.get("goal")), "a contract needs a project and a goal")
    c.setdefault("main", "main")
    for k in ("invariants", "protected", "scratch"):
        c.setdefault(k, [])
    c.setdefault("limits", {})
    c.setdefault("max_tries", 3)
    c.setdefault("gate", {})
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", c["main"]) and ".." not in c["main"], "bad branch name")
    known = set(Ledger(c.get("assertions") or []).items)
    for a in c["assertions"]:
        _only(a, {"id", "behavior", "cmd"}, a["id"])
        require(_text(a.get("behavior")), f"{a['id']} does not say what must be true")
        cmd = a.get("cmd")
        require(cmd is None or (isinstance(cmd, list) and cmd and all(_text(x) for x in cmd)),
                f"{a['id']}: cmd must be a list of strings")
    require(isinstance(c.get("tasks"), list), "a contract needs a list of tasks")
    for t in c["tasks"]:
        validate_task(t, known)
    covered = set(c["invariants"]).union(*(t["assertions"] for t in c["tasks"]))
    require(covered == known, f"no task proves {sorted(known - covered)}; unknown: {sorted(covered - known)}")
    for p in c["protected"]:
        resource(p)
    Limits(**c["limits"])
    _only(c["gate"], {"timeout", "version", "wrapper"}, "gate")
    b = c.get("budget") or {}
    _only(b, {"max_cost", "max_tokens"}, "budget")
    require(_number(b.get("max_cost")) and b["max_cost"] >= 1 and type(b.get("max_tokens")) is int
            and b["max_tokens"] >= 1, "budget needs max_cost and max_tokens, both >= 1")
    return c


def validate_task(t: Mapping, known: set) -> None:
    require(isinstance(t, Mapping) and _text(t.get("id")), "a task needs an id")
    require(t.get("assertions") and set(t["assertions"]) <= known, f"{t['id']} must prove known assertions")
    require(t.get("owns"), f"{t['id']} must say what it may change")
    _only(t, TASK_KEYS, t["id"])
    brief = t.get("brief", "")
    require(isinstance(brief, str) and len(brief) <= 8_000, f"{t['id']}: brief must be text of at most 8,000 characters")


# ---------------------------------------------------------------- 10. the harness

class Landing(NamedTuple):
    """status: landed | retry | conflict | rejected | poisoned | stale | busy | escalated | prepared"""
    status: str
    detail: str


@dataclass
class _Outcome:
    status: str
    detail: str
    base: str = ""
    candidate: str = ""
    proof: dict = field(default_factory=dict)


HANDOFF_KEYS = {"failed_approaches", "discoveries", "open_risks", "next"}


class Harness:
    """One project. Safe to open from many processes at once."""
    MAX_HANDOFFS = 8

    def __init__(self, state_dir, repo, gate: Gate | None = None, clock: Callable[[], float] = time.time):
        self.dir, self.repo, self.clock = Path(state_dir).resolve(), Path(repo).resolve(), clock
        self.tag = digest(str(self.dir))[:10]       # keeps the Git refs of several runs in one repository apart
        require((self.dir / "tasks.db").is_file(), f"no harness state in {self.dir}; run init first")
        self.contract = validate_contract(json.loads((self.dir / "contract.json").read_text(encoding="utf-8")))
        self.tasks = Tasks(self.dir / "tasks.db", self.contract["max_tries"], clock)
        try:
            require(self.tasks.get("contract") == digest(self.contract), "contract.json is not the approved contract",
                    ContractChanged)
            b = self.contract["budget"]
            self.spend = Spend(self.tasks, b["max_cost"], b["max_tokens"])
        except BaseException:
            self.tasks.close()
            raise
        self.events = EventLog(self.dir / "events.jsonl", clock)
        g = self.contract["gate"]
        self.gate = gate or CommandGate({a["id"]: a["cmd"] for a in self.contract["assertions"] if a.get("cmd")},
                                        g.get("timeout", 900), g.get("version", "command-1"), tuple(g.get("wrapper", ())))
        self.ref = f"refs/heads/{self.contract['main']}"
        self._holding = False

    @classmethod
    def init(cls, state_dir, repo, contract: Mapping, approver: str, gate: Gate | None = None,
             clock: Callable[[], float] = time.time) -> "Harness":
        """Freeze the contract. A changed contract is a new run in a new directory."""
        require(_text(approver), "somebody has to approve the contract")
        c = validate_contract(contract)
        d = Path(state_dir).resolve()
        require(not (d / "tasks.db").exists(), f"{d} already holds a run")
        git(repo, "rev-parse", "--verify", f"refs/heads/{c['main']}^{{commit}}")
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
        (d / "evidence").mkdir(exist_ok=True)
        atomic_write(d / "contract.json", json.dumps(c, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
        store = Tasks(d / "tasks.db", c["max_tries"], clock)
        with store.tx():
            store.load(c["tasks"])
            store.put("contract", digest(c))
            store.put("ledger", Ledger(c["assertions"], d / "evidence").to_dict())
        store.close()
        self = cls(d, repo, gate, clock)
        self.events.append("init", project=c["project"], contract=digest(c), approver=approver)
        self._export()
        return self

    def close(self) -> None:
        self.tasks.close()

    # -- shared state
    def ledger(self) -> Ledger:
        led = Ledger.from_dict(self.tasks.get("ledger"))
        require(led.digest == Ledger(self.contract["assertions"]).digest, "ledger belongs to another contract",
                ContractChanged)
        return led

    def breaker(self, task: str) -> Breaker:
        saved = self.tasks.get(f"breaker:{task}")
        return Breaker.from_dict(saved, self.clock) if saved else Breaker(Limits(**self.contract["limits"]), self.clock)

    def _save_breaker(self, task: str, b: Breaker) -> None:
        self.tasks.put(f"breaker:{task}", b.to_dict())

    def head(self) -> str:
        return git(self.repo, "rev-parse", "--verify", self.ref + "^{commit}").stdout.strip()

    def _ancestor(self, a: str, b: str) -> bool:
        return git(self.repo, "merge-base", "--is-ancestor", a, b, check=False).returncode == 0

    def _export(self) -> None:
        atomic_write(self.dir / "ledger.json", json.dumps(self.tasks.get("ledger"), indent=1, sort_keys=True) + "\n")
        self.checkpoint().save(self.dir / "checkpoint.json")

    def checkpoint(self) -> Checkpoint:
        head, seen = self.head(), self.events.read()    # never run git while holding the database
        with self.tasks.tx():
            rows = [{k: r[k] for k in ("id", "state", "token", "tries", "rebase_retries", "handoffs", "commit_id", "reason")}
                    for r in self.tasks.rows()]
            return Checkpoint(self.contract["project"], digest(self.contract), seen[-1]["seq"] if seen else 0,
                              head, rows, self.tasks.get("ledger"),
                              {r["id"]: b for r in rows if (b := self.tasks.get(f"breaker:{r['id']}"))},
                              self.spend.totals(), self.clock())

    # -- worker operations
    def _reap(self, now: float | None = None) -> None:
        with self.tasks.tx():
            for r in self.tasks.sweep(now):
                b = self.breaker(r["id"])
                b.stop_clock(r["expires"])
                self._save_breaker(r["id"], b)
                self.spend.orphan(r["id"])
                self.events.append("lease_expired", task=r["id"], token=r["token"], owner=r["owner"])

    def claim(self, worker: str, ttl: float = Tasks.LEASE, task: str | None = None) -> Claim | None:
        now = self.clock()
        with self.tasks.tx():
            self._reap(now)
            c = self.tasks.claim(worker, ttl, now, task)
            if c:
                b = self.breaker(c.task)
                b.touch()
                self._save_breaker(c.task, b)
                self.events.append("claim", task=c.task, token=c.token, worker=worker)
        return c

    def release(self, task: str, token: int, reason: str) -> None:
        """Give the task back unharmed: quota, outage, shutdown. Costs no try."""
        with self.tasks.tx():
            self.tasks.release(task, token, reason)
            b = self.breaker(task)
            b.stop_clock()
            self._save_breaker(task, b)
            self.spend.orphan(task)
        self.events.append("release", task=task, token=token, reason=reason)

    def heartbeat(self, task: str, token: int, ttl: float = Tasks.LEASE) -> bool:
        with self.tasks.tx():
            if not self.tasks.heartbeat(task, token, ttl):
                return False
            b = self.breaker(task)
            b.touch()
            self._save_breaker(task, b)
            return True

    def step(self, task: str, token: int, action, observation, is_error: bool = False,
             cost: float = 0.0, tokens: int = 0) -> Act:
        """Report one tool call. The answer is binding: ESCALATE parks the task."""
        text = redact(observation if isinstance(observation, str) else canonical(observation))
        extra = {"observation": text}
        if len(text) > 4000:                    # keep the raw trace, out of line
            extra = {"observation": text[:2000] + "\n[...]\n" + text[-2000:], "blob": self._store("blobs", text)}
        with self.tasks.tx():
            self.tasks.live(task, token)
            b = self.breaker(task)
            act = b.on_step(action, observation, is_error, cost, tokens)
            self._save_breaker(task, b)
            self.events.append("step", task=task, token=token, action=redact(action), error=bool(is_error), cost=cost,
                               tokens=tokens, act=act.name, why="" if act is Act.CONTINUE else b.reason, **extra)
            if act is Act.ESCALATE:
                self._park(task, b.reason)
        return act

    def fail(self, task: str, token: int, reason: str) -> str:
        """The attempt produced nothing that could be tested. Costs one try."""
        require(_text(reason), "say what went wrong")
        with self.tasks.tx():
            require(self.tasks.finish(task, token, ok=False, reason=reason), "the lease was lost", StaleLease)
            b = self.breaker(task)
            b.stop_clock()
            self._save_breaker(task, b)
            self.spend.orphan(task)
            self._remember_failure(task, reason)
        self.events.append("fail", task=task, token=token, reason=reason)
        return self.tasks.row(task)["state"]

    def reserve(self, task: str, token: int, key: str, payload, cost: float = 0.0, tokens: int = 0,
                kind: str = "call") -> Reservation:
        r = self.spend.reserve(task, token, key, payload, cost, tokens, kind)
        if r.status == "new":
            self.events.intent(key, kind, task=task, token=token, payload=digest(payload))
        return r

    def settle(self, key: str, payload, cost: float, tokens: int, receipt: str) -> Act:
        """Overspend is recorded in full, frees the reservation and escalates."""
        with self.tasks.tx():
            task, over, fresh = self.spend.settle(key, payload, cost, tokens, receipt)
            b = self.breaker(task)
            act = b.charge(cost, tokens) if fresh else Act.CONTINUE
            self._save_breaker(task, b)
            row = self.tasks.row(task)
        if fresh:
            self.events.result(key, "settled", task=task, cost=cost, tokens=tokens, receipt=receipt, over=over)
        if not over and act is not Act.ESCALATE:
            return Act.CONTINUE
        if row["state"] == "leased":
            self._park(task, b.reason or "a call cost more than its reserved ceiling")
        return Act.ESCALATE

    def void(self, key: str, reason: str) -> None:
        require(_text(reason), "say how you know it never ran")
        self.spend.void(key)
        self.events.result(key, "void", reason=reason)

    def submit(self, task: str, token: int, tip: str, handoff: Mapping | None = None) -> str:
        """Freeze the commit to land and store the notes the next worker needs."""
        notes = dict(handoff or {})
        require(set(notes) <= HANDOFF_KEYS, f"handoff fields are {sorted(HANDOFF_KEYS)}; transcripts are not accepted")
        require(len(canonical(notes)) <= 16_384, "handoff is too long; store detail as evidence and cite it")
        commit = self._commit(tip)
        with self.tasks.tx():
            self.tasks.live(task, token)
            self.tasks._set(task, tip=commit)
            for f in notes.get("failed_approaches", []):
                self._remember_failure(task, f)
            for d in notes.get("discoveries", []):
                require(isinstance(d, Mapping) and _text(d.get("text")) and d.get("scope") and _text(d.get("evidence")),
                        "a discovery needs text, scope and evidence")
                for s in d["scope"]:
                    resource(s)
                self.tasks.put("discoveries", self.tasks.get("discoveries", []) + [
                    {"task": task, "text": d["text"][:400], "scope": list(d["scope"]), "evidence": d["evidence"]}])
            self.tasks.put(f"notes:{task}", {k: notes[k] for k in ("open_risks", "next") if k in notes})
        self.events.append("submit", task=task, token=token, tip=commit, notes=notes)
        return commit

    def _remember_failure(self, task: str, note) -> None:
        key = f"failed:{task}"
        self.tasks.put(key, (self.tasks.get(key, []) + [str(note)[:600]])[-20:])

    def handover(self, task: str, token: int, worker: str, reason: str) -> Claim:
        """Move a task to another provider: fences the old worker, keeps every budget."""
        with self.tasks.tx():
            row = self.tasks.live(task, token)
            worn_out = row["handoffs"] >= self.MAX_HANDOFFS
            if worn_out:
                self._park(task, f"{row['handoffs']} provider handoffs without landing")
            else:
                c = self.tasks.handover(task, token, worker)
                self.spend.orphan(task)
        require(not worn_out, f"{task} was handed over too often and now waits for a person")
        self.events.append("handover", task=task, token=c.token, worker=worker, previous=row["owner"], reason=reason)
        return c

    def packet(self, task: str) -> dict:
        """Everything a fresh worker needs. Built from stored facts, never from a transcript."""
        row = self.tasks.row(task)
        planned = {t["id"]: t.get("brief", "") for t in self.contract["tasks"]}
        landed = {r["id"] for r in self.tasks.rows() if r["state"] == "landed"}
        shared = [d for d in self.tasks.get("discoveries", [])
                  if d["task"] in landed and d["task"] != task and overlaps(d["scope"], row["owns"])]
        steps = [{k: e[k] for k in ("seq", "kind", "error", "act", "why", "status", "worker", "reason") if e.get(k) not in (None, "")} |
                 ({"action": scrub(canonical(e["action"]))[:200]} if "action" in e else {})
                 for e in self.events.read() if e.get("task") == task and e["kind"] in ("step", "landing", "handover")]
        return {"kind": "task_packet", "schema": SCHEMA, "project": self.contract["project"],
                "contract": digest(self.contract), "goal": self.contract["goal"], "spec": self.contract.get("spec", ""),
                "task": task, "brief": self.tasks.get(f"brief:{task}", planned.get(task, "")), "base": self.head(),
                "assertions": [a for a in self.contract["assertions"] if a["id"] in row["assertions"]],
                "may_change": row["owns"], "must_not_change": self.contract["protected"], "submitted": row["tip"],
                "tries_left": self.tasks.max_tries - row["tries"], "remaining": self.breaker(task).remaining(),
                "failed_approaches": self.tasks.get(f"failed:{task}", []), "notes": self.tasks.get(f"notes:{task}", {}),
                "guidance": self.tasks.get(f"guidance:{task}", []),
                "unknown_effects": self.spend.unknown_effects(task), "discoveries": shared[-8:], "recent": steps[-15:]}

    # -- people
    def _park(self, task: str, reason: str) -> dict:
        with self.tasks.tx():
            self.tasks._set(task, state="escalated", reason=reason)
            b = self.breaker(task)
            b._escalate(reason)
            self._save_breaker(task, b)
            return self._ask(task, reason)

    def _ask(self, task: str, reason: str) -> dict:
        """Logged before the transaction ends: after a crash a question may repeat, never vanish."""
        n = self.tasks.get("escalations", 0) + 1
        self.tasks.put("escalations", n)
        self.events.append("escalate", id=f"E{n}", task=task, reason=reason)
        return {"id": f"E{n}", "task": task, "reason": reason}

    def ask_about_dead_tasks(self) -> list:
        """A task that used up its tries stops quietly. Turn each into one question for a person."""
        with self.tasks.tx():
            self._reap()
            dead = [r for r in self.tasks.rows() if r["state"] == "poisoned" and self.tasks.get(f"asked:{r['id']}") != r["token"]]
            for r in dead:
                self.tasks.put(f"asked:{r['id']}", r["token"])
            return [self._ask(r["id"], f"{r['tries']} tries failed. Last: {r['reason']}") for r in dead]

    def escalate(self, task: str, token: int, reason: str) -> dict:
        """Stop work, stop the clock, ask a person."""
        require(_text(reason), "say what needs deciding")
        with self.tasks.tx():
            self.tasks.live(task, token)
            return self._park(task, reason)

    def resume(self, task: str, approver: str, note: str = "", *, steps: int = 0, tokens: int = 0,
               cost: float = 0.0, seconds: float = 0.0) -> None:
        """Only for a person. Never expose this to a model-facing client.
        The note is put in front of the next worker, word for word."""
        require(_text(approver), "resume needs a named approver")
        with self.tasks.tx():
            b = self.breaker(task)
            b.resume(steps=steps, tokens=tokens, cost=cost, seconds=seconds)
            self.tasks.resume(task)
            self._save_breaker(task, b)
            self.spend.grant(cost, tokens)
            if note:
                self.tasks.put(f"guidance:{task}", (self.tasks.get(f"guidance:{task}", []) + [note[:2000]])[-3:])
        self.events.append("resume", task=task, approver=approver, note=note, steps=steps, tokens=tokens,
                           cost=cost, seconds=seconds)

    def add_task(self, spec: Mapping, by: str) -> None:
        """Repair work found during a run. It can only prove assertions already approved."""
        validate_task(spec, {a["id"] for a in self.contract["assertions"]})
        with self.tasks.tx():
            require(spec["id"] not in {r["id"] for r in self.tasks.rows()}, f"{spec['id']} already exists")
            self.tasks.add(spec["id"], depends_on=spec.get("depends_on", ()), owns=spec["owns"],
                           assertions=spec["assertions"], priority=spec.get("priority", 0))
            self.tasks.put(f"brief:{spec['id']}", spec.get("brief", ""))
        self.events.append("add_task", by=by, spec=dict(spec))

    # -- verification
    def _commit(self, name: str) -> str:
        require(_text(name), "no commit to land")
        r = git(self.repo, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}", check=False)
        require(r.returncode == 0, f"not a commit in this repository: {name}")
        return r.stdout.strip()

    @contextlib.contextmanager
    def lander(self, timeout: float = 1800.0):
        """One landing at a time per repository, whichever state directory asks."""
        if self._holding:
            yield
            return
        common = git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
        with file_lock(os.path.join(common, "harness-land.lock"), timeout):
            self._holding = True
            try:
                yield
            finally:
                self._holding = False

    @contextlib.contextmanager
    def _checkout(self, commit: str):
        """A disposable clone. It shares objects, so it is quick, and has no remote,
        so nothing a gate does in it can reach the real branches by accident."""
        work = Path(tempfile.mkdtemp(prefix=f"hv2-{os.getpid()}-")).resolve()   # short: macOS caps socket paths at 104
        try:
            clone = work / "tree"
            git(work, "clone", "-q", "--shared", "--no-checkout", str(self.repo), str(clone))
            git(clone, "remote", "remove", "origin")
            git(clone, "checkout", "-q", "--detach", commit)
            yield clone
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _store(self, folder: str, text: str) -> str:
        name = hashlib.sha256(text.encode()).hexdigest()
        path = self.dir / folder / f"{name}.txt"
        if not path.exists():
            atomic_write(path, text)
        return str(path)

    def _run_gate(self, gate: Gate, clone: Path, commit: str, required: Iterable[str]) -> tuple:
        """({id: (ok, evidence path)}, reason it cannot be trusted). Fails closed."""
        required = tuple(sorted(required))
        scratch = clone.parent / "scratch"
        scratch.mkdir(exist_ok=True)
        try:
            raw = dict(gate(GateContext(clone, commit, required, scratch, gate_env(scratch))))
        except Exception as exc:                # a broken gate proves nothing
            return {}, f"gate error: {type(exc).__name__}: {exc}"
        if git(clone, "rev-parse", "HEAD").stdout.strip() != commit:
            return {}, "gate moved HEAD"
        left = tree_changes(clone, commit, scratch, self.contract["scratch"])
        if left:
            return {}, f"gate changed or left files: {left[:10]}"
        if set(raw) != set(required):
            return {}, f"incomplete gate results: missing {sorted(set(required) - set(raw))}, extra {sorted(set(raw) - set(required))}"
        results = {}
        for aid, value in raw.items():
            try:
                ok, output = value
            except (TypeError, ValueError):
                return {}, f"malformed result for {aid}"
            if type(ok) is not bool or not _text(output):
                return {}, f"malformed or empty result for {aid}"
            results[aid] = (ok, self._store("evidence", f"assertion {aid}\ncommit {commit}\ngate "
                                                        f"{getattr(gate, 'version', '?')}\nok {ok}\n\n{output}\n"))
        return results, ""

    def _required(self, row: dict) -> set:
        """The task's own checks, the invariants, and everything that already landed."""
        done = [r["assertions"] for r in self.tasks.rows() if r["state"] == "landed"]
        return set(row["assertions"]).union(self.contract["invariants"], *done)

    def _evaluate(self, row: dict, tip: str, gate: Gate) -> _Outcome:
        base = self.head()
        fork = git(self.repo, "merge-base", base, tip, check=False).stdout.strip()
        if not fork:
            return _Outcome("rejected", "the branch shares no history with the target")
        changed = [p for p in git(self.repo, "diff", "--name-only", "--no-renames", "-z", fork, tip).stdout.split("\0") if p]
        if not changed:
            return _Outcome("rejected", "nothing to land")
        outside = [p for p in changed if not covers(row["owns"], p)]
        if outside:
            return _Outcome("rejected", f"outside the task's scope: {outside[:10]}")
        guarded = [p for p in changed if covers(self.contract["protected"], p)]
        if guarded:
            return _Outcome("rejected", f"protected files changed: {guarded[:10]}")
        with self._checkout(base) as clone:
            merge = git(clone, "merge", "--no-ff", "--no-edit", "-q", "-m", f"land {row['id']}", tip, check=False)
            if merge.returncode:
                files = [f for f in git(clone, "diff", "--name-only", "--diff-filter=U", "-z").stdout.split("\0") if f]
                return _Outcome("conflict", f"merge conflict in {files}" if files else f"merge failed: {merge.stderr[:300]}")
            candidate = git(clone, "rev-parse", "HEAD").stdout.strip()
            results, problem = self._run_gate(gate, clone, candidate, self._required(row))
            failed = sorted(a for a, (ok, _) in results.items() if not ok)
            if problem or failed:
                detail = problem or f"failed {failed}; see {[results[a][1] for a in failed]}"
                if fork != base and self._passes_alone(row, tip, gate):
                    return _Outcome("conflict", f"green alone, red after merging what landed since: {detail}")
                return _Outcome("rejected", detail)
            git(self.repo, "fetch", "-q", "--no-tags", "--no-write-fetch-head", str(clone),
                f"+HEAD:refs/harness/candidates/{self.tag}/{row['id']}")
        return _Outcome("candidate", "", base, candidate, {a: ev for a, (_, ev) in results.items()})

    def _passes_alone(self, row: dict, tip: str, gate: Gate) -> bool:
        """Was it this change or the combination? Decides who pays for the failure."""
        with self._checkout(tip) as clone:
            results, problem = self._run_gate(gate, clone, tip, row["assertions"])
        return not problem and all(ok for ok, _ in results.values())

    def _target_free(self) -> None:
        blocks = git(self.repo, "worktree", "list", "--porcelain").stdout.split("\n\n")
        used = [b.splitlines()[0][9:] for b in blocks if f"branch {self.ref}" in b.splitlines()]
        require(not used, f"{self.contract['main']} is checked out in {used}; landing would leave that tree stale. "
                          "Switch it to another branch or use a dedicated integration branch")

    def verify(self, task: str, token: int, tip: str | None = None, gate: Gate | None = None) -> Landing:
        """Dry run of a landing. Changes no counters and no branch."""
        row, gate = self.tasks.live(task, token), gate or self.gate
        self.tasks.heartbeat(task, token, getattr(gate, "seconds", 1800) + 120)     # testing is not idling
        out = self._evaluate(row, self._commit(tip or row["tip"]), gate)
        if self.tasks.heartbeat(task, token):
            self.tasks._set(task, expires=self.clock() + Tasks.LEASE)
        self.events.append("verify", task=task, token=token, status=out.status, detail=out.detail)
        return Landing("green" if out.status == "candidate" else out.status, out.detail or out.candidate)

    # -- landing
    def land(self, task: str, token: int, tip: str | None = None, gate: Gate | None = None,
             lock_timeout: float = 1800.0) -> Landing:
        """Merge onto the current target, test that exact commit, move the branch."""
        began = time.monotonic()
        waited = 0.0
        try:
            row = self.tasks.row(task)
            interrupted = row["state"] == "publishing" and row["token"] == token
            if not interrupted:
                self.tasks.live(task, token)
                self._target_free()
                self.tasks.heartbeat(task, token, lock_timeout + 60)    # queueing is not idling
            with self.lander(lock_timeout):
                waited = time.monotonic() - began
                out = Landing("prepared", "") if interrupted else self.prepare(task, token, tip, gate)
                if out.status == "prepared":
                    out = self.publish(task)
        except StaleLease as exc:
            out = Landing("stale", str(exc))
        except LanderBusy as exc:
            out = Landing("busy", str(exc))
        self.events.append("landing", task=task, token=token, status=out.status, detail=out.detail,
                           waited=round(waited, 3), seconds=round(time.monotonic() - began, 3))
        return out

    def prepare(self, task: str, token: int, tip: str | None = None, gate: Gate | None = None) -> Landing:
        """First half of land(): build and test the candidate, then record the intent."""
        gate = gate or self.gate
        row = self.tasks.live(task, token)
        tip = self._commit(tip or row["tip"])
        self.tasks.heartbeat(task, token, getattr(gate, "seconds", 1800) * 2 + 120)
        out = self._evaluate(row, tip, gate)
        with self.tasks.tx():
            self.tasks.live(task, token)        # the gate may have outlasted the lease
            if out.status == "candidate":
                self.tasks.publishing(task, token, base=out.base, tip=tip, candidate=out.candidate,
                                      proof=canonical(out.proof), seal=self._seal(row, out.base, tip, out.candidate, out.proof))
                return Landing("prepared", out.candidate)
            if out.status == "conflict" and tip != row["conflict_tip"]:
                self.tasks._set(task, conflict_tip=tip)
                self.tasks.retry(task, out.detail)
                return Landing("conflict", out.detail)
            state = self.tasks.reject(task, token, out.detail)
            self._remember_failure(task, out.detail)
        return Landing("poisoned" if state == "poisoned" else "rejected", out.detail)

    def _seal(self, row, base, tip, candidate, proof) -> str:
        content = {a: hashlib.sha256(Path(p).read_bytes()).hexdigest() for a, p in proof.items()}
        return digest([digest(self.contract), row["id"], base, tip, candidate, content])

    def publish(self, task: str, lock_timeout: float = 1800.0) -> Landing:
        """Second half of land(), and the crash recovery path. Always leaves 'publishing'."""
        with self.lander(lock_timeout):
            row = self.tasks.row(task)
            require(row["state"] == "publishing", f"{task} has no authorized landing")
            base, candidate, proof = row["base"], row["candidate"], row["proof"]
            try:
                sound = self._seal(row, base, row["tip"], candidate, proof) == row["seal"]
            except OSError:
                sound = False
            if not sound:
                self._park(task, "evidence changed between the gate and the landing")
                return Landing("escalated", "evidence changed between the gate and the landing")
            key = idempotency_key(self.contract["project"], "publish", task, candidate)
            self.events.intent(key, "publish", task=task, base=base, candidate=candidate)
            if self.head() == base:
                git(self.repo, "update-ref", self.ref, candidate, base, check=False)
            if not self._ancestor(candidate, self.head()):
                self.tasks.retry(task, "the target moved before this landed")
                self.events.result(key, "retry", task=task)
                return Landing("retry", "the target moved before this landed; land again, no rework needed")
            results = {a: (True, ev) for a, ev in proof.items()}
            with self.tasks.tx():
                led = self.ledger()                 # proof for this unit; only audit() proves the contract
                led.record_unit(task, results, candidate)
                self.tasks.put("ledger", led.to_dict())
                self.tasks.landed(task, candidate)
                b = self.breaker(task)
                b.on_session_end(len(results))
                self._save_breaker(task, b)
            self.events.result(key, "landed", task=task, commit=candidate)
            git(self.repo, "update-ref", "-d", f"refs/harness/candidates/{self.tag}/{task}", check=False)
            self._export()
            return Landing("landed", candidate)

    def recover(self) -> dict:
        """Run at startup. Finishes or releases every interrupted landing."""
        self._reap()
        with self.lander():
            landings = {r["id"]: self.publish(r["id"]).status for r in self.tasks.rows() if r["state"] == "publishing"}
            for d in Path(tempfile.gettempdir()).glob("hv2-*-*"):
                try:
                    os.kill(int(d.name.split("-")[1]), 0)
                except (ProcessLookupError, ValueError):
                    shutil.rmtree(d, ignore_errors=True)
                except PermissionError:
                    pass
        report = {"landings": landings, "unknown_effects": self.spend.unknown_effects()}
        self.events.append("recover", **report)
        self._export()
        return report

    # -- completion
    def baseline(self, gate: Gate | None = None) -> dict:
        """Which checks already hold before any work. A new behaviour whose check passes
        now is not tested by that check. Changes nothing."""
        head = self.head()
        with self._checkout(head) as clone:
            results, problem = self._run_gate(gate or self.gate, clone, head, {a["id"] for a in self.contract["assertions"]})
        out = {"head": head, "holds": sorted(a for a, (ok, _) in results.items() if ok),
               "fails": sorted(a for a, (ok, _) in results.items() if not ok), "problem": problem}
        self.events.append("baseline", **out)
        return out

    def audit(self, gate: Gate | None = None) -> Landing:
        """Re-prove the whole contract at the current head. Units landing one by one
        never add up to this on their own."""
        with self.lander():
            waiting = [r["id"] for r in self.tasks.rows() if r["state"] != "landed"]
            if waiting:
                return Landing("unfinished", f"not landed: {waiting}")
            head = self.head()
            everything = {a["id"] for a in self.contract["assertions"]}
            with self._checkout(head) as clone:
                results, problem = self._run_gate(gate or self.gate, clone, head, everything)
            with self.tasks.tx():
                led = self.ledger()
                if problem:
                    led.revoke()
                else:
                    led.record(results, head, expect=everything)
                self.tasks.put("ledger", led.to_dict())
            failed = sorted(a for a, (ok, _) in results.items() if not ok)
            out = Landing("failed", problem or f"failed {failed}") if problem or failed else Landing("done", head)
            self.events.append("audit", status=out.status, detail=out.detail, head=head)
            self._export()
            return out

    def complete(self) -> bool:
        """True only for the exact commit on which the last whole-run audit passed."""
        return all(r["state"] == "landed" for r in self.tasks.rows()) and self.ledger().done(self.head())

    def status(self) -> dict:
        self._reap()
        rows = self.tasks.rows()
        led = self.ledger()
        dead = {r["id"] for r in rows if r["state"] == "poisoned"}
        return {"project": self.contract["project"], "head": self.head(), "complete": self.complete(),
                "counts": dict(Counter(r["state"] for r in rows)), "spend": self.spend.totals(),
                "unknown_effects": self.spend.unknown_effects(),
                "blocked": [r["id"] for r in rows if r["state"] == "open" and dead & set(r["depends_on"])],
                "tasks": [{k: r[k] for k in ("id", "state", "owner", "token", "tries", "rebase_retries", "handoffs", "reason")}
                          | {"landed": led.unit_landed(r["id"]), "remaining": self.breaker(r["id"]).remaining()}
                          for r in rows]}


if __name__ == "__main__":
    print(f"harness_core v2, schema {SCHEMA}, Python {sys.version.split()[0]}, SQLite {sqlite3.sqlite_version}")
