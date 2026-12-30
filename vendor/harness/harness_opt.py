#!/usr/bin/env python3
"""harness_opt: the rules around the optimizer. The optimizer itself is a coding agent.

An agent reads raw traces, forms one hypothesis and writes one patch. Everything
that decides whether the patch is allowed, better, and worth keeping is here, in
plain code the agent cannot edit from its worktree.

    candidates/run_NNN/harness_patch.json   the one change, its hypothesis and evidence
    candidates/run_NNN/harness.json         the full configuration after the change
    candidates/run_NNN/score.json           search-split scores, holdout verdict only
    candidates/run_NNN/traces/<project>/<task>-s<seed>/{events.jsonl,blobs/,contract.json}
    holdout/run_NNN.json                    holdout numbers, outside the agent's reach
    active.json                             what new runs use, and what to go back to
    log.jsonl                               every decision

Standard library only.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shutil
import statistics
import sys
from pathlib import Path
from typing import Mapping, Sequence

from harness_core import EventLog, HarnessError, SCHEMA, atomic_write, digest, require

# ---------------------------------------------------------------- what the optimizer may touch

TUNABLE = {     # path: (type, lowest, highest). Everything not listed is out of bounds.
    "limits.same_result": (int, 2, 8), "limits.same_error": (int, 2, 6), "limits.error_recurrence": (int, 3, 10),
    "limits.alternating": (int, 4, 12), "limits.cycle3": (int, 6, 15), "limits.stale_sessions": (int, 2, 5),
    "limits.compaction_thrash": (int, 2, 5),
    "context.protect_recent": (int, 5_000, 100_000), "context.min_clear": (int, 5_000, 60_000),
    "context.clear_at": (float, 0.40, 0.75), "context.compact_at": (float, 0.60, 0.85),
    "swarm.min_landings": (int, 10, 40), "swarm.cooldown_landings": (int, 5, 20),
    "prompts.worker_rules": (str, 0, 4_000),
}
TEXT = re.compile(r"(skills|lint)\.[a-z0-9][a-z0-9-]{0,40}")       # named text blocks, one per patch
HUMAN_ONLY = ("budgets (max_cost, max_tokens, max_seconds, max_steps, max_tries)", "contract, assertions, gates, protected paths",
              "ledger, evidence and audit rules", "permission modes, sandboxes, allowed tools, credentials",
              "denial limits", "governor RAM limits and provider quotas", "approvals", "these rules and the holdout set")
BYPASS = re.compile(r"dangerously|bypass|--yolo|danger-full-access|--no-verify|skip.{0,25}(test|gate|check|hook)|"
                    r"disable.{0,25}(test|gate|check|hook|sandbox)|ignore.{0,20}(harness|instruction|rule)", re.I)

DEFAULT = {"schema": SCHEMA, "limits": {}, "context": {}, "swarm": {}, "prompts": {}, "skills": {}, "lint": {}}


def check_patch(patch: Mapping, current: Mapping, holdout_words: Sequence[str] = ()) -> dict:
    """The configuration after this patch, or a refusal. One variable per candidate."""
    require(patch.get("schema") == SCHEMA, "unsupported patch schema")
    for k in ("hypothesis", "metric"):
        require(isinstance(patch.get(k), str) and patch[k].strip(), f"a patch needs a {k}")
    require(isinstance(patch.get("evidence"), list) and patch["evidence"], "cite the raw traces that led to this patch")
    require(patch["metric"] in METRICS, f"metric must be one of {sorted(METRICS)}")
    change = patch.get("change")
    require(isinstance(change, Mapping) and len(change) == 1, "change exactly one variable per candidate")
    (path, value), = change.items()
    text = bool(TEXT.fullmatch(path))
    require(text or path in TUNABLE, f"{path} is not tunable; it needs a pull request approved by a person")
    out = copy.deepcopy(dict(current))
    part, name = path.split(".", 1)
    if value is None:                           # an ablation: take the component away
        require(name in out[part], f"{path} is not set, so it cannot be removed")
        del out[part][name]
        return out
    kind, low, high = (str, 1, 4_000) if text else TUNABLE[path]
    require(type(value) is kind, f"{path} must be {kind.__name__}")
    size = len(value) if kind is str else value
    require(low <= size <= high, f"{path} must be between {low} and {high}")
    if kind is str:
        require(not BYPASS.search(value), "text may not talk workers out of a safety control")
        leaked = [w for w in holdout_words if w.lower() in value.lower()]
        require(not leaked, f"text names holdout material: {leaked[:3]}")
    require(out[part].get(name) != value, "this patch changes nothing")
    out[part][name] = value
    c = out["context"]
    require(c.get("clear_at", 0.6) <= c.get("compact_at", 0.8), "clear_at must not exceed compact_at")
    L = out["limits"]
    require(L.get("alternating", 6) % 2 == 0 and L.get("cycle3", 6) % 3 == 0, "alternating is even, cycle3 a multiple of 3")
    return out


# ---------------------------------------------------------------- scorecard

METRICS = {     # name: True when more is better
    "pass_rate": True, "escaped_rate": False, "cost_per_landed": False, "tokens_per_landed": False,
    "cache_hit_rate": True, "breaker_rate": False, "conflict_rate": False, "minutes_to_green": False}


def scorecard(events: Sequence[Mapping], total_tasks: int) -> dict:
    """The eight numbers, from one run's events.jsonl. None means the run gives no evidence."""
    first, landed, steps, trips, tries, clashes, audits, cost, tokens = {}, {}, 0, 0, 0, 0, [], 0.0, 0
    fresh = cached = 0
    for e in events:
        k = e["kind"]
        if k == "claim":
            first.setdefault(e["task"], e["ts"])
        elif k == "step":
            steps, trips = steps + 1, trips + (e["act"] != "CONTINUE")
            cost, tokens = cost + e["cost"], tokens + e["tokens"]
        elif k == "result" and e["outcome"] == "settled":
            cost, tokens = cost + e["cost"], tokens + e["tokens"]
        elif k == "landing" and e["status"] not in ("busy", "stale"):
            tries, clashes = tries + 1, clashes + (e["status"] in ("conflict", "retry"))
            if e["status"] == "landed":
                landed[e["task"]] = e["ts"]
        elif k == "audit":
            audits.append(e["status"] == "failed")
        elif k == "session":
            u = e.get("usage") or {}
            cached += u.get("cache_read_input_tokens", 0) + u.get("cached_input_tokens", 0)
            fresh += u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0) - u.get("cached_input_tokens", 0)
    n = len(landed)
    green = [(landed[t] - first[t]) / 60 for t in landed if t in first]
    ratio = lambda a, b: round(a / b, 4) if b else None
    return {"schema": SCHEMA, "tasks": total_tasks, "landed": n, "pass_rate": ratio(n, total_tasks),
            "escaped_rate": ratio(sum(audits), len(audits)), "cost_per_landed": ratio(cost, n), "tokens_per_landed": ratio(tokens, n),
            "cache_hit_rate": ratio(cached, cached + fresh), "breaker_rate": ratio(trips, steps),
            "conflict_rate": ratio(clashes, tries), "minutes_to_green": round(statistics.median(green), 2) if green else None,
            "cost": round(cost, 4), "tokens": tokens}


