"""One run: its folder, its event log, its state, and the driver that moves it on.

events.jsonl is the truth. Everything a step decides goes into the event that changes the state,
so a crash leaves either the old state or the new one, never half of both."""
import contextlib
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
import traceback
from pathlib import Path

from .bridge import (ROOT, EventLog, HarnessError, LanderBusy, atomic_write, file_lock, git, git_text, governed_projects,
                     load_yaml, redact, require)
from .compiler import command_problems

RESTING = ("WAITING_KIND", "WAITING_IDEA", "ADVISED", "WAITING_GATE_1", "WAITING_ANSWER", "WAITING_GATE_2", "ESCALATED", "PLANNED", "SHIPPED", "FAILED", "ABORTED")
FINISHED = ("PLANNED", "SHIPPED", "FAILED", "ABORTED")
STEPS: dict = {}                                # state -> function(run). A state without a step rests.


# What a run is doing, for the owner. The rest of the sentence is "7f3k webshop: ..." or "It happened while I was ...".
WORKING = {"INIT": "getting ready", "FRAMING": "studying the project for your idea", "RESEARCH": "looking things up on the internet", "CHECKING": "looking for second sources", "COUNCIL_R1": "asking several AIs", "COUNCIL_R2": "settling a disagreement between the AIs",
           "SYNTHESIZING": "weighing up the answers", "REVISING": "changing the plan", "HANDING_OVER": "starting the plan for what I recommended", "TRYING": "trying the planned tests on the project as it is today", "COMPILING": "trying the tests before the work", "NEXT_STEP": "choosing the next step", "PLANNING": "looking whether the plan still fits", "EXECUTING": "building",
           "VERIFYING": "having the work checked by another AI", "SHIPPING": "publishing", "WATCHING": "waiting for the tests on GitHub"}
WAITS = {"WAITING_KIND": "wants to know whether this is something to think through or to build", "ADVISED": "has a recommendation for you", "WAITING_IDEA": "waits for you to confirm the idea", "WAITING_GATE_1": "waits for your answer to the plan", "WAITING_ANSWER": "waits for your answer to a question", "WAITING_GATE_2": "is built and waits for your answer",
         "ESCALATED": "is stuck and needs you", "PLANNED": "has a finished plan; nothing was built, as you asked", "SHIPPED": "is done", "FAILED": "failed", "ABORTED": "was stopped"}


TRIES = 5                                       # of one step by itself, before he is asked
MORE = 4                                        # quarters above the plan that a run takes by itself, so at most twice of it


class Stop(Exception):
    """This run cannot go on without the owner. The text is exact and goes under DETAILS; plain says it in everyday words,
    advice is what I recommend. data goes into the state. again: trying once more is likely to be all it takes, after so many seconds."""

    def __init__(self, why: str, plain: str = "", advice: str = "", again: int = 0, **data):
        super().__init__(why)
        self.plain, self.advice, self.again, self.data = plain, advice, again, data


class Aborted(Exception):
    """The owner said stop while the driver was working."""


def step(state: str):
    return lambda f: STEPS.setdefault(state, f)


def home() -> Path:
    return Path(os.environ.get("META_LOOP_HOME", "~/.meta-loop")).expanduser()


def config(name: str) -> dict:
    """The copy in META_LOOP_HOME wins over the one in the repository."""
    path = next(d / name for d in (home(), ROOT / "config") if (d / name).is_file())
    return load_yaml(path.read_text(encoding="utf-8"))


def project_config(name: str) -> dict:
    known = config("projects.yaml")["projects"]
    require(name in known, f"unknown project {name}. Add this line under projects in config/projects.yaml:\n"
                           f"  {name}: {{repo: ~/path, base: main, logins: {{}}}}\nand this one in ~/.harness/global_governor.yaml:\n"
                           f"  {name}: {{priority: 2, min_workers: 1, max_workers: 2}}")
    require(name in governed_projects(), f"add this line under projects in ~/.harness/global_governor.yaml:\n"
                                         f"  {name}: {{priority: 2, min_workers: 1, max_workers: 2}}")
    return known[name]


