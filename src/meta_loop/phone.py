"""Telegram, coming in. A small plugin inside Hermes hands over the raw text of the owner's message and drops the message, so no
model sees it (cockpit/hermes/plugin). Every answer goes back through the same sink as all other messages."""
import re
import tempfile
import time
from pathlib import Path

from . import council, gates, goal, ideas, outbox, plain, run as runs
from .bridge import HarnessError, file_lock
from .run import Run

HOW = "Something to build: `/ml new` and your idea\nSomething bigger, step by step: `/ml goal` and your idea\nSomething to think through: `/ml ideas` and your question\nLook at one run: `/ml` and its four characters\nSee all open runs: `/ml`"
ODD = {"edited": "I do not read edited messages, because the old text may already have counted. Please send it again as a new message.",
       "forwarded": "I do not act on forwarded messages. Please type or paste the text yourself.",
       "joined": "This arrived together with another message, so I am not sure what belongs to it. Please send it again on its own, starting with /ml."}


def heard(text: str, user: str, chat: str, thread: str, message: str, odd: str = "") -> None:
    """One message. Only the owner's own account counts, in the known group or in his own chat. Anybody else gets no answer."""
    t = runs.config("projects.yaml").get("telegram") or {}
    if not t or user != str(t["user"]) or chat not in (str(t["chat"]), str(t["user"])):
        return
    here = f"telegram:{chat}" + (f":{thread}" if thread else "")
    words = re.sub(r"\A\s*/?ml(?:@\w+)?(?=\s|\Z)", "", text, flags=re.I).strip()
    try:
        if odd:
            raise gates.Question(ODD[odd])
        if len(text) >= 4000:
            raise gates.Question("This message is too long. Telegram cuts long messages into pieces, so something could get lost. Please say it in at most 3,900 characters.")
        said = act(words, t, chat, thread, message, here)
    except gates.Question as q:
        said = [str(q)]
    except HarnessError as exc:
        said = [f"That did not work, and nothing was done.\n\nDETAILS\n{exc}"]
    first = words[:4].lower()
    run = first if re.fullmatch(r"[a-z0-9]{4}(?:\s.*)?", words[:5].lower(), re.S) and (runs.home() / "runs" / first).is_dir() else ""
    for part in said:                   # every message begins with its run or with "meta-loop: ", so the plugin knows a reply to it
        reply(part if run and re.match(rf"(?:\(\d+/\d+\) )?{run}\b", part) else f"{run or 'meta-loop'}: {part}", here)


ASKS = re.compile(r"\b(?:sit ?rep|status|progress|updates?|eta|news|how far|how long|how much longer|how (?:is|s|are|goes) (?:it|this|that|things|everything|we)|how(?: is|s)|where are (?:we|you)|"
                  r"(?:what|whats) (?:is )?(?:happening|going on|up)|(?:are|is) (?:you|it|this|we) (?:done|finished|ready|working|stuck)|still (?:working|running|building|going))\b|進度|进度|狀態|状态|怎麼樣|怎么样")
AROUND = set("""a an the and or any me my us i you we it this that is are s so far now yet still please plz pls thanks thank thx hey hi ok can could would give get got send show tell have has let know see want need
quick short brief current currently latest full on of for about with to at in doing going done finished ready working running building stuck things everything run goal project today right there what whats where how
long much longer more left take takes will be report overview check""".split())


def asks(words: str) -> bool:
    """Does he only want to know how it is going? Then nothing may be made of it but an answer: a plan would take "sitrep plz" as a change.
    Every word has to belong to such a question, so "update the opening hours" stays what it is."""
    low = " ".join(re.sub(r"[^\w\s]", " ", re.sub(r"[’']", "", words.lower())).split())
    return bool(ASKS.search(low)) and "update it" not in low and "update this" not in low and not set(re.findall(r"\w+", ASKS.sub(" ", low))) - AROUND


def how_it_goes(words: str) -> list | None:
    """The same question without a run, perhaps with a project: "webshop progress?". None: it is something else."""
    flat = lambda x: re.sub(r"[^a-z0-9]", "", x.lower())
    names = {w: [n for n in runs.config("projects.yaml")["projects"] if len(flat(w)) > 1 and flat(n).startswith(flat(w))] for w in words.split()}
    named = {n for w, found in names.items() if len(found) == 1 for n in found}
    if not asks(" ".join(w for w, found in names.items() if len(found) != 1)):
        return None
    going = [r for r in runs.all_runs() if r.state not in runs.FINISHED and (not named or r.s["project"] in named)]
    busy = [r for r in going if r.state not in runs.RESTING] or going
    return status(busy[0]) if len(busy) == 1 else [open_runs()]


