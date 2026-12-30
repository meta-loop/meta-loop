"""Switch off every safety check, one at a time, and see whether the tests notice.

    python3 mutation_audit.py harness_core.py test_harness_core.py [--jobs N] [--json out.json] [--only guard]

Needs pytest. Works on a copy; the original files are never touched.

Four kinds of mutant:
  guard     a require(...) call that no longer raises
  clause    one part of a compound condition in a require or an if is ignored
  branch    an if statement whose body never runs
  boundary  < becomes <=, >= becomes >, and so on

Run it once with --control 4 first: unchanged copies must survive, or a kill means nothing.
A mutant is killed when at least one test fails or hangs. A survivor is a check
nobody would miss if it broke. Survivors that cannot change behaviour are listed in
EQUIVALENT with the reason, and are reported separately, never hidden.
"""
from __future__ import annotations

import argparse
import ast
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# (module, function, kind, start of the mutated text) -> why no test can tell the difference
EQUIVALENT: dict = {}
_here = Path(__file__).with_name("mutation_equivalents.json")
if _here.exists():
    EQUIVALENT = {tuple(x["key"]): x["why"] for x in json.loads(_here.read_text())}


# ---------------------------------------------------------------- which tests reach which function

_target = os.environ.get("MUTATION_TARGET")
if _target:                                     # loaded as a pytest plugin for the mapping run
    import pytest
    _seen: dict = defaultdict(set)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(item, nextitem):
        names = set()

        def profile(frame, event, arg):
            if event == "call" and frame.f_code.co_filename == _target:
                names.add(frame.f_code.co_firstlineno)
        sys.setprofile(profile)
        began = time.time()
        yield
        sys.setprofile(None)
        _seen[item.nodeid] = [sorted(names), time.time() - began]

    def pytest_sessionfinish(session):
        Path(os.environ["MUTATION_MAP"]).write_text(json.dumps(_seen))


# ---------------------------------------------------------------- mutants

FLIP = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt}


