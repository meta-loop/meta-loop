"""What the owner hears. Messages live in the state events, so a transition and its message are one write.
Sending happens in its own process: a sink that hangs or fails delays nothing, and tick tries again."""
import contextlib
import os
import re
import signal
import subprocess
from pathlib import Path

from .bridge import LanderBusy, atomic_write, file_lock, idempotency_key
from .run import Run, config, detach, home, in_own_folder


SAID = ("state", "reply", "reminder", "again", "word", "approved")   # the entries of the log that may carry a message


def pending(run: Run) -> list:
    """(key, name, text, cut off) of every message without a confirmed delivery, oldest first."""
    events, open_ = run.log.read(), run.log.unresolved()
    sent = {e["key"] for e in events if e["kind"] == "result" and e["outcome"] == "sent"}
    out = []
    for e in events:
        for n, text in enumerate(e.get("say") or [] if e["kind"] in SAID else [], 1):
            key = idempotency_key(run.id, "message", e["seq"], n)
            if key not in sent:
                out.append((key, f"{e['seq']:04d}-{n}.txt", text, key in open_))
    return out


def deliver(run: Run) -> None:
    with contextlib.suppress(LanderBusy), file_lock(run.dir / "outbox.lock", 90):
        while todo := pending(run):
            key, name, text, cut_off = todo[0]
            path = run.dir / "outbox" / name
            atomic_write(path, ("(Sent again: the first try was cut off.)\n" if cut_off else "") + text)
            run.log.intent(key, "send")
            ok = send(path, address(run))
            run.log.result(key, "sent" if ok else "failed")
            if not ok:
                return                          # order matters more than speed: the next tick tries again


def address(run: Run) -> str:
    """Where the owner reads about this run: where he started it, else the topic of its project, else the common topic."""
    cfg = config("projects.yaml")
    t, own = cfg.get("telegram") or {}, cfg["projects"].get(run.s["project"], {}) if in_own_folder(run) else {}
    return run.s.get("reply_to") or (f"telegram:{t['chat']}:{own.get('topic') or t['topic']}" if t else "")


DETAILS = re.compile(r"\n\nDETAILS\n```\n((?:(?!```).)*)\n```\s*\Z", re.S)
ATTACHED = "The details are in the attached file."


def with_file(path: Path, text: str) -> tuple:
    """(what stands in the message, the file that goes with it). Long details are for looking up and for the record, not for the phone."""
    m = DETAILS.search(text)
    if not m or len(m[1]) <= 300:
        return text, None
    run = re.match(r"(?:\(.{0,80}?\)\n)?(?:\(\d+/\d+\) )?([a-z0-9]{4})\b", text)
    file = path.with_name(f"{run[1] if run else 'meta-loop'}-{path.stem}.md")      # named by the program, never by a text
    atomic_write(file, text)
    return text[:m.start()] + f"\n\n{ATTACHED}", file


def send(path: Path, to: str, seconds: float = 60) -> bool:
    sink = config("projects.yaml").get("sink", "file")
    if sink == "file":
        with file_lock(home() / "messages.lock", 10), open(home() / "messages.log", "a", encoding="utf-8") as f:
            f.write(path.read_text(encoding="utf-8") + "\n--- end of message ---\n")
        return True
    # `hermes send` attaches the file behind MEDIA:<path>, and models write parts of a message. An invisible character breaks the word.
    whole = path.read_text(encoding="utf-8")
    text, file = with_file(path, whole)
    safe = re.sub(r"media(?=\s*:)", "\\g<0>\u200b", text, flags=re.I)
    path.write_text(safe + (f"\n\nMEDIA:{file}" if file else ""), encoding="utf-8")       # the only such word that works, and it comes last
    if (sent := hand_over(sink, path, to, seconds)) or not file:
        return bool(sent)
    if sent is None:                            # cut off: nobody knows what arrived
        return False
    path.write_text(safe.replace(ATTACHED, "The file with the details could not be sent. It is on your Mac."), encoding="utf-8")
    return bool(hand_over(sink, path, to, seconds))         # a question must reach him, with or without its file


def hand_over(sink: list, path: Path, to: str, seconds: float) -> bool | None:
    """None: it took too long."""
    try:
        p = subprocess.Popen([os.path.expanduser(a).replace("{file}", str(path)).replace("{to}", to) for a in sink], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return False
    try:
        return p.wait(seconds) == 0
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        return None


def kick(run: Run) -> None:
    if pending(run):
        detach(run, "_deliver", "outbox.log")
