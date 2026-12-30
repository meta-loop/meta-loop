"""The owner's `/ml ...` messages, and his replies to messages of meta-loop, go straight to meta-loop. No model sees them.

The text is read from Telegram's own message object, not from what Hermes made of it. Then the message is dropped: it reaches
no session, no history and no model. meta-loop checks who wrote it, does what it says, and answers through `hermes send`.
Source: cockpit/hermes/plugin in the meta-loop repository. The installed file is a copy, so it changes only when the owner says yes."""
import os
import pwd
import re
import subprocess
from pathlib import Path

HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
_WHERE = Path(__file__).with_name("program.txt")            # cockpit/setup.py writes down where meta-loop is
PROGRAM = Path(_WHERE.read_text().strip()) if _WHERE.is_file() else HOME / "meta-loop/.venv/bin/meta-loop"
RUNS = HOME / ".meta-loop/runs"
KEEP = ("USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR")      # this process has API keys in its environment; they stay here
# /ml is always ours. Without the slash only if it can be nothing else: "ml new", "ml status", or "ml" and a run that exists.
MINE = re.compile(r"\s*(?:/ml(?:@\w+)?(?=\s|\Z)|ml\s+(?:(?:new|status)\b|([a-z0-9]{4})\b))", re.I)
FROM_US = re.compile(r"(?:\(\d+/\d+\) )?(?:meta-loop: |([a-z0-9]{4})\b)")        # how every message of meta-loop begins


def for_us(raw, text: str) -> str | None:
    """What meta-loop gets to read: the text itself, or, for a reply to one of its messages, the text with /ml and the run in front."""
    m = MINE.match(text)
    if m and (not m[1] or (RUNS / m[1].lower()).is_dir()):
        return text
    about = getattr(raw, "reply_to_message", None)
    m = FROM_US.match(getattr(about, "text", None) or "")
    if not m or not getattr(about.from_user, "is_bot", False) or (m[1] and not (RUNS / m[1]).is_dir()):
        return None
    return " ".join(["/ml", *([m[1]] if m[1] else []), text])


def on_message(event=None, **_):
    """Hermes calls this for every message, before it looks at who sent it. None: not ours, everything goes on as usual."""
    raw = getattr(event, "raw_message", None)
    text = getattr(raw, "text", None)
    if getattr(event.source.platform, "value", "") != "telegram" or not isinstance(text, str) or not (words := for_us(raw, text)):
        return None
    try:
        hand_over(event, raw, text, words)
    except Exception:                           # whatever went wrong: without a rewrite, Hermes would pass the message to a model
        return {"action": "rewrite", "text": "/ml"}         # goes to the command below, without what the owner wrote
    return {"action": "skip", "reason": "handed to meta-loop"}


def hand_over(event, raw, text: str, words: str) -> None:
    odd = ("edited" if raw.edit_date else "forwarded" if getattr(raw, "forward_origin", None) or getattr(raw, "via_bot", None) else
           "joined" if (event.text or "").strip().startswith(text.strip() + "\n") else "")
    thread = raw.message_thread_id if getattr(raw, "is_topic_message", None) else None
    argv = [str(PROGRAM), "answer", "--carrier", "telegram", "--user", str(getattr(raw.from_user, "id", "")), "--chat", str(raw.chat.id),
            "--thread", str(thread or ""), "--message", str(raw.message_id), "--odd", odd]
    env = {"HOME": str(HOME), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", **{k: os.environ[k] for k in KEEP if k in os.environ}}
    with open(RUNS.parent / "phone.log", "ab") as log:
        p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=log, stderr=log, cwd=HOME, env=env, start_new_session=True)
    p.stdin.write(words.encode())               # not an argument: a code would show up in the process list
    p.stdin.close()


def not_handed_over(args: str) -> str:
    return "I could not hand this to meta-loop, so nothing was done. It only takes messages that you type in Telegram, and its program must be on this Mac."


def register(ctx):
    ctx.register_hook("pre_gateway_dispatch", on_message)
    ctx.register_command("ml", not_handed_over, description="meta-loop: a new idea, or an answer to a plan", args_hint="new <idea>", busy_policy="dispatch")