def mutants(source: str):
    """Yields (function, first line of it, line, kind, original text, mutated source)."""
    tree = ast.parse(source)
    parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}

    def home(node):
        chain = []
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.Lambda)):
                chain.append(node)
        named = [n for n in chain if isinstance(n, ast.FunctionDef)]
        return named[0] if named else None

    def build(node, new):
        """The source with one expression replaced, keeping every other line as it was."""
        lines = source.encode().split(b"\n")
        a, b = node.lineno - 1, node.end_lineno - 1
        text = b"(" + ast.unparse(new).encode() + b")"
        lines[a:b + 1] = [lines[a][:node.col_offset] + text + lines[b][node.end_col_offset:]]
        out = b"\n".join(lines).decode()
        ast.parse(out)
        return out

    def clauses(test):
        """Each part of an and/or, however deeply nested."""
        for n in ast.walk(test):
            if isinstance(n, ast.BoolOp):
                for i, v in enumerate(n.values):
                    slim = copy.deepcopy(n)
                    slim.values.pop(i)
                    yield n, v, slim if len(slim.values) > 1 else slim.values[0]

    for node in ast.walk(tree):
        tests = []
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "require":
            f = home(node)
            if f is None or f.name == "require":
                continue
            yield f, node.lineno, "guard", ast.unparse(node.args[0]), build(node.args[0], ast.Constant(True))
            tests.append(node.args[0])
        elif isinstance(node, ast.If) and home(node) is not None and home(node).name != "require":
            yield home(node), node.lineno, "branch", ast.unparse(node.test), build(node.test, ast.Constant(False))
            tests.append(node.test)
        for test in tests:
            for whole, part, slim in clauses(test):
                yield home(node), node.lineno, "clause", ast.unparse(part), build(whole, slim)
        if isinstance(node, ast.Compare) and home(node) is not None and type(node.ops[0]) in FLIP:
            new = copy.deepcopy(node)
            new.ops[0] = FLIP[type(node.ops[0])]()
            yield home(node), node.lineno, "boundary", ast.unparse(node), build(node, new)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("module"), ap.add_argument("tests")
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 2)
    ap.add_argument("--json"), ap.add_argument("--only")
    ap.add_argument("--timeout", type=float, default=120)
    ap.add_argument("--control", type=int, default=0, help="run N unchanged copies instead; all must survive")
    ap.add_argument("--part", default="1/1", help="e.g. 2/6: every sixth mutant, for machines with a time limit")
    a = ap.parse_args()
    module, tests = Path(a.module).resolve(), Path(a.tests).resolve()
    source = module.read_text(encoding="utf-8")
    temp = Path(tempfile.mkdtemp(prefix="mutants-"))

    def copy_to(name):
        d = temp / name
        shutil.copytree(module.parent if name == "base" else base, d, ignore=shutil.ignore_patterns(".*", "__pycache__", "results", "*.md"))
        return d

    def pytest_run(d, args, env=None, timeout=None):
        return subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", *args], cwd=d,
                              capture_output=True, text=True, timeout=timeout, env={**os.environ, **(env or {})})

    base = copy_to("base")                      # frozen: edits made meanwhile do not leak in
    shutil.copy(__file__, base / "mutation_audit.py")
    r = pytest_run(base, ["-p", "mutation_audit", tests.name],
                   {"MUTATION_TARGET": str(base / module.name), "MUTATION_MAP": str(temp / "map.json"), "PYTHONPATH": str(base)})
    if r.returncode:
        print(r.stdout[-3000:], "\nThe suite must be green before an audit means anything.")
        return 2
    reach = json.loads((temp / "map.json").read_text())
    slow = [t for t in reach if re.search("process|crash|storm|killed|pipes", t)]     # work done in child processes

    def pick(f):
        hit = [t for t, (lines, _) in reach.items() if f.lineno in lines or any(d.lineno in lines for d in f.decorator_list)]
        return sorted(hit, key=lambda t: reach[t][1]) + [t for t in slow if t not in hit]

    part, parts = map(int, a.part.split("/"))
    jobs = [m for m in mutants(source) if not a.only or m[2] == a.only][part - 1::parts]

    def run(numbered):
        n, (f, line, kind, text, mutated) = numbered
        d = copy_to(f"m{n}")
        (d / module.name).write_text(mutated, encoding="utf-8")
        try:
            chosen, out = pick(f), "survived"
            for part in (chosen[:25], chosen[25:]):         # the quick tests settle most of them
                if part and pytest_run(d, ["-x", *part], timeout=a.timeout).returncode:
                    out = "killed"
                    break
        except subprocess.TimeoutExpired:
            out = "killed (hang)"
        shutil.rmtree(d, ignore_errors=True)
        print(f"{n + 1}/{len(jobs)} {out} {kind} {f.name}:{line} {text[:90]!r}", file=sys.stderr, flush=True)
        return dict(function=f.name, line=line, kind=kind, text=" ".join(text.split())[:160], result=out)

    # Control: unchanged copies go through the same procedure, side by side. If one of them
    # is "killed", the suite is flaky under load and every kill below would be worthless.
    everything = argparse.Namespace(name="control", lineno=-1, decorator_list=[])
    slow[:] = [*[t for t in reach if t not in slow], *slow] if a.control else slow
    with ThreadPoolExecutor(a.jobs) as pool:
        control = list(pool.map(run, ((-1 - i, (everything, 0, "control", "unchanged", source)) for i in range(a.control))))
    if any(r["result"] != "survived" for r in control):
        print("INVALID: an unchanged copy failed. The suite is not stable enough to audit.")
        return 2
    if a.control:
        print(f"control: {a.control} unchanged copies survived the whole suite")
        return 0

    began = time.time()
    with ThreadPoolExecutor(a.jobs) as pool:
        results = list(pool.map(run, enumerate(jobs)))
    shutil.rmtree(temp, ignore_errors=True)

    def why(r):
        return next((w for (m, fn, k, t), w in EQUIVALENT.items() if (m, fn, k) == (module.name, r["function"], r["kind"])
                     and r["text"].startswith(t)), None) if r["result"] == "survived" else None
    for r in results:
        if w := why(r):
            r.update(result="equivalent", why=w)
    print(f"{module.name}: {len(results)} mutants in {time.time() - began:.0f} s, Python {sys.version.split()[0]}")
    total = Counter()
    for kind in ("guard", "clause", "branch", "boundary"):
        c = Counter("killed" if r["result"].startswith("killed") else r["result"] for r in results if r["kind"] == kind)
        total += c
        if n := sum(c.values()):
            print(f"  {kind:9} {c['killed']:4} of {n:4} killed   {c['survived']:3} survived   {c['equivalent']:3} equivalent")
    n = sum(total.values())
    print(f"  {'all':9} {total['killed']:4} of {n:4} killed = {100 * total['killed'] / max(1, n):.1f}% raw, "
          f"{100 * total['killed'] / max(1, n - total['equivalent']):.1f}% without equivalents")
    for r in results:
        if r["result"] == "survived":
            print(f"  SURVIVED {r['kind']:8} line {r['line']:4} {r['function']}: {r['text'][:120]}")
    if a.json:
        Path(a.json).write_text(json.dumps(results, indent=1))
    return 0 if not total["survived"] else 1


if __name__ == "__main__":
    sys.exit(main())