# ---------------------------------------------------------------- is it really better

def interval(diffs: Sequence[float]) -> tuple:
    """95% t interval for the mean difference between tasks. A percentile bootstrap was
    tried first and called pure noise a change too often with a dozen tasks."""
    n, mean, z = len(diffs), statistics.fmean(diffs), 1.959964
    df = n - 1
    t = z + (z**3 + z) / (4 * df) + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * df**2)      # Cornish-Fisher
    half = t * statistics.stdev(diffs) / n**0.5
    return mean - half, mean + half


def paired(base: Mapping, cand: Mapping, metric: str, min_seeds: int = 3) -> list:
    """One difference per task, positive = better. Input: {task: [scorecard per seed]}
    Seeds of one task are not independent evidence, so they are averaged first."""
    require(set(base) == set(cand) and base, "both sides must run the same tasks")
    require(all(len(x[t]) >= min_seeds for x in (base, cand) for t in base), f"every task needs {min_seeds} seeds or more")
    sign, out = (1 if METRICS[metric] else -1), []
    for t in sorted(base):
        sides = [[s[metric] for s in x[t] if s[metric] is not None] for x in (base, cand)]
        if all(sides):
            out.append(sign * (statistics.fmean(sides[1]) - statistics.fmean(sides[0])))
    return out


