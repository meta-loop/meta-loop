"""Stand-ins for claude, codex, agy and grok, and a small world to use them in. They cost nothing.
Used by `run --dry-run` and by the tests.

    python -m meta_loop.fake NAME [-o OUT] [--prompt-file FILE] [-p TEXT] [--model M]

$META_LOOP_FAKE is a folder. script.json says what each one does, call by call; the last entry repeats:
    {"claude:council": ["rate_limit", "answer"], "work": [{"files": {"src/a.py": "..."}}]}
calls.log gets one line when a call starts and one when it is done."""
import base64
import json
import os
import re
import secrets
import sys
import tempfile
import time
from pathlib import Path

ROLES = (("Turn a rough brief", "frame"), ("chair of a blind engineering council", "synth"), ("The person answered the plan", "revise"),
         ("This is round 2", "debate"), ("Turn a question about what to do", "question"), ("You look things up on the internet", "search"), ("You check facts on the internet", "check"), ("You lead a goal", "next"), ("You advise one person", "advise"), ("You are an independent reviewer", "review"), ("You are one attempt at one task", "work"))

HEADER = "date,amount\n"
REPO = {
    "README.md": "# Toy\n\nExports and imports months as CSV.\n",
    "src/export.py": 'def write_csv(rows):\n    if not rows:\n        return ""\n    return "date,amount\\n" + "".join(f"{d},{a}\\n" for d, a in rows)\n',
    "src/importer.py": 'def read_csv(text):\n    lines = text.splitlines()[1:]\n    if not lines:\n        raise ValueError("no rows")\n    return [tuple(x.split(",")) for x in lines]\n',
    "tests/existing/test_rows.py": 'import sys\nsys.path.insert(0, "src")\nfrom export import write_csv\nfrom importer import read_csv\nassert read_csv(write_csv([("d", "1")])) == [("d", "1")]\n',
}
EDITS = {
    "export": {"src/export.py": REPO["src/export.py"].replace('    if not rows:\n        return ""\n', ""),
               "tests/test_empty_month.py": 'import sys\nsys.path.insert(0, "src")\nfrom export import write_csv\nassert write_csv([]) == "date,amount\\n"\n'},
    "importer": {"src/importer.py": REPO["src/importer.py"].replace('    if not lines:\n        raise ValueError("no rows")\n', ""),
                 "tests/test_header_only.py": 'import sys\nsys.path.insert(0, "src")\nfrom importer import read_csv\nassert read_csv("date,amount\\n") == []\n'},
    "guide": {"docs/guide.md": "An empty month exports its header.\n", "tests/test_guide.py": 'assert "empty month" in open("docs/guide.md").read()\n'},
}
EDITS["import"] = EDITS["importer"]
PLAN = {
    "goal": "An empty month exports a CSV with only the header row, and existing importers keep working.",
    "checks": [
        {"id": "empty-month", "behavior": "An empty month returns the header line and nothing else", "kind": "new", "cmd": ["python3", "tests/test_empty_month.py"], "timeout_sec": 60},
        {"id": "importer-header-only", "behavior": "The importer accepts a header-only file", "kind": "new", "cmd": ["python3", "tests/test_header_only.py"], "timeout_sec": 60},
        {"id": "existing-suite", "behavior": "Everything that worked before still works", "kind": "regression", "cmd": ["python3", "tests/existing/test_rows.py"], "timeout_sec": 60}],
    "tasks": [
        {"id": "export", "brief": "write_csv writes the header even when rows is empty. Add tests/test_empty_month.py.", "owns": ["src/export.py", "tests/test_empty_month.py"], "depends_on": [], "checks": ["empty-month"]},
        {"id": "importer", "brief": "read_csv returns [] for a header-only file. Add tests/test_header_only.py.", "owns": ["src/importer.py", "tests/test_header_only.py"], "depends_on": ["export"], "checks": ["importer-header-only"]}],
    "protected": ["tests/existing"]}
GOAL = {
    "goal": "Every month can be exported and read again, also an empty one.",
    "done": [{"text": "An empty month exports a file with its header", "check": "empty-month"}, {"text": "An empty month can be read again", "check": "read-empty"},
             {"text": "The guide explains an empty month", "check": ""}],
    "checks": [PLAN["checks"][0], {**PLAN["checks"][1], "id": "read-empty"}, {"id": "guide", "behavior": "The guide speaks about an empty month", "kind": "new", "cmd": ["python3", "tests/test_guide.py"], "timeout_sec": 60}, PLAN["checks"][2]],
    "tasks": [{**PLAN["tasks"][0], "title": "An empty month can be exported"}, {**PLAN["tasks"][1], "id": "import", "title": "An empty month can be read again", "checks": ["read-empty"]},
              {"id": "guide", "title": "The guide explains it", "brief": "Write docs/guide.md and tests/test_guide.py.", "owns": ["docs/guide.md", "tests/test_guide.py"], "depends_on": ["export"], "checks": ["guide"]}],
    "paths": ["src", "tests", "docs"], "test_folders": ["tests"], "protected": ["tests/existing"]}
