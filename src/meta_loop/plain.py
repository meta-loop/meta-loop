"""What the owner reads. A message starts in everyday words: what he gets, what could go wrong, what he decides, what happens
next. Everything exact follows under DETAILS. Model text for the first part is checked here, so no code terms get in."""
import re

from . import run as runs
from .blocks import Malformed

LIMIT = 3400                                    # characters in one message; Telegram takes 4,096
PARTS = ("What you get", "What changes for the people who use it", "What could go wrong")
IDEA = (*PARTS, "Not included", "What I assumed")
WORDS = ("API", "backend", "boolean", "CLI", "commit", "endpoint", "frontend", "JSON", "localhost", "npm", "pull request", "pytest", "refactoring",
         "regex", "repository", "repo", "stack trace", "stdout", "token", "typecheck", "unit test", "YAML")
SIGNS = (
    (r"`", "a backtick"),
    (r"(?:https?://|www\.)\S*", "a web address"),
    (r"(?<![\w/])(?:~|\.{1,2})?/[\w.-]+(?:/[\w./-]*)?|\b[\w.-]+/[\w.-]+/[\w./-]*[a-z][\w./-]*|\b(?:src|tests?|lib|docs|scripts)/[\w./-]*", "a path"),
    (r"\b[\w-]+\.(?:py|[mc]?js|tsx?|jsx|json|ya?ml|toml|md|sh|sql|html|css|lock|env|swift|go|rs)\b", "a file name"),
    (r"(?<!\S)--[a-z][\w-]*", "a command option"),
    (r"\b\w+\(\)|\b[A-Za-z]\w*_\w+\b|\b[a-z]{2,}[A-Z][a-z]\w*", "a name from the code"),
    (r"\b(?=[a-f]*\d)(?=\d*[a-f])[0-9a-f]{7,40}\b", "a commit number"),
    (rf"\b(?:{'|'.join(WORDS)})s?\b", "a word for programmers"))


def problems(text: str, own: str = "") -> list:
    """What does not belong in front of somebody who does not program. Words that the owner used himself are fine."""
    mine, found = own.casefold(), {}
    for sign, what in SIGNS:
        for m in re.finditer(sign, text, re.I if "programmers" in what else 0):
            if m[0].casefold() not in mine:
                found.setdefault(m[0], what)
    return [f"{word!r} is {what}" for word, what in found.items()]


def rules() -> str:
    """The same rules for the models, so that a refusal is never a surprise."""
    return ("Write for somebody who does not program and reads this on a phone: everyday words, short sentences, the language of the brief. "
            "Say what a person sees or notices, not how it is built. No file names, paths, commands, options, web addresses, backticks, names from the code or "
            f"commit numbers, and none of these words unless the person used them: {', '.join(WORDS)}. An answer that breaks this is refused.")


def refuse(what: str, text: str, limit: int, own: str) -> str:
    text = text.strip()
    if not text:
        raise Malformed(f"{what} is empty")
    if len(text) > limit:
        raise Malformed(f"{what} has {len(text)} characters, at most {limit:,} are allowed")
    if wrong := problems(text, own):
        raise Malformed(f"{what} is for a person who does not program: {'; '.join(wrong[:8])}")
    return text


def check(what: str, text: str, headings: tuple = PARTS, limit: int = 1200, own: str = "") -> dict:
    """{heading: text}, or Malformed with the reason. The headings are fixed, so code can put its own parts between them."""
    before, *rest = re.split(r"^#+ +(.+?)[ :]*$", text.strip(), flags=re.M)
    if tuple(rest[::2]) != headings:
        raise Malformed(f"{what} needs exactly these headings in this order: {', '.join(f'## {h}' for h in headings)}")
    if before.strip():
        raise Malformed(f"{what} has text before its first heading")
    refuse(what, text, limit, own)
    return {h: refuse(f"{what}, {h!r}", body, limit, own) for h, body in zip(rest[::2], rest[1::2])}