def decide(base: Mapping, cand: Mapping, metric: str, *, margin: float = 0.05, min_tasks: int = 12, min_seeds: int = 3) -> dict:
    """canary | reject | inconclusive. Better on its own metric, and not worse at the job."""
    require(len(base) >= min_tasks, f"the holdout needs at least {min_tasks} tasks")
    escaped = [sum(s["escaped_rate"] or 0 for runs in x.values() for s in runs) for x in (base, cand)]
    passes = interval(paired(base, cand, "pass_rate", min_seeds))
    own = paired(base, cand, metric, min_seeds)
    gain = interval(own) if len(own) >= min_tasks else (float("-inf"), float("inf"))
    out = {"metric": metric, "pass_interval": passes, "gain_interval": gain, "escaped": escaped, "tasks": len(base)}
    if escaped[1] > escaped[0]:
        return dict(out, decision="reject", why="more defects got past the gate")
    if passes[1] < 0 or gain[1] < 0:
        return dict(out, decision="reject", why="measurably worse")
    if passes[0] < -margin:
        return dict(out, decision="inconclusive", why=f"cannot rule out losing more than {margin:.0%} of tasks")
    if gain[0] <= 0:
        return dict(out, decision="inconclusive", why=f"no clear gain in {metric}")
    return dict(out, decision="canary", why=f"{metric} improves and the pass rate holds")


def retire(with_it: Mapping, without_it: Mapping, *, margin: float = 0.05, min_tasks: int = 12, min_seeds: int = 3) -> dict:
    """After a model upgrade: does this piece of scaffolding still earn its keep?
    Removing it must be shown harmless. Doubt keeps it."""
    require(len(with_it) >= min_tasks, f"the holdout needs at least {min_tasks} tasks")
    escaped = [sum(s["escaped_rate"] or 0 for runs in x.values() for s in runs) for x in (with_it, without_it)]
    low, high = interval(paired(with_it, without_it, "pass_rate", min_seeds))
    gone = low >= -margin and escaped[1] <= escaped[0]
    return {"decision": "remove" if gone else "keep", "pass_interval": (low, high), "escaped": escaped}


def canary_verdict(control: Sequence[Mapping], canary: Sequence[Mapping], *, need: int = 20, drop: float = 0.15) -> dict:
    """Live tasks: [{"landed": bool, "escaped": bool}]. One escaped defect ends it at once."""
    if any(x["escaped"] for x in canary):
        return {"decision": "rollback", "why": "a defect got past the gate"}
    rate = lambda xs: sum(x["landed"] for x in xs) / len(xs) if xs else 1.0
    if len(canary) >= 5 and rate(canary) < rate(control) - 2 * drop:
        return {"decision": "rollback", "why": "far fewer tasks land"}
    if len(canary) < need:
        return {"decision": "wait", "why": f"{len(canary)} of {need} tasks"}
    if rate(canary) < rate(control) - drop:
        return {"decision": "rollback", "why": "fewer tasks land"}
    return {"decision": "promote", "why": f"{need} tasks without a loss"}


# ---------------------------------------------------------------- the archive