SPEC = "# Specification\n## 1. Objective and scope\nAn empty month exports the header row.\n## 2. Non-goals\nNo new formats.\n"
META = {"conflict_detected": False, "conflict_summary": "", "decisions": [
    {"id": 1, "title": "Empty month", "options": {"A": "header row only", "B": "no file"}, "default": "A", "why": "importers expect a header"},
    {"id": 2, "title": "Importer", "options": {"A": "return an empty list", "B": "raise"}, "default": "A", "why": "an empty month is normal"}]}
SUMMARY = ("## What you get\nEvery export has the header line, also for a month without entries.\n## What changes for the people who use it\n"
           "An empty month gives them a file they can open.\n## What could go wrong\nSomebody may take an empty file for a mistake.\n")
NOTES = "Agreed: write the header always.\nDisagreed: nothing.\nDecided by me: Reuse the existing writer, because it is tested.\n"
IDEA = ("## What you get\nAn empty month exports a file with the header row.\n## What changes for the people who use it\nWhoever imports the files sees no more errors.\n"
        "## What could go wrong\nAn empty file may look like a mistake.\n## Not included\nNew formats.\n## What I assumed\nImporters expect a header.\n")
FACTS = "## What exists today\n- An empty month exports nothing at all. `src/export.py:2-3`\n- The importer refuses a file without rows. `src/importer.py:3`\n## Missing\n- No test for an empty month. `searched: empty`\n"
QUESTION = ("## What you want to know\nWhether empty months are worth an own offer.\n## What I look at\nWho needs them, and what others charge.\n## Not included\nThe design.\n"
            "## What I assumed\nThere is an export today, without a price.\n")
LOOK_UP = {"look_up": ["What do bookkeepers in Portugal pay for export tools?", "Which export tools for small shops exist in 2026?"], "ask": []}
SOURCE = lambda host, origin=None, date="2026-11-03": {"url": f"https://{host}/prices", "publisher": host, "date": date, "origin": origin or host, "kind": "news" if "news" in host else "people" if "blog" in host else "company", "who": "small shops", "where": "Portugal", "whole": True}
WEB = {"facts": [{"question": 1, "fact": "Export tools cost US$250 a month in Portugal.", "who": "small shops", "where": "Portugal", "sources": [SOURCE("a-tool.com"), SOURCE("news.com.au")]},
                 {"question": 2, "fact": "Most small shops export by hand.", "who": "small shops", "where": "Portugal", "sources": [SOURCE("blog.example.org", date="2024")]}], "not_found": ["How many shops there are."]}
ADVICE = ("## What I recommend\nOffer the export for free, and ask for money later.\n## Why\nOthers charge US$250 a month [W1]. Most small shops still do it by hand [W2].\n"
          "## What the AIs disagreed on\nOne wanted a price at once. That would cost trust.\n## What is still unknown\nHow many shops would use it.\n")
ACTIONS = {"actions": [{"title": "Ask five shops how they export today", "who": "you", "brief": "", "needs": []},
                       {"title": "Let an empty month export its header", "who": "build", "brief": "write_csv in src/export.py returns the header for an empty month [W2].", "needs": []}]}
VERDICT = {"verdict": "PASS", "summary": "Does what the specification says.", "blocking": [], "warnings": [],
           "requirements": [{"requirement": "header row", "met": True, "where": "src/export.py:1"}]}


def block(name: str, body) -> str:
    return f"<<<{name}>>>\n{body if isinstance(body, str) else json.dumps(body)}\n<<<END_{name}>>>\n"