def decisions(meta: dict, own: str) -> list:
    """The choices that change what the owner gets. They are shown in the plain part, so the same rules hold."""
    found = meta.get("decisions")
    ok = isinstance(found, list) and all(
        isinstance(d, dict) and type(d.get("id")) is int and all(isinstance(d.get(k), str) for k in ("title", "why")) and isinstance(d.get("options"), dict)
        and len(d["options"]) > 1 and all(re.fullmatch("[A-Z]", o) and isinstance(v, str) for o, v in d["options"].items()) and d.get("default") in d["options"] for d in found)
    if not ok or len({d["id"] for d in found}) != len(found):
        raise Malformed("every decision needs its own number as id, a title, at least two options (A, B, ...) with text, a default that is one of them, and why")
    if len(found) > 4:
        raise Malformed(f"{len(found)} decisions are too many, at most 4 are allowed. Decide the technical ones yourself and list them in TECHNICAL_NOTES")
    if any(type(d.get("matters", True)) is not bool for d in found):
        raise Malformed("matters must be true or false in every decision")
    for d in found:
        for text in (d["title"], d["why"], *d["options"].values()):
            refuse(f"decision {d['id']}", text, 240, own)
    return found


def choices(found: list) -> str:
    """The decisions as the owner reads them, the recommended option first."""
    out = []
    for d in found:
        options = sorted(d["options"], key=lambda o: o != d["default"])
        out += [f"{d['id']}. {d['title']}", *(f"   {o}: {d['options'][o]}" + (f" (I recommend this: {d['why']})" if o == d["default"] else "") for o in options)]
    return "\n".join(out)


def sections(text: str) -> dict:
    """{heading: text} of a summary that was checked before."""
    _, *rest = re.split(r"^#+ +(.+?)[ :]*$", (text or "").strip(), flags=re.M)
    return {h: body.strip() for h, body in zip(rest[::2], rest[1::2])}


REST = "Everything else is as you read it before. The whole text is in the details."


def news(new: dict, old: dict) -> list:
    """Only the parts that he has not read in these words."""
    parts = [(h, t) for h, t in new.items() if not old or t.strip() != old.get(h, "").strip()]
    return parts if len(parts) == len(new) else [*parts, ("The rest", REST)]


def whole(new: dict, old: dict) -> list:
    """For the details, if the message shows only what changed."""
    return ["THE WHOLE TEXT", *(x for h, t in new.items() for x in (h.upper(), t, ""))] if len(news(new, old)) != len(new) or news(new, old)[-1:] == [("The rest", REST)] else []


def about(run) -> tuple:
    """The first part of every question that comes in the middle of the work: he may have forgotten what this is for."""
    s = run.s
    asked = (run.saved("00_brief.md") or s["goal"]).strip().split("\n")[0]
    asked = asked if len(asked) <= 220 else asked[:220].rsplit(" ", 1)[0] + " ..."
    return "What this is for", f"You asked for this: {asked}" + (f"\nWhat you get: {s['about']}" if s.get("about") and s["about"].strip() != asked else "")


# ---------------------------------------------------------------- one message

def message(run, first: str, parts: list, reply: list = (), details: list = ()) -> list:
    """first: one sentence. parts: (heading, text), empty ones are left out. reply: (what it means, what to type, what follows it).
    Details are sent as code: a messenger changes nothing in there, and a tap copies what is typed."""
    top = [f"{run.id} {runs.label(run)}: {first}"]
    for heading, text in parts:
        if text:
            top += ["", heading.upper(), text]
    if reply:
        top += ["", "HOW YOU ANSWER", *(f"{why}: `{command}`{f' and {then}' if then else ''}" for why, command, then in reply)]
    return pack(run, "\n".join(top), "\n".join([*runs.where(run), *details]))


def pack(run, top: str, exact: str) -> list:
    """The summary, and behind it everything exact as one block. On the phone a long block becomes a file (outbox.send). A line is never dropped."""
    parts = split(top, LIMIT - 60)
    parts = parts if len(parts) == 1 else [f"({n}/{len(parts)}) {run.id}\n{p}" if n > 1 else p + f"\n\n(1/{len(parts)}: more follows)" for n, p in enumerate(parts, 1)]
    if exact.strip():
        exact = exact.strip("\n").replace("```", "`\u200b``")       # it cannot end the code block
        parts[-1] += f"\n\nDETAILS\n```\n{exact}\n```"
    return parts


def split(text: str, room: int) -> list:
    parts, now = [], ""
    for line in text.split("\n"):
        for piece in [line[i:i + room - 1] for i in range(0, len(line), room - 1)] or [""]:
            if now and len(now) + len(piece) + 1 > room:
                parts.append(now.strip("\n"))
                now = ""
            now += piece + "\n"
    return [*parts, now.strip("\n")]


CODE = "your 6-digit code"