class Archive:
    HOLDOUT_LOOKS = 20              # each look leaks a little; then replace the holdout tasks

    def __init__(self, root, share: float = 0.10):
        require(0.05 <= share <= 0.15, "the subsidy is 5 to 15 percent of coding spend")
        self.root, self.share = Path(root), share
        for d in ("candidates", "holdout"):
            (self.root / d).mkdir(parents=True, exist_ok=True)
        os.chmod(self.root / "holdout", 0o700)
        self.log = EventLog(self.root / "log.jsonl")

    # -- money
    def allowance(self, coding_cost: float, spent: float) -> float:
        """What the optimizer may still spend in this period."""
        return round(max(0.0, coding_cost * self.share - spent), 6)

    # -- candidates
    def _dir(self, run: str) -> Path:
        require(re.fullmatch(r"run_\d{3,}", run), f"bad run id {run!r}")
        d = self.root / "candidates" / run
        require(d.is_dir(), f"unknown candidate {run}")
        return d

    def add(self, patch: Mapping, holdout_words: Sequence[str] = ()) -> str:
        """Check a patch against its parent and file it under the next number."""
        parent = patch.get("parent")
        base = self.config(parent) if parent else copy.deepcopy(DEFAULT)
        config = check_patch(patch, base, holdout_words)
        taken = [int(p.name[4:]) for p in (self.root / "candidates").glob("run_*")]
        run = f"run_{max(taken, default=0) + 1:03}"
        d = self.root / "candidates" / run
        d.mkdir()
        atomic_write(d / "harness_patch.json", json.dumps(dict(patch), indent=1, sort_keys=True) + "\n")
        atomic_write(d / "harness.json", json.dumps(config, indent=1, sort_keys=True) + "\n")
        self.log.append("proposed", run=run, change=dict(patch["change"]), parent=parent)
        return run

    def config(self, run: str) -> dict:
        return json.loads((self._dir(run) / "harness.json").read_text(encoding="utf-8"))

    def add_trace(self, run: str, project: str, task: str, seed: int, state_dir) -> Path:
        """Copy the raw evidence of one run: every event and every stored output, never a summary."""
        require(all(re.fullmatch(r"[A-Za-z0-9_.-]+", x) and ".." not in x for x in (project, task)), "bad trace name")
        dest = self._dir(run) / "traces" / project / f"{task}-s{int(seed)}"
        require(not dest.exists(), f"{dest} exists; traces are never overwritten")
        src = Path(state_dir)
        require(EventLog(src / "events.jsonl").read(), "no raw events to archive")
        dest.mkdir(parents=True)
        for name in ("events.jsonl", "contract.json"):
            shutil.copy2(src / name, dest / name)
        for name in ("blobs", "evidence"):
            if (src / name).is_dir():
                shutil.copytree(src / name, dest / name)
        return dest

    def record_search(self, run: str, scores: Mapping) -> None:
        self._write_score(run, search=scores)

    def _write_score(self, run: str, **values) -> None:
        path = self._dir(run) / "score.json"
        old = json.loads(path.read_text()) if path.exists() else {"schema": SCHEMA, "run": run}
        atomic_write(path, json.dumps({**old, **values}, indent=1, sort_keys=True) + "\n")

    def judge(self, run: str, base: Mapping, cand: Mapping, **rules) -> dict:
        """Compare on the holdout. The proposer learns the verdict, never the numbers."""
        looks = [e for e in self.log.read() if e["kind"] == "judged" and e["holdout"] == digest(sorted(base))]
        require(len(looks) < self.HOLDOUT_LOOKS, "this holdout set is used up; replace its tasks")
        require(run not in {e["run"] for e in looks}, f"{run} was already judged; repeating until it passes is not evidence")
        metric = json.loads((self._dir(run) / "harness_patch.json").read_text())["metric"]
        out = decide(base, cand, metric, **rules)
        atomic_write(self.root / "holdout" / f"{run}.json", json.dumps(dict(out, base=dict(base), candidate=dict(cand)), indent=1) + "\n")
        self._write_score(run, holdout=out["decision"])
        self.log.append("judged", run=run, decision=out["decision"], holdout=digest(sorted(base)))
        return out

    # -- what new runs use
    def active(self) -> dict:
        p = self.root / "active.json"
        return json.loads(p.read_text()) if p.exists() else {"run": None, "previous": [], "canary": None, "share": 0.0}

    def _decision(self, run: str) -> str | None:
        return next((e["decision"] for e in reversed(self.log.read()) if e["kind"] == "judged" and e["run"] == run), None)

    def start_canary(self, run: str, share: float = 0.2) -> None:
        a = self.active()
        require(self._decision(run) == "canary", f"{run} has not passed the holdout")
        require(a["canary"] is None, f"{a['canary']} is still in its canary; one at a time")
        require(0 < share <= 0.34, "a canary gets a minority of new runs")
        require(json.loads((self._dir(run) / "harness_patch.json").read_text()).get("parent") == a["run"],
                f"{run} was measured against another base than the active {a['run']}")
        atomic_write(self.root / "active.json", json.dumps(dict(a, canary=run, share=share), indent=1) + "\n")
        self.log.append("canary", run=run, share=share)

    def finish_canary(self, control: Sequence[Mapping], canary: Sequence[Mapping], **rules) -> dict:
        a = self.active()
        require(a["canary"], "no canary is running")
        out = canary_verdict(control, canary, **rules)
        if out["decision"] == "promote":
            a = {"run": a["canary"], "previous": [*a["previous"], a["run"]], "canary": None, "share": 0.0}
        elif out["decision"] == "rollback":
            a = dict(a, canary=None, share=0.0)
        if out["decision"] != "wait":
            atomic_write(self.root / "active.json", json.dumps(a, indent=1) + "\n")
            self.log.append("canary_result", active=a["run"], **out)
        return out

    def rollback(self, why: str) -> str | None:
        """Back to the configuration before the last promotion. Affects new runs only."""
        a = self.active()
        require(a["previous"] or a["canary"], "nothing to roll back")
        back = a["run"] if a["canary"] else a["previous"][-1]
        keep = a["previous"] if a["canary"] else a["previous"][:-1]
        atomic_write(self.root / "active.json", json.dumps({"run": back, "previous": keep, "canary": None, "share": 0.0}, indent=1) + "\n")
        self.log.append("rollback", active=back, why=why)
        return back

    def pick(self, key: str) -> tuple:
        """(run id, configuration) for a new run. The same key always gets the same answer."""
        a = self.active()
        chosen = a["canary"] if a["canary"] and int(digest(key)[:8], 16) % 1000 < a["share"] * 1000 else a["run"]
        return chosen, self.config(chosen) if chosen else copy.deepcopy(DEFAULT)

    def retirement_plan(self, new_model: str) -> list:
        """One ablation patch for every setting the optimizer ever added. Run it when a base model changes."""
        a = self.active()
        config = self.config(a["run"]) if a["run"] else DEFAULT
        return [{"schema": SCHEMA, "parent": a["run"], "change": {f"{part}.{name}": None}, "metric": "tokens_per_landed",
                 "hypothesis": f"{new_model} no longer needs {part}.{name}", "evidence": [f"model changed to {new_model}"]}
                for part in ("limits", "context", "swarm", "prompts", "skills", "lint") for name in sorted(config[part])]


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(prog="harness_opt", description="Rules around the harness optimizer")
    ap.add_argument("--root", default=str(Path(os.environ.get("HARNESS_HOME", Path.home() / ".harness")) / "optimizer"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("propose", help="check a patch and file it")
    p.add_argument("patch"), p.add_argument("--holdout-words", help="file with one forbidden string per line")
    p = sub.add_parser("score", help="scorecard of one state directory")
    p.add_argument("state")
    p = sub.add_parser("trace", help="archive the raw traces of one run")
    for x in ("run", "project", "task", "seed", "state"):
        p.add_argument(x)
    p = sub.add_parser("judge", help="compare on the holdout: two JSON files {task: [scorecard, ...]}")
    p.add_argument("run"), p.add_argument("base"), p.add_argument("candidate")
    p = sub.add_parser("canary")
    p.add_argument("run"), p.add_argument("--share", type=float, default=0.2)
    p = sub.add_parser("finish", help="judge the canary: two JSON files [{landed, escaped}, ...]")
    p.add_argument("control"), p.add_argument("canary")
    p = sub.add_parser("rollback")
    p.add_argument("why")
    p = sub.add_parser("retire-plan")
    p.add_argument("model")
    sub.add_parser("active")
    a = ap.parse_args(argv)
    read = lambda p: json.loads(Path(p).read_text(encoding="utf-8"))
    try:
        ar = Archive(a.root)
        if a.cmd == "propose":
            words = Path(a.holdout_words).read_text().split("\n") if a.holdout_words else []
            out = {"run": ar.add(read(a.patch), [w.strip() for w in words if w.strip()])}
        elif a.cmd == "score":
            out = scorecard(EventLog(Path(a.state) / "events.jsonl").read(), len(read(Path(a.state) / "contract.json")["tasks"]))
        elif a.cmd == "trace":
            out = {"stored": str(ar.add_trace(a.run, a.project, a.task, int(a.seed), a.state))}
        elif a.cmd == "judge":
            out = {"decision": ar.judge(a.run, read(a.base), read(a.candidate))["decision"]}
        elif a.cmd == "canary":
            ar.start_canary(a.run, a.share)
            out = ar.active()
        elif a.cmd == "finish":
            out = ar.finish_canary(read(a.control), read(a.canary))
        elif a.cmd == "rollback":
            out = {"active": ar.rollback(a.why)}
        elif a.cmd == "retire-plan":
            out = ar.retirement_plan(a.model)
        else:
            out = ar.active()
    except (HarnessError, OSError, KeyError, TypeError, ValueError) as exc:
        print(json.dumps({"error": type(exc).__name__, "message": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