def judged(prompt: str, how: dict) -> dict:
    """A complete verdict: an entry for every point, changed file, earlier problem and decision that the prompt names.
    how: verdict replaces parts, unsolved names problems; doubt, against and ignored name decisions."""
    own, numbers = how.get("verdict", {}), lambda pattern: [int(n) for n in re.findall(pattern, prompt, re.M)]
    met = [{"id": n, "met": True, "where": "src/export.py:1"} for n in numbers(r"^\s*\[R(\d+)\] ")]
    done = [{"id": n, "met": True, "why": "It is there."} for n in numbers(r"^POINT (\d+):")]
    v = {**VERDICT, "requirements": met, "files": [{"file": f, "seen": "All of it."} for f in re.findall(r"^- (.+)$", prompt.split("\nCHANGED FILES")[1].split("\n\n")[0], re.M)],
         "earlier": [{"id": n, "solved": n not in how.get("unsolved", []), "why": "I looked at it."} for n in numbers(r"^PROBLEM (\d+):")],
         "decisions": [{"id": n, "followed": n not in how.get("ignored", []), "doubt": how.get("doubt", {}).get(str(n), ""), "keep": n not in how.get("against", [])} for n in numbers(r"^DECISION (\d+):")], **({"done": done} if done else {}), **own}
    if own.get("requirements"):
        v["requirements"] = [*own["requirements"], *met]
    return {**v, "blocking": [{"noticed": True, "why": "A customer opens the file and sees an error.", "harm": "", **f} for f in v["blocking"]]}


def answer(name: str, role: str, prompt: str, how) -> str:
    """The canned reply for a role. how may be a dict that changes parts of it."""
    how = how if isinstance(how, dict) else {}
    if "text" in how:
        return how["text"]
    if role == "frame":
        return block("POLISHED_IDEA", how.get("idea", IDEA)) + block("FACTS", how.get("facts", FACTS)) + (block("LOOK_UP_JSON", how["look_up"]) if "look_up" in how else "") + block("COUNCIL_PROMPT", "## Context and objective\nExport empty months.\n## What to deliver\nA design.")
    if role == "question":
        return (block("POLISHED_IDEA", how.get("idea", QUESTION)) + block("FACTS", how.get("facts", FACTS)) + block("LOOK_UP_JSON", how.get("look_up", LOOK_UP)) +
                block("COUNCIL_PROMPT", "## The decision and who it is for\nAn offer for empty months."))
    if role in ("search", "check"):
        return block("WEB_JSON", how.get("web", WEB if role == "search" else {"facts": [], "not_found": ["No second source."]}))
    if role == "advise":
        return (block("META_JSON", {"conflict_detected": False, "conflict_summary": "", **how.get("meta", {})}) + block("ADVICE", how.get("advice", ADVICE)) +
                block("ACTIONS_JSON", how.get("actions", ACTIONS)) + block("REPORT", how.get("report", "## Reasons\nOthers charge for it [W1].")))
    summary = block("PLAIN_SUMMARY", how.get("summary", SUMMARY))
    if role == "synth":
        return (block("META_JSON", {**META, **how.get("meta", {})}) + summary + block("TECHNICAL_NOTES", how.get("notes", NOTES)) +
                block("SPEC", how.get("spec", SPEC)) + block("EXECUTION_JSON", how.get("plan", GOAL if "This is a goal." in prompt else PLAN)))
    if role == "revise":
        old = lambda a, b: re.search(re.escape(a) + r"\n(.*?)\n" + re.escape(b), prompt, re.S)[1]
        return (block("META_JSON", {"question": how.get("question", ""), "changed": how.get("changed", ["As you asked."]), "decisions": META["decisions"], **how.get("meta", {})}) +
                summary + block("TECHNICAL_NOTES", how.get("notes", NOTES)) + block("SPEC", how.get("spec", old("CURRENT SPECIFICATION", "\nCURRENT EXECUTION").strip() + "\nChanged as asked.\n")) +
                block("EXECUTION_JSON", how.get("plan", json.loads(re.search(r"CURRENT EXECUTION\n(.*?)\n=+ ", prompt, re.S)[1]))))
    if role == "next":
        left = json.loads(re.search(r"^REMAINING STEPS[^\n]*\n(\{.*?^\})$", prompt, re.S | re.M)[1])
        return block("META_JSON", {"why": how.get("why", ""), "questions": how.get("questions", [])}) + block("STEPS_JSON", how.get("next", {"tasks": left["tasks"], "checks": []}))
    if role == "debate":
        return block("CRITIQUE", f"## Recommendation\n{name} prefers the header row.")
    if role == "review":
        return block("VERDICT_JSON", judged(prompt, how)) + summary + block("REVIEW", how.get("review", "Read the diff. It holds."))
    if role == "work":
        task = re.search(r'^task: "(.+?)"$', prompt, re.M)[1]
        for path, text in how.get("files", EDITS.get(task, {})).items():
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(text)
        return f"{task} done"
    return f"Design by {name}: always write the header row."