def in_own_folder(run) -> bool:
    known = config("projects.yaml")["projects"].get(run.s["project"], {}).get("repo", run.s["repo"])
    return Path(known).expanduser().resolve() == Path(run.s["repo"])


def settings(run) -> dict:
    """The project's entry. With another --repo, what belongs to the project's own folder does not count."""
    p = project_config(run.s["project"])
    return p if in_own_folder(run) else {k: v for k, v in p.items() if k not in ("deploy", "merge_deploys", "auto_merge", "install")}


def label(run) -> str:
    """What the owner reads after the run id. With another --repo it is that folder: the project only lends its quota and logins."""
    return run.s["project"] if in_own_folder(run) else Path(run.s["repo"]).name


def where(run) -> list:
    """One line for the details, if the folder is not the project's own."""
    return [] if in_own_folder(run) else [f"Folder: {short(run.s['repo'])}, with the quota of {run.s['project']}", ""]


def short(path) -> str:
    return f"~/{Path(path).relative_to(Path.home())}" if Path(path).is_relative_to(Path.home()) else str(path)


def set_path() -> None:
    """launchd and Hermes start programs with a bare PATH, so the configured one counts."""
    if dirs := config("projects.yaml").get("path"):
        os.environ["PATH"] = ":".join(os.path.expanduser(d) for d in dirs)


def use_logins(run) -> None:
    """One login per company per project. launchd and Hermes set none, so they come from the project file."""
    for name, folder in (project_config(run.s["project"]).get("logins") or {}).items():
        os.environ[name] = os.path.expanduser(folder)


def pause(seconds: float) -> None:
    time.sleep(min(seconds, float(os.environ.get("META_LOOP_MAX_WAIT", "inf"))))


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Run:
    def __init__(self, rid: str):
        require(re.fullmatch(r"[a-z0-9]{4}", rid or ""), f"not a run id: {rid!r}")
        self.id, self.dir = rid, home() / "runs" / rid
        require(self.dir.is_dir(), f"there is no run {rid}")
        self.log = EventLog(self.dir / "events.jsonl")

    @property
    def s(self) -> dict:
        """The state, folded from the log."""
        s: dict = {"id": self.id, "state": "", "since": 0}
        for e in self.log.read():
            if e["kind"] == "state":
                s.update(e["put"], state=e["to"], why=e["why"], since=e["ts"])
            elif e["kind"] == "approved":       # his yes came after the start (gates.late_yes)
                s.update(e["put"])
        return s

    @property
    def state(self) -> str:
        return self.s["state"]

    @property
    def repo(self) -> Path:
        return Path(self.s["repo"])

    @property
    def profile(self) -> dict:
        return config("council.yaml")["profiles"][self.s["profile"]]

    @property
    def version(self) -> Path:
        return self.dir / f"v{self.s['version']}"

    def to(self, state: str, why: str = "", say=None, **put) -> None:
        """Change the state. say is what the owner hears about it: one text, or several short ones."""
        self.log.append("state", to=state, why=why, say=[say] if isinstance(say, str) else say or [], put=put)
        atomic_write(self.dir / "state.json", json.dumps(self.s, indent=1, ensure_ascii=False) + "\n")

    def save(self, name: str, text: str) -> str:
        atomic_write(self.dir / name, text)
        self.log.append("file", name=name, sha=sha(text))
        return text

    def saved(self, name: str) -> str | None:
        """The text, if this file is finished and still what was written."""
        known = next((e["sha"] for e in reversed(self.log.read()) if e["kind"] == "file" and e["name"] == name), None)
        with contextlib.suppress(OSError):
            text = (self.dir / name).read_text(encoding="utf-8")
            return text if sha(text) == known else None
        return None

    def once(self, name: str, make) -> str:
        text = self.saved(name)
        return self.save(name, make()) if text is None else text

    def check_abort(self) -> bool:
        if any(e["kind"] == "abort" for e in self.log.read()):
            raise Aborted
        return True