def act(words: str, t: dict, chat: str, thread: str, message: str, here: str) -> list:
    """What to say now. Empty if the answer is already on its way through the outbox of the run."""
    first, rest = re.match(r"(\S*)\s*(.*)", words, re.S).groups()
    if first.lower() in ("", "status", "help"):
        return how_it_goes(words) if rest and how_it_goes(words) else ["\n\n".join([open_runs(), HOW])]
    if first.lower() in ("new", "ideas", "idea", "goal"):         # no run can be called idea or goal: their names have no i and no o
        return begin(rest, t, chat, thread, message, here, {"new": "standard", "goal": "goal"}.get(first.lower(), "ideas"))
    try:
        run = Run(first.lower())
    except HarnessError:
        if said := how_it_goes(words):
            return said
        raise gates.Question(f"There is no run called \"{first[:20]}\".\n\n{HOW}") from None
    if not rest or asks(rest):
        return status(run)
    run.log.append("heard", carrier="telegram", message=message, words=re.sub(r"\A\d{6}\b|\d{6}\s*\Z", "<code>", rest))
    try:
        said = gates.answer(f"ml {words}", "telegram")
    except gates.NotNow:                        # better than "ask me later": what he most likely wants to know
        return [*status(run), f"I did not use your message, because {run.id} asks nothing right now. To stop it: /ml {run.id} abort"]
    return [] if any(said == "\n".join(e["say"]) for e in run.log.read() if e["kind"] in outbox.SAID and e.get("say")) else [said]


def begin(idea: str, t: dict, chat: str, thread: str, message: str, here: str, profile: str = "standard") -> list:
    """A new run. It needs no code: until the owner says ok to the idea, it costs one or two calls."""
    question = profile == "ideas"
    known, word_ = runs.config("projects.yaml")["projects"], "new" if profile == "standard" else profile
    name = next((n for n, p in known.items() if thread and chat == str(t["chat"]) and str(p.get("topic", "")) == thread), None)
    if not name:                                # the first word names it: webshop, delta, gamma
        flat, word = lambda x: re.sub(r"[^a-z0-9]", "", x.lower()), (idea.split() or [""])[0]
        fits = [n for n in known if len(flat(word)) > 1 and flat(n).startswith(flat(word))]
        if len(fits) != 1 and idea:
            raise gates.Question(f"Which project is this for? Please put its name first, for example: /ml {word_} {next(iter(known))} and then your {'question' if question else 'idea'}.\n\nI know: {', '.join(known)}")
        name, idea = (fits or [None])[0], idea[len(word):].strip()
    if len(idea.split()) < 3:
        raise gates.Question(f"Please write your {'question' if question else 'idea'} after /ml {word_}, in a sentence or more.")
    origin = f"{here}/{message}"
    with file_lock(runs.home() / "new.lock", 10):       # Telegram may deliver a message twice
        if any(r.s.get("origin") == origin for r in runs.all_runs()):
            return []
        run = runs.create(idea, name, profile=profile)
        run.to("INIT", reply_to=here, origin=origin, say=plain.message(run, "I got your question." if question else "I got your idea.", [
            ("What happens next", "An AI writes it down in plain words, usually within a few minutes, and I send you that. " + (
                "Nothing is built." if question else "Nothing is built before you say yes to a plan."))],
            [("Stop it", f"/ml {run.id} abort", "")]))
    runs.start(run)
    outbox.kick(run)
    return []


def since(run: Run) -> str:
    minutes = (time.time() - run.s["since"]) / 60
    return f"{minutes:.0f} min" if minutes < 100 else f"{minutes / 60:.0f} h" if minutes < 2880 else f"{minutes / 1440:.0f} days"


def line(run: Run) -> str:
    stopped = run.state not in runs.RESTING and not runs.is_live(run)
    return f"{gates.phrase(run)}, since {since(run)}" + (". It was interrupted and goes on by itself within 5 minutes" if stopped else "")


def open_runs() -> str:
    is_open = lambda s: s["state"] not in runs.FINISHED or (s["state"] == "SHIPPED" and not s.get("merged"))
    return "\n".join(f"{r.id} {runs.label(r)}: {line(r)}{goal.where(r)}" for r in runs.all_runs() if is_open(r.s)) or "Nothing is waiting or running."


def status(run: Run) -> list:
    s = run.s
    if goal.shows(s):
        return goal.status(run, line(run))
    return plain.message(run, line(run), [("What it is about", s["goal"] if s["state"] == "ADVISED" else s.get("about") or run.saved("00_brief.md")[:300]), gates.advice(run) or ("", ""),
                                          ("What to do", ideas.the_list(run, s["actions"]) if s["state"] == "ADVISED" else "")], [],
                         [s["state"], s["goal"], *([s["why"][:400]] if s["why"] else []), *council.usage_lines(run)])


def reply(text: str, to: str) -> None:
    """Not part of a run's log, so it is not sent again if it gets lost: a refusal or a status."""
    with tempfile.NamedTemporaryFile("w", dir=runs.home(), prefix="reply-", suffix=".txt", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        try:
            if not outbox.send(Path(f.name), to):
                raise OSError(f"the answer could not be sent to {to}")
        finally:
            for file in runs.home().glob(f"*-{Path(f.name).stem}.md"):
                file.unlink()