def main(argv: list) -> int:
    name, rest = argv[0], argv[1:]
    opt = dict(zip(rest[::2], rest[1::2]))
    prompt = Path(opt["--prompt-file"]).read_text() if "--prompt-file" in opt else opt["-p"] if "-p" in opt else sys.stdin.read()
    role = next((r for mark, r in ROLES if mark in prompt[:300]), "council")
    folder = Path(os.environ["META_LOOP_FAKE"])
    who = f"{name}:{role}"
    log = folder / "calls.log"

    def note(event):
        with open(log, "a") as f:
            f.write(json.dumps({"who": who, "event": event, "model": opt.get("--model", ""), "history": Path(".git").exists(), "prompt_file": opt.get("--prompt-file", ""), "cwd": os.getcwd(), "files": sorted(os.listdir()), "pid": os.getpid(),
                                "switch": os.environ.get("GROK_CLAUDE_MCPS_ENABLED")}) + "\n")
    script = json.loads((folder / "script.json").read_text()) if (folder / "script.json").exists() else {}
    key = who if who in script else role
    before = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    n = sum(e["event"] == "start" and (e["who"] == key or e["who"].endswith(":" + key)) for e in before)
    todo = script.get(key, ["answer"])
    how = todo[min(n, len(todo) - 1)]
    note("start")
    (folder / "prompts").mkdir(exist_ok=True)
    (folder / "prompts" / f"{len(before):03d}-{name}-{role}.txt").write_text(prompt)
    if isinstance(how, dict) and how.get("wait"):
        time.sleep(how["wait"])
    if how == "hang":
        time.sleep(600)
    if how == "crash":
        print("Traceback: something broke", file=sys.stderr)
        return 3
    if how == "rate_limit":
        print("429 rate_limit: usage limit reached", file=sys.stderr)
        print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": "usage limit reached"}))
        return 1
    text = "I would rather chat about this." if how == "bad" else answer(name, role, prompt, how)
    if "-o" in opt:
        Path(opt["-o"]).write_text(text)
    note("done")
    print(json.dumps({"type": "result", "is_error": False, "result": text, "text": text, "response": text,
                      "usage": {"input_tokens": 1000, "output_tokens": 100}}))
    return 0


# ---------------------------------------------------------------- a small world

def git(repo, *args) -> str:
    from .bridge import git as run_git
    return run_git(repo, *args).stdout.strip()


def lab(root: Path) -> dict:
    """Private homes, a stand-in for every AI, a toy repository. Touches nothing outside root."""
    from .bridge import HARNESS, load_yaml
    paths = {"home": root / "home", "harness_home": root / "harness", "repo": root / "repo", "fake": root / "fake"}
    for p in paths.values():
        p.mkdir(parents=True)
    me = [sys.executable, "-m", "meta_loop.fake"]
    flow = lambda *a: json.dumps([*me, *a])
    (paths["harness_home"] / "global_governor.yaml").write_text(
        "schema: 2\nmachine: {ram_gb: 32, keep_free_gb: 8, max_workers: 8, max_pressure: 4, grant_seconds: 900, active_minutes: 30, yield_seconds: 120}\n"
        "classes:\n  writer: {ram_gb: 1, workers: 1, max: 6}\n  reader: {ram_gb: 1, workers: 1, max: 4}\n  build: {ram_gb: 2, workers: 0, max: 2}\n"
        "projects:\n  project-a: {priority: 2, min_workers: 1, max_workers: 6}\nproviders:\n" +
        "".join(f"  {n}: {{max_concurrent: 3, window_minutes: 300, max_requests: 200, max_tokens: 100000000}}\n" for n in ("claude", "codex", "antigravity", "grok")))
    rules = (HARNESS / "config" / "fallback_ladder.yaml").read_text()
    (paths["harness_home"] / "fallback_ladder.yaml").write_text(
        "schema: 2\norder: [claude, codex, antigravity, grok]\nproviders:\n" +
        "".join(f"  {n}: {{run: {flow(n)}, prompt: stdin, max_minutes: 2, expect_tokens: 1000}}\n" for n in ("claude", "codex", "antigravity", "grok")) +
        rules[rules.index("failures:"):])
    key = paths["harness_home"] / "approver.key"
    key.write_text(base64.b32encode(secrets.token_bytes(20)).decode() + "\n")
    key.chmod(0o600)
    real = (Path(__file__).resolve().parents[2] / "config" / "council.yaml").read_text()
    members = {"claude": ("anthropic", flow("claude", "{model}"), "stdin", "result", "sonnet"), "codex": ("openai", flow("codex", "{model}", "-o", "{out}"), "stdin", "file", "gpt-other"),
               "grok": ("xai", flow("grok", "{model}", "--prompt-file", "{prompt_file}"), "file", "text", "grok-other"),
               "antigravity": ("google", flow("antigravity", "{model}", "-p", "{prompt}"), "arg", "response", "gemini-other")}
    (paths["home"] / "council.yaml").write_text("schema: 1\nmembers:\n" + "".join(
        f"  {n}:\n    family: {f}\n    run: {r}\n    web: {r}\n    prompt: {p}\n    answer: {a}\n    other_model: {{name: {m}, args: [--model, {m}]}}\n    max_minutes: 1\n    expect_tokens: 1000\n"
        for n, (f, r, p, a, m) in members.items()) + "\n" + real[real.index("# Which harness ladder rung"):])
    (paths["home"] / "projects.yaml").write_text(
        f"schema: 1\nsink: file\nmaterial: {json.dumps(str(root / 'material'))}\nprojects:\n  project-a: {{repo: {json.dumps(str(paths['repo']))}, base: main, scratch: [], logins: {{}}}}\n")
    load_yaml((paths["home"] / "council.yaml").read_text())
    for name, text in REPO.items():
        (paths["repo"] / name).parent.mkdir(parents=True, exist_ok=True)
        (paths["repo"] / name).write_text(text)
    git(paths["repo"], "init", "-q", "-b", "main")
    git(paths["repo"], "add", "."), git(paths["repo"], "commit", "-qm", "start")
    return {**paths, "env": {"META_LOOP_HOME": str(paths["home"]), "HARNESS_HOME": str(paths["harness_home"]),
                             "META_LOOP_FAKE": str(paths["fake"]), "META_LOOP_MAX_WAIT": "0.2", "META_LOOP_OFFLINE": "1"}}