def create(brief: str, project: str, repo=None, base=None, profile: str = "standard", plan_only: bool = False) -> Run:
    require(brief.strip(), "the brief is empty")
    p = project_config(project)
    require("logins" in p, f"{project} has no logins yet. Say in config/projects.yaml which login folders it uses, "
                           "for example logins: {CLAUDE_CONFIG_DIR: ~/claude-work, CODEX_HOME: ~/.codex}")
    require(profile in config("council.yaml")["profiles"], f"unknown profile {profile}")
    if wrong := "install" in p and command_problems(p["install"], config("council.yaml")["allowed_programs"]):
        raise HarnessError(f"install of {project} in config/projects.yaml is wrong: {'; '.join(wrong)}")
    repo = Path(repo or p["repo"]).expanduser().resolve()
    base = base or p.get("base", "main")
    commit = git(repo, "rev-parse", "--verify", f"refs/heads/{base}^{{commit}}").stdout.strip()
    while True:
        rid = "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(4))
        with contextlib.suppress(FileExistsError):
            (home() / "runs" / rid).mkdir(parents=True, mode=0o700)
            break
    run = Run(rid)
    run.save("00_brief.md", brief)
    run.to("INIT", project=project, repo=str(repo), base=base, base_commit=commit, profile=profile, plan_only=plan_only,
           version=0, goal=brief.strip().split("\n")[0][:120])
    return run


NO_LINE = re.compile(r"error connecting|could not resolve host|couldn't connect|failed to connect|connection (?:was )?(?:reset|refused|timed out)|network is unreachable|"
                     r"i/o timeout|TLS handshake timeout|operation timed out|HTTP 50[234]|returned error: 50[234]", re.I)


