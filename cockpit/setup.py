"""Connects meta-loop to Telegram (through Hermes) and to launchd. Shows what it would change and changes nothing; with --write it backs up, applies it and prints the undo.

python3 cockpit/setup.py telegram [--write]     /ml messages go from Telegram to meta-loop, past every model
python3 cockpit/setup.py restart [--write]      a job that restarts interrupted runs, every 5 minutes and at login
python3 cockpit/setup.py update [--write]       the installed Telegram add-on becomes the one in this project
python3 cockpit/setup.py builders [--write]     the settings of the builders in ~/.harness become the ones in this project
"""
import difflib
import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

HOME, ROOT, STAMP = Path.home(), Path(__file__).resolve().parents[1], time.strftime("%Y%m%d-%H%M%S")
HERMES, PROGRAM = HOME / ".hermes", HOME / ".local" / "bin" / "hermes"
HOMES = (HERMES, *sorted(p.parent for p in (HERMES / "profiles").glob("*/config.yaml")))      # the main Hermes and each of its profiles
SKILL, PLUGIN = HERMES / "skills" / "meta-loop" / "SKILL.md", HERMES / "plugins" / "meta-loop"
JOB = "local.meta-loop"
PLIST = HOME / "Library" / "LaunchAgents" / f"{JOB}.plist"


def refuse(what: str) -> None:
    sys.exit(f"{what}. Nothing was changed.")


def backup(f: Path) -> Path:
    return f.with_name(f"{f.name}.before-meta-loop-{STAMP}")


def telegram(write: bool) -> list:
    source, new = ROOT / "cockpit" / "hermes" / "plugin", (ROOT / "cockpit" / "hermes" / "SKILL.md").read_text()
    links = [h / "plugins" / "meta-loop" for h in HOMES[1:]]
    for f in (*(h / "config.yaml" for h in HOMES), PROGRAM):
        f.is_file() or refuse(f"{f} is missing")
    for f in (PLUGIN, *links):
        (f.exists() or f.is_symlink()) and refuse(f"{f} already exists")
    old = SKILL.read_text() if SKILL.is_file() else ""
    print(f"NEW FOLDER {PLUGIN}, a copy of cockpit/hermes/plugin: plugin.yaml and __init__.py\n")
    print((source / "__init__.py").read_text())
    print("NEW LINKS to that one folder:", *links, sep="\n")
    print("\nSWITCHED ON in the settings of the main Hermes and of every profile, with Hermes' own command: hermes plugins enable meta-loop\n")
    print("".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), str(SKILL) if old else "/dev/null", str(SKILL), n=1)))
    # Off: the running Hermes drops it now. Remove: the entry leaves the settings too. The main one last, because the links point to it.
    undo = [f"HERMES_HOME='{h}' '{PROGRAM}' plugins {word}" for h in (*HOMES[1:], HERMES) for word in ("disable meta-loop || true", "remove meta-loop")]
    undo.append(f"cp -p '{backup(SKILL)}' '{SKILL}'" if old else f"rm -r '{SKILL.parent}'")
    if write:
        say_undo(undo)
        for f in (*([SKILL] if old else []), *(h / "config.yaml" for h in HOMES)):
            shutil.copy2(f, backup(f))
        PLUGIN.mkdir(parents=True)
        for name in ("plugin.yaml", "__init__.py"):
            shutil.copy(source / name, PLUGIN / name)
        (PLUGIN / "program.txt").write_text(str(ROOT / ".venv" / "bin" / "meta-loop"))
        for x in links:
            x.parent.mkdir(exist_ok=True)
            x.symlink_to(PLUGIN)
        SKILL.parent.mkdir(parents=True, exist_ok=True)
        SKILL.write_text(new)
        for h in HOMES:
            run([PROGRAM, "plugins", "enable", "meta-loop"], HERMES_HOME=str(h))
    return undo


def restart(write: bool) -> list:
    PLIST.exists() and refuse(f"{PLIST} already exists")
    program = ROOT / ".venv" / "bin" / "meta-loop"
    program.is_file() or refuse(f"{program} is missing")
    log = str(HOME / ".meta-loop" / "tick.log")
    # Interactive: macOS slows other background jobs down, and a build started here inherits that.
    text = plistlib.dumps({"Label": JOB, "ProgramArguments": [str(program), "tick"], "RunAtLoad": True, "StartInterval": 300, "AbandonProcessGroup": True,
                           "ProcessType": "Interactive", "StandardOutPath": log, "StandardErrorPath": log})
    print(f"NEW FILE {PLIST}\n\n{text.decode()}\nSWITCHED ON with: launchctl bootstrap gui/{os.getuid()} {PLIST}\n")
    undo = [f"launchctl bootout gui/{os.getuid()}/{JOB} || true", f"rm '{PLIST}'"]
    if write:
        say_undo(undo)
        PLIST.write_bytes(text)
        run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(PLIST)])
    return undo


def replace(old: Path, new: Path, write: bool, undo: list) -> None:
    """Show the difference. With write: print the undo, back up, replace."""
    old.is_file() or refuse(f"{old} is missing")
    old.read_text() != new.read_text() or refuse(f"{old} is already up to date")
    print("".join(difflib.unified_diff(old.read_text().splitlines(True), new.read_text().splitlines(True), str(old), str(new), n=1)))
    if write:
        say_undo(undo)
        shutil.copy2(old, backup(old))
        old.write_text(new.read_text())


def update(write: bool) -> list:
    """Hermes reads an add-on again only when it is switched off and on. Each time that takes a few seconds."""
    old = PLUGIN / "__init__.py"
    again = [(h, word) for h in HOMES for word in ("disable", "enable")]
    undo = [f"cp -p '{backup(old)}' '{old}'", *(f"HERMES_HOME='{h}' '{PROGRAM}' plugins {word} meta-loop" for h, word in again)]
    replace(old, ROOT / "cockpit" / "hermes" / "plugin" / "__init__.py", write, undo)
    if write:
        for h, word in again:
            run([PROGRAM, "plugins", word, "meta-loop"], HERMES_HOME=str(h))
    return undo


def builders(write: bool) -> list:
    old = HOME / ".harness" / "fallback_ladder.yaml"
    undo = [f"cp -p '{backup(old)}' '{old}'"]
    replace(old, ROOT / "config" / "fallback_ladder.yaml", write, undo)
    return undo


def say_undo(undo: list) -> None:
    """Before the first change, so that it is on the screen if a later one fails."""
    print("WRITING NOW. To undo:", *undo, sep="\n", flush=True)


def run(argv: list, **env) -> None:
    r = subprocess.run([str(a) for a in argv], env={**os.environ, **env}, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    print(f"{' '.join(env.values())} {argv[-1]}: {(r.stdout + r.stderr).strip()}", file=sys.stderr)
    r.returncode and sys.exit("That failed. The undo above takes back what was done so far.")


if __name__ == "__main__":
    part = {"telegram": telegram, "restart": restart, "update": update, "builders": builders}.get(sys.argv[1] if len(sys.argv) > 1 else "")
    part or sys.exit(__doc__)
    undo = part("--write" in sys.argv)
    if "--write" not in sys.argv:
        print("NOTHING WAS CHANGED. After --write, the undo is:", *undo, sep="\n")