def dry_run() -> None:
    """From the idea to the merge with canned answers and the real harness, in a folder that is deleted at the end."""
    from . import cli, gates, outbox, run as runs
    from .bridge import ctl
    with tempfile.TemporaryDirectory(prefix="meta-loop-dry-") as folder:
        paths = lab(Path(folder).resolve())
        os.environ.update(paths["env"])
        print(f"DRY RUN in {folder}. No model is called, and nothing outside this folder changes.\n")
        run = runs.create("When a month has no rows, export a file with only the header", "project-a")
        runs.start(run)
        heard, counter = 0, 0

        def listen(*states):
            """Print what the owner would hear, until the run rests in one of these states."""
            nonlocal heard
            give_up = time.monotonic() + 120
            while run.state not in states or runs.is_live(run) or outbox.pending(run):
                if run.state in ("ESCALATED", "FAILED") and "ESCALATED" not in states or time.monotonic() > give_up:
                    raise SystemExit(f"The dry run stopped at {run.state}: {run.s['why']}")
                time.sleep(0.05)
            texts = [t for e in run.log.read() if e["kind"] == "state" for t in e["say"]]
            for text in texts[heard:]:
                print("--- message to the owner " + "-" * 40 + f"\n{text}\n")
            heard = len(texts)

        def reply(words, carrier):
            nonlocal counter
            counter = max(counter + 1, int(time.time() // 30))      # each code works once, so the second is the next one
            code = ctl.totp((paths["harness_home"] / "approver.key").read_text().strip(), counter)
            print(">>> the owner " + (f"answers: ml {run.id} {words} {code}\n" if carrier == "model" else f"types in a terminal: meta-loop {words} {run.id} --code {code}\n"))
            gates.answer(f"ml {run.id} {words} {code}", carrier)
        listen("WAITING_IDEA")
        print(f">>> the owner answers: ml {run.id} ok\n")
        gates.answer(f"ml {run.id} ok")
        listen("WAITING_GATE_1")
        reply("defaults", "model")
        listen("WAITING_GATE_2")
        reply("merge", "keyboard")
        listen("SHIPPED")
        print("States:", " ".join(e["to"] for e in run.log.read() if e["kind"] == "state"))
        print("Calls: ", " ".join(json.loads(x)["who"] for x in (paths["fake"] / "calls.log").read_text().splitlines() if '"done"' in x))
        print("main:  ", git(paths["repo"], "log", "--oneline", "-3", "main").replace("\n", "\n        "))
        print(f">>> meta-loop verify {run.id}")
        cli.main(["verify", run.id])
        print(f">>> meta-loop clean {run.id}")
        cli.main(["clean", run.id])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