def signed_in(run, argv: list, seconds: float = 300) -> str:
    """git and gh against GitHub, with the owner's own sign-in and without hooks or questions."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"}
    try:
        r = subprocess.run(argv, cwd=run.repo, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=seconds)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Stop(f"{' '.join(argv[:3])} did not finish: {type(exc).__name__}", "GitHub did not answer in time.", "wait a few minutes, then let me try again", again=300) from None
    if r.returncode:
        raise Stop(f"{' '.join(argv[:3])} was refused:\n{redact(r.stderr.strip()[-800:])}", "GitHub refused what I wanted to do.",
                   "let me try once more. If it happens again, show the details to somebody who knows GitHub", again=300 if NO_LINE.search(r.stderr) else 0)
    return r.stdout


@step("INIT")
def init(run: Run) -> None:
    base = newest_base(run)
    run.save("00_repo_context.md", repo_context(run.repo, base))
    run.to("FRAMING" if run.profile["council"] else "SYNTHESIZING", round=1, base_commit=base)


def newest_base(run: Run) -> str:
    """Local folders fall behind GitHub, so with a remote the run starts from there. The local branch,
    its files and origin/* stay as they are: the commit goes to a private ref, which `clean` removes."""
    base, private = run.s["base"], f"refs/meta-loop/{run.id}"
    mine = git(run.repo, "rev-parse", "--verify", f"refs/heads/{base}^{{commit}}").stdout.strip()
    if "origin" not in git(run.repo, "remote").stdout.split():
        return mine
    try:
        signed_in(run, ["git", "-c", "core.hooksPath=/dev/null", "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--refmap=",
                        "origin", f"+refs/heads/{base}:{private}"], 120)
    except Stop as e:
        raise Stop(f"I cannot get {base} from origin, so I do not know which code is the newest.\n{e}",
                   "I cannot reach the project on GitHub, so I do not know its newest version.", "check the internet connection, then let me try again", again=e.again) from None
    newest = git(run.repo, "rev-parse", "--verify", f"{private}^{{commit}}").stdout.strip()
    if run.s["profile"] != "ideas" and (extra := int(git(run.repo, "rev-list", "--count", f"{newest}..{mine}").stdout)):         # a question publishes nothing
        raise Stop(f"{base} in {run.repo} has {extra} commit{'s' * (extra != 1)} that GitHub does not have. A pull request would publish them together "
                   "with this work. Push them first, or move them to another branch, then answer retry.",
                   "On this Mac there is work in the project that is not on GitHub yet. If I went on, it would be published together with this.",
                   "have that work uploaded first, then let me try again")
    return newest


def repo_context(repo: Path, commit: str) -> str:
    """Names of files, the start of the usual introductions, recent subjects. Bounded, and without secrets."""
    show = lambda name, n: git_text(repo, "show", f"{commit}:{name}")[:n]
    files = git(repo, "ls-tree", "-r", "--name-only", commit).stdout.splitlines()
    parts = [f"Commit {commit}", "## Files" + (f" (first 500 of {len(files)})" if len(files) > 500 else ""), *files[:500], "",
             "## Recent commits", git_text(repo, "log", "-15", "--format=%s", commit)]
    for name in ("README.md", "CLAUDE.md", "AGENTS.md", "pyproject.toml", "package.json"):
        if name in files:
            parts += [f"## {name}", show(name, 5000)]
    return redact("\n".join(parts))[:40_000]


# ---------------------------------------------------------------- the driver

def is_live(run: Run) -> bool:
    try:
        with file_lock(run.dir / "driver.lock", 0):
            return False
    except LanderBusy:
        return True


def drive(run: Run, patience: float = 2) -> bool:
    """Work until the run rests. False: somebody else is driving it."""
    from . import outbox, plain
    try:
        with file_lock(run.dir / "driver.lock", patience):
            (run.dir / "driver.pid").write_text(str(os.getpid()))
            while run.state in STEPS and run.state not in RESTING:
                state = run.state
                try:
                    if state != "SHIPPING":     # half a merge is worse than a whole one
                        run.check_abort()
                    use_logins(run)
                    STEPS[state](run)
                except Aborted:
                    run.to("ABORTED", "stopped by the owner", say=plain.message(run, "stopped, as you asked.", [("What happens next", f"Nothing. {left_as_is(run.s)}")]))
                except Stop as e:
                    if may_repeat(run, state) and e.again and tries(run) < TRIES - 1:
                        wait_and_try_again(run, state, e)
                        continue
                    if (e.data.get("question") or {}).get("kind") == "usage":
                        if tries(run) >= 2:                 # the same failure used it up, so that is the news, and more would not help
                            last = [x for x in run.log.read() if x["kind"] == "again"][-1]
                            e = Stop(f"{last['why']}\n\n{e}", last.get("plain", ""), last.get("advice", ""))
                        elif run.s.get("more", 0) < MORE:
                            take_more(run, state, e)
                            continue
                    escalate(run, state, str(e), e.plain, e.advice, **e.data)
                except Exception as e:
                    traceback.print_exc()
                    if may_repeat(run, state) and tries(run) < 1:      # an accident. One that comes back is a mistake in the program
                        wait_and_try_again(run, state, Stop(f"{type(e).__name__}: {redact(str(e))[:800]}", "Something went wrong.", again=60))
                        continue
                    escalate(run, state, f"{type(e).__name__}: {redact(str(e))[:800]}")
                outbox.kick(run)
        return True
    except LanderBusy:
        return False


def may_repeat(run: Run, state: str) -> bool:
    return not (state == "SHIPPING" and run.s["ship"] == "deploy")


def tries(run: Run) -> int:
    """How often this step was already repeated by itself. The next step starts at zero."""
    n = 0
    for e in reversed(run.log.read()):
        if e["kind"] == "state":
            break
        n += e["kind"] == "again"
    return n


def in_minutes(seconds: float) -> str:
    return "an hour" if seconds == 3600 else f"{max(1, round(seconds / 60))} minute{'s' * (seconds >= 90)}"


def wait_and_try_again(run: Run, state: str, e: Stop) -> None:
    """Only where the stop says so, and each time after a longer wait, up to an hour.
    He hears of the first one. It is logged before the wait, so a crash does not add one. The step runs under the approval it already had."""
    from . import plain
    n = tries(run)
    wait = min(e.again * 2 ** n, 3600)
    run.log.append("again", step=state, why=str(e)[:2000], plain=e.plain, advice=e.advice, wait=wait, say=[] if n else plain.message(run, "a step did not work, and I try it again by myself.", [
        ("What happened", f"{e.plain or 'Something went wrong.'} It happened while I was {WORKING.get(state, 'working')}."),
        ("What happens next", f"I try again in {in_minutes(wait)}, and then up to {TRIES - 2} more times with longer waits. You need not do anything. I only write again if that does not help.")], [], [str(e)[:800]]))
    end = time.monotonic() + min(wait, float(os.environ.get("META_LOOP_MAX_WAIT", "inf")))
    while (left := end - time.monotonic()) > 0:
        if any(x["kind"] == "abort" for x in run.log.read()):       # the loop sees it at once
            return
        time.sleep(min(left, 5))


def take_more(run: Run, state: str, e: Stop) -> None:
    """The limits are there to notice a run that never ends, not to stop one that works."""
    from . import council, plain
    n = run.s.get("more", 0) + 1
    run.to(state, "a quarter more by itself", **{**e.data, "question": None}, more=n, say=plain.message(run, "this takes more than planned, and I go on.", [
        ("What happened", f"{e.plain} I take a quarter more by myself. This is time {n} of at most {MORE}."),
        ("What happens next", "The work goes on. You need not do anything.")], [("Stop it, if it is not worth that to you", f"/ml {run.id} abort", "")], [str(e), "", "USED SO FAR", *council.usage_lines(run)]))


def left_as_is(s: dict) -> str:
    return "The draft on GitHub stays there." if s.get("pr") else "Nothing was published or deleted."


def escalate(run: Run, state: str, why: str, what: str = "", advice: str = "", **data) -> None:
    from . import council, gates, plain
    s, often, usage = run.s, tries(run), (data.get("question") or {}).get("kind") == "usage"
    say = plain.message(run, "I am stuck and need you.", [
        plain.about(run), ("What happened", f"{what or 'Something went wrong that I cannot repair by myself.'} It happened while I was {WORKING.get(state, 'working')}." + (f" {left_as_is(s)}" if state != "SHIPPING" else "") + (f" I already tried it {often + 1} times by myself." if often else "")),
        ("Live, cost, undo", "Going on may take a quarter more of your AI subscriptions than planned. Nothing goes live." if usage else ""),
        ("What you decide", f"Whether I go on. I recommend: {advice or 'let me try again once. If the same message comes back, stop this run'}."),
        ("What happens next", "After your answer I go on where I stopped. Nothing that is finished is done or paid for twice.")],
        [("Try again, in the Terminal of your Mac", gates.terminal(run, "resume", "--retry"), plain.CODE) if state == "SHIPPING" and not gates.may_ship("telegram", s["ship"]) and s["ship"] != "pr" else
         ("Go on, with a quarter more" if usage else "Try again", f"/ml {run.id} retry", plain.CODE), ("Stop it", f"/ml {run.id} abort", "")],
        [f"Step: {state}", why, *(["", "USED SO FAR", *council.usage_lines(run)] if usage else [])])
    run.to("ESCALATED", why, say=say, **{"back": state, "question": None, **data})


def detach(run: Run, command: str, log: str) -> int:
    with open(run.dir / log, "a") as out:
        return subprocess.Popen([sys.executable, "-m", "meta_loop.cli", command, run.id], cwd=run.dir, stdin=subprocess.DEVNULL,
                                stdout=out, stderr=out, start_new_session=True).pid


def start(run: Run) -> int:
    pid = detach(run, "_drive", "driver.log")
    if sys.platform == "darwin":                # keeps the Mac awake for as long as the driver lives
        with contextlib.suppress(OSError):
            subprocess.Popen(["caffeinate", "-i", "-w", str(pid)], start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return pid


def all_runs() -> list:
    folder = home() / "runs"
    return [Run(d.name) for d in sorted(folder.iterdir()) if re.fullmatch(r"[a-z0-9]{4}", d.name)] if folder.is_dir() else []


def tick() -> list:
    """Restart what should be working and is not. Never calls a model."""
    from . import goal, outbox, waits
    started = []
    for run in all_runs():
        with contextlib.suppress(HarnessError):     # one damaged run must not stop the others
            if run.state:
                waits.look(run)
            if run.state == "WAITING_ANSWER":
                goal.wake(run)
            if run.state and run.state not in RESTING and not is_live(run):
                start(run)
                started.append(run.id)
            outbox.kick(run)
    return started
