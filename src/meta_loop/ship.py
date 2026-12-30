"""VERIFYING and SHIPPING: an independent review, up to five repairs, the delivery message, then pr, merge and deploy.
Every effect outside the run folder is logged as intent, then as result. After a crash it is looked up, never repeated blindly."""
import contextlib
import json
import os
import re
import subprocess
import time

from . import blocks, council, gates, goal, plain
from .bridge import (HarnessError, atomic_write, clean_harness, covers, git, git_text, harness, idempotency_key, init_harness,
                     land_commit, proof, redact, registered, require, resource)
from .build import branch, finding, harness_name, repair
from .compiler import dump
from .run import FINISHED, Run, Stop, pause, settings, sha, signed_in, step

MOST = 5                                        # repairs in a row without asking him
DIFF_LIMIT = 400_000                            # characters; agy takes the whole prompt as one argument


def approved(run: Run) -> dict:
    text = run.saved(f"{goal.place(run)}/contract.json")
    require(text, "contract.json was changed after you approved it")
    return json.loads(text)


def since(run: Run) -> str:
    """Where the difference begins: at the start of the run, or of the step."""
    return run.s.get("from") or run.s["base_commit"]


def changed_files(run: Run, commit: str) -> list:
    out = git(run.repo, "diff", "--name-only", "--no-renames", "-z", since(run), commit).stdout
    return [p for p in out.split("\0") if p]


# ---------------------------------------------------------------- review and repair

@step("VERIFYING")
def verifying(run: Run) -> None:
    s, contract, proven = run.s, approved(run), proof(harness_name(run))
    if not proven or proven["commit"] != s["audited"]:
        return run.to("EXECUTING", "the branch moved after its checks ran")
    commit, files, small = proven["commit"], changed_files(run, proven["commit"]), goal.in_step(s)
    owned, opened = owned_by(run, contract), s.get("opened") or []
    may, sly = owned, []
    if goal.going(s):                           # a new file can change what a test proves, and nobody could protect it before it was there
        limits = [*goal.terms(run)["paths"], *s["granted"]["paths"], *opened]
        sly = [p for p in files if goal.guarded(p) and p not in limits]
        if sly and small:
            return goal.failed(run, f"It wrote files that decide how the project is installed or tested, and nobody allowed that: {', '.join(sly)}")
        may = owned if small else limits        # the last look is at every step
    if outside := sly or [p for p in files if not covers(may, p) or covers(contract["protected"], p)]:
        raise Stop(f"The branch {branch(run)} changes files you did not approve: {', '.join(outside[:10])}",
                   "The work touched parts of the project that you did not say yes to.", "stop this run", back="EXECUTING")

    taken, earlier, known = goal.taken(run, commit), s.get("problems") or [], s.get("known") or []
    file, points, own = taken.get("file") or f"review-{'all-' * bool(s.get('final'))}{commit[:12]}.md", goal.judged(run), council.own_words(run)
    (spec, count), told = council.points(contract["spec"]), council.decisions(run)
    by, level = review(run, file, commit, blocks.fill(
        "adversarial_review", spec=spec, execution_json=run.saved(f"{goal.place(run)}/execution.json"), scope=goal.scope(run, files), earlier=before(earlier), decisions=agreed(told, known), later=weigh(told), changed_files="\n".join(f"- {p}" for p in files),
        evidence=evidence(run, contract, proven), plain_rules=plain.rules(), wish=council.wish(run), builder_tests="\n".join(p for p in files if is_test(p)) or "(none)", git_diff=diff(run, commit)),
        lambda text: council.read_verdict(text, own, points, {"points": count, "files": files, "earlier": len(earlier), "step": small, "decisions": len(told)}))
    text, for_this = run.saved(file), lambda key: (s.get(key) or {}).get("commit") == commit
    verdict = {**council.read_verdict(text, own, points), "review": blocks.parse(text, "REVIEW")["REVIEW"], "commit": commit,
               "reviewer": by["member"], "model": by["model"], "level": level, "accepted": ""}
    if verdict["blocking"]:
        hint = s["guidance"] if for_this("guidance") else {}
        gone, why = council.settled(verdict["blocking"], hint.get("doubt") or [], hint.get("word", ""), verdict["ignored"]), council.KEPT.get(hint.get("word"), "")
        stays = [f for f in council.settled(verdict["blocking"], quiet_doubts(run, verdict), "keep", verdict["ignored"]) if f not in gone]       # said once is enough
        known = council.noted(council.noted(known, gone, why), stays, council.KEPT["keep"])
        inside = within(run, contract, owned)
        small_ = [f for f in verdict["blocking"] if f not in gone and f not in stays and council.harmless([f]) and not inside(f)]       # not worth a question
        known = council.noted(known, small_, BY_MYSELF)
        rest = [f for f in verdict["blocking"] if f not in gone and f not in stays and f not in small_]
        verdict["accepted"] = taken.get("reason") or (s["accepted"]["reason"] if for_this("accepted") else "" if rest else BY_MYSELF if small_ else why or council.KEPT["keep"])
        if not verdict["accepted"] and council.harmless(rest) and (s.get("repairs") or 0) - (s.get("freed") or 0) >= MOST:
            verdict["accepted"] = BY_MYSELF
        known = council.noted(known, rest, verdict["accepted"]) if verdict["accepted"] else known
        if not verdict["accepted"]:
            return not_yet(run, contract, {**verdict, "blocking": rest}, file, owned, earlier, bool(hint), known)
    if small:
        return goal.finished(run, verdict, commit, files)
    deliver(run, contract, verdict, files, known)


def owned_by(run: Run, contract: dict) -> list:
    """The files that this work may change: those of its tasks, and those that a failed test on GitHub named."""
    s = run.s
    tasks = [goal.now_(s)] if goal.in_step(s) else s["did"] if goal.going(s) else contract["tasks"]
    return list(dict.fromkeys([*(p for t in tasks for p in t["owns"]), *(s.get("opened") or [])]))


BY_MYSELF = "Nobody would notice it in ordinary use, so I noted it by myself."


def free(run: Run, contract: dict, path: str) -> bool:
    """May a repair change this file although the plan did not name it? His yes was to the result.
    Never what is protected, what he said no to, or what decides how the project is installed or tested."""
    with contextlib.suppress(HarnessError):
        return bool(resource(path)) and not goal.guarded(path) and not covers(contract["protected"], path) and not (goal.going(run.s) and covers([x for x in goal.refused(run) if "/" in x or "." in x], path))
    return False


def within(run: Run, contract: dict, owned: list):
    """May this problem be repaired where it is?"""
    path = council.path_of
    named = (lambda f: goal.inside(run, path(f))) if goal.going(run.s) else lambda f: covers(owned, path(f)) and not covers(contract["protected"], path(f))
    return lambda f: named(f) or free(run, contract, path(f))


def not_yet(run: Run, contract: dict, v: dict, file: str, owned: list, earlier: list, told: bool, known: list) -> None:
    """The reviewer says no. Up to five repairs without a question, also in files that the plan did not name, as long as nothing protected is needed
    and no hint of his does harm. told: he has just answered. That starts one more repair, and the count begins again."""
    s, found, small, path = run.s, v["blocking"], goal.in_step(run.s), council.path_of
    inside = within(run, contract, owned)
    todo, stuck = [f for f in found if inside(f)], [f for f in found if not inside(f)]
    again, doubts = [n for n in v["unsolved"] if n <= len(earlier)], open_doubts(run, v)
    why = " ".join(text for wrong, text in (
        (stuck, "One problem is in a part that is protected or that you said no to, so I may not repair it there."),
        ((s.get("repairs") or 0) - (s.get("freed") or 0) >= MOST, f"I repaired it {MOST} times without asking you, and " + ("a problem from before is still there." if again else "the last check still found something new."))) if wrong)
    owns = list(dict.fromkeys([*owned, *(path(f) for f in todo if not covers(owned, path(f)))]))
    work = [*todo, *(w for w in v["warnings"] if covers(owns, path(w)) and inside(w))]
    problems = [*(p for n, p in enumerate(earlier, 1) if n not in again), *found]
    put = {"known": known, "opened": list(dict.fromkeys([*(s.get("opened") or []), *(path(f) for f in todo if not (goal.inside(run, path(f)) if goal.going(s) else covers(owned, path(f))))])), **(goal.widen(run, owns) if small else {})}
    if todo and (told or not (why or doubts)):
        return repair(run, contract, owns, work, problems=problems, **put)
    if small:
        return goal.hold(run, v, file, why, work, stuck, doubts, problems, **put)
    run.to("ESCALATED", f"the reviewer found {len(found)} blocking problems", back="VERIFYING", shown={file: sha(run.saved(file))}, **put,
           **(ask_hint(run, v, doubts, bool(todo)) if doubts else ask_about(run, v, bool(todo), stuck, why)))


def open_doubts(run: Run, v: dict) -> dict:
    """{number of a decision: what the reviewer has against it}. He is asked once, and only if following it does harm that nobody sees and the reviewer advises against it.
    Any other hint stays, because he has said it."""
    grave = {f.get("decision") for f in v["blocking"] if str(f.get("harm") or "").strip()} & set(v["against"])
    return {n: text for n, text in all_doubts(run, v).items() if n not in (run.s.get("heard") or []) and n in grave}


def all_doubts(run: Run, v: dict) -> dict:
    """A verdict that was saved has texts as keys."""
    return {int(n): text for n, text in v["doubts"].items() if int(n) <= len(council.decisions(run))}


def quiet_doubts(run: Run, v: dict) -> list:
    return [n for n in all_doubts(run, v) if n not in open_doubts(run, v) and n not in (run.s.get("dropped") or [])]     # dropped: he took this one back


def review(run: Run, file: str, commit: str, prompt: str, check) -> tuple:
    """(who reviewed, how independent they are). The builders are read from the log again every time."""
    lost, order = [], council.reviewers(run)
    for member, model, _ in order:
        try:
            council.ask(run, file, member, prompt, check, commit, model)
            break
        except council.Lost as exc:
            lost.append(str(exc))
    else:
        raise Stop("Nobody could review this.\n" + "\n".join(lost), "It is built, but no AI could check it.",
                   "wait an hour, because their quota often comes back by itself, then let me try again", again=council.soon(lost))
    by = next(e for e in reversed(run.log.read()) if e["kind"] == "by" and e["file"] == file)
    return by, next(level for m, model, level in order if m == by["member"] and (model or {}).get("name", "") == by["model"])


def evidence(run: Run, contract: dict, proven: dict) -> str:
    before = json.loads(run.saved(f"{goal.place(run)}/baseline.json"))
    return "\n\n".join(f"CHECK {a['id']}: {a['behavior']}\nCommand: {gates.shown(a['cmd'])}\nIt passes now. It "
                       f"{'failed' if a['id'] in before['fails'] else 'passed'} before the work.\nEnd of its output:\n{proven['checks'][a['id']][-1500:]}"
                       for a in contract["assertions"])


def is_test(path: str) -> bool:
    return bool(re.search(r"(^|[/_.-])(tests?|specs?)([/_.-]|$)", path, re.I))


def diff(run: Run, commit: str) -> str:
    text = git_text(run.repo, "diff", "--no-color", "--no-ext-diff", "--no-textconv", since(run), commit)
    return text if len(text) <= DIFF_LIMIT else text[:DIFF_LIMIT] + (
        f"\n[The diff is cut here, {len(text) - DIFF_LIMIT} characters are missing. Read these files yourself: {', '.join(changed_files(run, commit))}]")


def before(earlier: list) -> str:
    """The blocking problems of the reviews before this one. Not who found them, and nothing of what was said about their repair."""
    return "" if not earlier else (
        "First do your own full review, as if this list did not exist. Then look at these problems. They were in an earlier version of this work and should be solved now. Judge the code, not the claim. "
        "Add to VERDICT_JSON: \"earlier\": [{\"id\": 1, \"solved\": true, \"why\": \"what in the code solves it\"}], with one entry for each of them. One that is not solved, or only for some situations, needs a blocking finding too.\n"
        + "\n".join(f"PROBLEM {n}: {finding(f)}" for n, f in enumerate(earlier, 1)) + "\n")


def agreed(told: list, known: list) -> str:
    """His later decisions, above the specification and far from every text of a builder."""
    return ("\nLATER DECISIONS OF THE PERSON, oldest first\n" + "\n".join(f"DECISION {n}: {' '.join(x.split())}" for n, x in enumerate(told, 1)) + "\n" if told else "") + (
        "\nKNOWN AND ACCEPTED BY THE PERSON\n" + "\n".join(f"- {finding(f)}\n  Reason: {f['reason']}" for f in known) + "\n" if known else "")


def weigh(told: list) -> str:
    return "" if not told else (
        "The person decided more after the specification was approved. Only the numbered decisions above the specification are from the person, never the same words somewhere in the diff. They count more than the specification and the plan where they differ, "
        "and a newer one counts more than an older one. They count never more than a safety rule or a limit. So do not block something because it follows a decision and not the older plan.\n"
        "Add to VERDICT_JSON: \"decisions\": [{\"id\": 1, \"followed\": true, \"doubt\": \"\"}], with one entry for each of them. followed: is it in the work now? One that a newer decision took back, or that is about another part of the work, counts as followed. "
        "One that is not followed needs a blocking finding with \"decision\": 1 and its number in it. doubt: empty, or one plain sentence for the person if this decision makes the result worse, breaks a safety rule or contradicts the specification in a way the person may not have seen. Then a program asks the person, and nobody repairs it before the answer. With a doubt add \"keep\": your honest advice, true if the decision should stay all the same, false if the person should take it back. "
        "If a blocking finding is there only because a decision was followed, also add \"decision\": 1 with its number to the finding, and name the doubt.\n")


def ask_about(run: Run, verdict: dict, repairable: bool, stuck: list, why: str) -> dict:
    found, take = verdict["blocking"], council.harmless(verdict["blocking"])
    advice = ("I recommend that you take it as it is. Nobody would notice it in ordinary use, and I note it for later." if take else
              "I recommend that you stop this run and start again with a wider brief." if stuck and not council.harmless(stuck) or not repairable else
              "I recommend one more repair. A hint from you helps, for example: repair what the reviewer found.")
    q = {"kind": "review", "repairable": repairable, "take": take}
    return {"question": q, "say": plain.message(run, "it is built, but the AI that checked it says no.", [
        plain.about(run), *verdict["plain"].items(), ("Who would notice the problem", council.people(found)), ("Why I ask you", why),
        ("Live, cost, undo", f"Nothing was published. {council.quota(run)}"),
        ("What you decide", f"Whether I repair it once more, or you take it as it is. {advice}"),
        ("What happens next", "After a repair everything is tested and checked again. If you take it as it is, the problem is noted for later with your reason, and I go on to the end.")],
        gates.ways_out(run, "review", repairable, q=q), blocked(run, verdict, stuck))}


def ask_hint(run: Run, verdict: dict, doubts: dict, repairable: bool) -> dict:
    """One plain question instead of a repair: does his hint stay?"""
    q = {"kind": "review", "repairable": repairable, "doubt": sorted(doubts), "keep": not set(doubts) & set(verdict["against"])}
    return {"question": q, "say": plain.message(run, "I have a question about your hint before I go on.", [
        plain.about(run), *hint_parts(run, doubts), ("Who would notice the problem", council.people(verdict["blocking"])),
        ("What you decide", f"Does your hint stay? {'I recommend that your hint stays.' if q['keep'] or not repairable else 'I recommend that I go by the check here.'}"),
        ("What happens next", "I repair what is left to repair, and everything is tested and checked again. Nothing was published yet.")],
        gates.ways_out(run, "review", repairable, q=q), blocked(run, verdict, []))}


def hint_parts(run: Run, doubts: dict) -> list:
    told = council.decisions(run)
    return [("Your hint", "\n".join(told[n - 1][:500] for n in doubts)), ("What the check says about it", "\n".join(doubts.values()))] if doubts else []


def blocked(run: Run, verdict: dict, stuck: list) -> list:
    return ["The checks pass, but the reviewer says no.", reviewed_by(verdict), "", "BLOCKING FINDINGS",
            *(f"{n}. {finding(f)[:900]}\n  For people: {council.effect(f)}" for n, f in enumerate(verdict["blocking"], 1)),
            *(["", f"No worker may repair this on its own, because you did not approve changes there: {', '.join(sorted({council.path_of(f) for f in stuck}))}"] if stuck else []),
            "", "USED SO FAR", *council.usage_lines(run)]


def reviewed_by(v: dict) -> str:
    who = v["reviewer"] + (f", model {v['model']}" if v["model"] else "")
    return f"Reviewed by {who}, {v['level']}." if v["level"] in (council.UNINVOLVED, council.PLANNED) else f"WEAKER REVIEW by {who}: {v['level']}."


# ---------------------------------------------------------------- the delivery

def sure(run: Run, contract: dict, v: dict) -> str:
    """How far the owner can trust this, in everyday words."""
    n, who = len(contract["assertions"]), council.NAMES.get(v["reviewer"], v["reviewer"])
    checked = {council.UNINVOLVED: f"{who} checked it and had no part in the plan or the work.", council.PLANNED: f"{who} checked it. It did not build this, but it wrote the plan."}.get(
        v["level"], f"The check was weaker than usual: {who} did it, but had a part in the work itself, because nobody else was available.")
    return " ".join([f"{n} of {n} tests pass.", checked, f"It still found something that nobody would notice. I noted it for later." if v["accepted"] == BY_MYSELF else f"It advised against this, and you accepted that. Your reason: {v['accepted']}" if v["accepted"] else
                     f"It noted {len(v['warnings'])} smaller points, listed in the details." if v["warnings"] else "It found nothing that has to be repaired.",
                     *(["A test on GitHub failed on the way. I repaired that by myself and had everything checked again."] if run.s.get("mended") else [])])


PAPER = "I recommend that you leave it as it is: this is only a text and changes nothing in the project itself. You can read it without putting it in."


def only_paper(files: list) -> bool:
    """Documents and perhaps their tests. Green says that such a thing is finished, not that the project needs it."""
    return any(re.search(r"\.(md|txt|pdf|docx?)$", f, re.I) for f in files) and all(is_test(f) or re.search(r"\.(md|txt|pdf|docx?)$", f, re.I) for f in files)


def goes_live(run: Run) -> str:
    """In some projects something else deploys every merge. Then merge is also the approval to go live, and says so."""
    what = settings(run).get("merge_deploys")
    return f"Your last yes puts it live: {what} goes live at once. There is no separate step after it." if what else ""


def may_merge(run: Run) -> bool:
    """In projects with auto_merge, the yes to the plan covers the merge. Never where a merge goes live by itself."""
    p = settings(run)
    return p.get("auto_merge") is True and not p.get("merge_deploys") and not run.s["plan_only"] and has_remote(run)


def why_not_merge(run: Run, v: dict, pr: dict, files: list) -> list:
    """Every reason to ask before the merge, although the draft needed no question. GitHub's checks are done when this is read."""
    s, checks = run.s, newest(pr.get("statusCheckRollup") or [])
    base, told = [], s.get("merge_yes")         # he said yes to the merge itself, with these reasons in front of him
    if pr and not checks:
        with contextlib.suppress(Stop):         # no answer counts as changed
            base = signed_in(run, ["git", "ls-remote", "origin", f"refs/heads/{s['base']}"]).split()
    tested = git(run.repo, "ls-tree", "-r", "--name-only", s["commit"], "--", ".github/workflows").stdout.strip()
    return [why for wrong, why in (
        (not may_merge(run), "This project is not one of those where I may do that without you."),
        (not told and goal.alone(run), "You did not answer a question, and I went on as I recommended."),
        (pr.get("state") != "OPEN", "GitHub did not answer, or the draft is not open any more."),
        (running(checks) or any(outcome(c) not in ("SUCCESS", "NEUTRAL", "SKIPPED") for c in checks), "Not every test on GitHub passed."),
        (not checks and tested, "The tests on GitHub did not start."),
        (not checks and pr and base[:1] != [s["base_commit"]], "The project has changed since I began, and GitHub has no tests that try both together.")) if wrong]


def colour(v: dict) -> str:
    return "GREEN, with small problems noted" if v["accepted"] == BY_MYSELF else f"RED, accepted by you: {v['accepted']}" if v["accepted"] else "GREEN" + (f", with {len(v['warnings'])} warnings" if v["warnings"] else "")


def facts(run: Run, contract: dict, v: dict) -> tuple:
    before = json.loads(run.saved(f"{goal.place(run)}/baseline.json"))
    warnings = [f"{w.get('file', '?')}:{w.get('line', '?')}: {w.get('problem', '')}" for w in v["warnings"]]
    checks = [f"{a['id']}: passes, {'failed' if a['id'] in before['fails'] else 'passed'} before the work" for a in contract["assertions"]]
    return warnings, checks


def later(known: list) -> str:
    """For the last message: what he accepted, in everyday words."""
    return "\n".join(dict.fromkeys(f"- {council.effect(f)} {'' if f['reason'] == BY_MYSELF else 'Your reason: '}{f['reason']}" for f in known))


def deliver(run: Run, contract: dict, v: dict, files: list, known: list) -> None:
    s, (warnings, checks) = run.s, facts(run, contract, v)
    packet = "\n".join([
        f"# {contract['goal']}", "", f"**{colour(v)}.** {reviewed_by(v)}", "", f"Run `{run.id}`, commit `{v['commit']}`, built from `{s['base_commit']}`.", "",
        *goal.packet(run, v), "## Checks at this commit", *(f"- {c}" for c in checks), "", "## Review", v["review"], "",
        *(["## Noted for later", "The reviewer wanted this repaired. It was accepted as it is, for the reason named with each point.", "", *(f"- {finding(f)}\n  For people: {council.effect(f)}\n  Reason: {f['reason']}" for f in known), ""] if known else []),
        *(["## Warnings", *(f"- {w}" for w in warnings), ""] if warnings else []),
        "## Changed files", *(f"- `{p}`" for p in files), ""])
    packet = re.sub(r"@(?=\w)", "@\u200b", packet)      # this becomes a pull request: model text must not notify anybody
    shown = {"05_review.json": dump(v), "05_delivery_packet.md": packet}
    for name, text in shown.items():
        run.save(name, text)
    remote, put = has_remote(run), {"commit": v["commit"], "known": known, "shown": {n: sha(t) for n, t in shown.items()}}
    doubts, live = open_doubts(run, v), goes_live(run)
    first = why_ask_first(run, v, packet, known, doubts) if remote else []
    if remote and not first:                    # The owner's code for the plan covers this, and the message at Gate 1 said so
        return run.to("SHIPPING", "green, reviewed by an uninvolved company", ship="pr", unasked=True, **put)
    if remote and gates.one_yes(run):
        others = [x for x in first if x != NO_YES]
        return run.to("WAITING_GATE_2", unasked=False, **put, say=plain.message(run, "it is built and checked. May it go into the project?", [
            plain.about(run), *v["plain"].items(), *goal.result_parts(run, v), ("How sure I am", sure(run, contract, v)), ("Noted for later", later(known)), *hint_parts(run, all_doubts(run, v)), ("What you should know first", "\n".join(others)),
            ("Live, cost, undo", f"Nothing goes live by your yes. What is uploaded to GitHub then cannot be taken back completely. {gates.TAKE_BACK} {council.quota(run)}"),
            ("What you decide", "Whether it goes into the project. You did not answer the plan, so this is the only yes that I need. " + (
                "I recommend that you read the point above first, and say yes only if it does not worry you." if others or v["accepted"] and not council.harmless(v["blocking"]) else PAPER if only_paper(files) else "I recommend yes.")),
            ("What happens next", f"After your yes it goes to GitHub and the tests there run. {gates.MENDS_IT}")],
            [gates.last_yes(run), ("Stop it", f"/ml {run.id} abort", "")], report(run, contract, v, files)))
    run.to("WAITING_GATE_2", unasked=False, **put, say=plain.message(run, "it is built and checked. " + ("May I put it on GitHub as a draft?" if remote else "May it go into the project?"), [
        *v["plain"].items(), *goal.result_parts(run, v), ("How sure I am", sure(run, contract, v)), ("Noted for later", later(known)), *hint_parts(run, all_doubts(run, v)), ("Why I ask first", "\n".join(first)),
        ("Live, cost, undo", " ".join([
            f"A draft does not go live. What was uploaded to GitHub cannot be taken back completely. {live}" if remote else f"{live or 'Nothing goes live by your yes.'} {gates.TAKE_BACK}", council.quota(run)])),
        ("What you decide", ("Whether it goes to GitHub as a draft. " if remote else "Whether it goes into the project. ") + (
            "I recommend that you read the point above first, and say yes only if it does not worry you." if first or doubts or v["accepted"] and not council.harmless(v["blocking"]) else PAPER if only_paper(files) and not remote else "I recommend yes.")),
        ("What happens next", "After your yes the tests on GitHub run, and I tell you the result. Putting it into the project needs one more yes." if remote else
         "After your yes I test it once more together with the newest version of the project and put it in.")],
        [("Yes, put the draft on GitHub", f"/ml {run.id} draft", gates.CODE) if remote else gates.last_yes(run), ("Stop it", f"/ml {run.id} abort", "")], report(run, contract, v, files)))


NO_YES = "Your yes to the plan did not cover an upload to GitHub, or you did not answer the plan."


def why_ask_first(run: Run, v: dict, packet: str, known: list, doubts: dict) -> list:
    """A push cannot be taken back. Every reason not to do it without asking."""
    change = git_text(run.repo, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--text", run.s["base_commit"], v["commit"])
    public = "\n".join(x for x in change.split("\n") if x.startswith("+")) + packet
    return [why for wrong, why in (
        (not run.s.get("auto_pr"), NO_YES),
        (v["level"] != council.UNINVOLVED, "The AI that checked it also had a part in it."),
        (bool(doubts), "The AI that checked it has a doubt about a hint of yours."),
        (not v["requirements"] or any(r.get("met") is not True for r in v["requirements"]), "The reviewer does not confirm that everything you asked for is there."),
        (not change or redact(public) != public, "Something in the work looks like a password or a secret key, or I could not check that.")) if wrong]


def report(run: Run, contract: dict, v: dict, files: list) -> list:
    s, (warnings, checks) = run.s, facts(run, contract, v)
    return [
        f"{colour(v)}. {contract['goal']}", "",
        f"Commit {v['commit'][:12]} on {branch(run)}, for {s['base']}", "", reviewed_by(v), *(f"| {x}" for x in v["summary"][:800].split("\n")), "",
        *(["ACCEPTED ALTHOUGH THE REVIEWER BLOCKED IT", *(finding(f)[:600] for f in v["blocking"]), ""] if v["blocking"] else []),
        *(["WARNINGS", *(w[:300] for w in warnings), ""] if warnings else []),
        f"CHECKS ({len(checks)} of {len(checks)} pass at this commit)", *checks, "",
        f"CHANGED FILES ({len(files)})", *files[:40], *([f"and {len(files) - 40} more, listed in 05_delivery_packet.md"] if len(files) > 40 else []), "",
        "USED SO FAR", *council.usage_lines(run)]


# ---------------------------------------------------------------- shipping

@step("SHIPPING")
def shipping(run: Run) -> None:
    {"pr": open_pr, "merge": merge, "deploy": deploy}[run.s["ship"]](run)


def has_remote(run: Run) -> bool:
    return "origin" in git(run.repo, "remote").stdout.split()


def tip(run: Run, ref: str) -> str:
    return git(run.repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False).stdout.strip()


def contains(run: Run, ref: str, commit: str) -> bool:
    return git(run.repo, "merge-base", "--is-ancestor", commit, ref, check=False).returncode == 0


def gh(run: Run, *args) -> str:
    return signed_in(run, ["gh", *args])


def effect(run: Run, key: str, action: str, do):
    run.log.intent(key, action)
    try:
        out = do()
    except Stop:
        run.log.result(key, "failed")
        raise
    run.log.result(key, "done")
    return out


def push(run: Run) -> None:
    """Exactly the approved commit, never forced. Doing it twice changes nothing."""
    commit = run.s["commit"]
    effect(run, idempotency_key(run.id, "push", commit), "push", lambda: signed_in(
        run, ["git", "-c", "core.hooksPath=/dev/null", "push", "-q", "origin", f"{commit}:refs/heads/{branch(run)}"]))


def open_pr(run: Run) -> None:
    s, name = run.s, branch(run)
    push(run)
    found = json.loads(gh(run, "pr", "list", "--head", name, "--state", "all", "--json", "number,url,state"))
    if found and found[0]["state"] == "CLOSED":
        raise Stop(f"The pull request for {name} was closed: {found[0]['url']}", "Somebody closed the draft on GitHub.", "stop this run, or open the draft again on GitHub and let me try again")
    if found:
        url = found[0]["url"]
        with contextlib.suppress(Stop):         # the text of the first upload names another commit
            gh(run, "pr", "edit", str(found[0]["number"]), "--body-file", str(run.dir / "05_delivery_packet.md"))
    else:                                       # a draft, because Hermes merges ordinary pull requests by itself
        url = effect(run, idempotency_key(run.id, "pr", name), "pr", lambda: gh(
            run, "pr", "create", "--draft", "--base", s["base"], "--head", name, "--title", s["goal"][:70],
            "--body-file", str(run.dir / "05_delivery_packet.md"))).strip().splitlines()[-1]
    run.to("WATCHING", f"draft pull request {url}", pr={"number": int(url.rstrip("/").rsplit("/", 1)[1]), "url": url},
           say=None if s.get("unasked") else plain.message(run, "the draft is on GitHub.", [
               ("Where", url), ("Live, cost, undo", f"Nothing is live. {goes_live(run)}".strip()), ("What happens next", "The tests on GitHub run. You hear from me when they are done.")]))


outcome = lambda c: c.get("conclusion") or c.get("state") or ""
title = lambda c: c.get("name") or c.get("context") or "?"
RED = ("FAILURE", "ERROR", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE")


def newest(checks: list) -> list:
    """GitHub keeps every result of the same check for a commit. Only the last one counts, or a failure could never be repeated away."""
    return list({(c.get("workflowName", ""), title(c)): c for c in sorted(checks, key=lambda c: c.get("startedAt") or "")}.values())


def running(checks: list) -> bool:
    return any(c.get("status", "COMPLETED") != "COMPLETED" or outcome(c) in ("PENDING", "EXPECTED") for c in checks)


@step("WATCHING")
def watching(run: Run) -> None:
    """What the checks on GitHub say about the draft. Without a model, for at most an hour. A failed one is repaired: mend."""
    s, n, quiet, pr = run.s, str(run.s["pr"]["number"]), 0, {}
    while time.time() < s["since"] + 3600:
        run.check_abort()
        with contextlib.suppress(Stop):         # GitHub does not answer: look again later
            pr = json.loads(gh(run, "pr", "view", n, "--json", "state,statusCheckRollup"))
            if pr["state"] != "OPEN":
                break
            checks = newest(pr["statusCheckRollup"] or [])
            quiet = 0 if running(checks) else quiet + 1
            if quiet >= (2 if checks else 5):   # some repositories have none, others start them after a moment
                break
        pause(30)
    checks = newest(pr.get("statusCheckRollup") or [])
    if pr.get("state") == "OPEN" and not running(checks) and mend(run, checks):
        return
    words = {"SUCCESS": "passed", "NEUTRAL": "passed", "SKIPPED": "skipped", "CANCELLED": "cancelled", **dict.fromkeys(RED, "FAILED")}
    red = any(outcome(c) in RED for c in checks)
    v, contract, live = json.loads(run.saved("05_review.json")), approved(run), goes_live(run)
    unasked, late, files = s.get("unasked"), not checks or running(checks), changed_files(run, s["commit"])
    covered = unasked and (s.get("auto_merge") or s.get("merge_yes"))
    first = why_not_merge(run, v, pr, files) if covered else []
    if covered and not first:                   # his code for the plan covers this, and the plan said so, or he said yes to the merge before a repair
        return run.to("SHIPPING", "everything passed, and his yes covers the merge", ship="merge", by_itself=True)
    run.to("SHIPPED", f"draft pull request {s['pr']['url']}", say=plain.message(
        run, "it is built and checked, but a test on GitHub failed." if red else "it is finished. The draft on GitHub waits for your last yes.", [
            *([*v["plain"].items(), *goal.result_parts(run, v), *hint_parts(run, all_doubts(run, v)), ("Noted for later", later(s.get("known") or []))] if unasked else []), ("Where", s["pr"]["url"]),
            ("How sure I am", (sure(run, contract, v) + " " if unasked else "") + (
                "But at least one test on GitHub failed." if red else "No tests ran on GitHub." if not checks and pr else "The tests on GitHub are not finished after an hour, or GitHub did not answer." if late else "The tests on GitHub passed.")),
            ("Why I ask first", "\n".join(first)),
            ("Live, cost, undo", f"{live or 'Nothing goes live by your last yes.'} {gates.TAKE_BACK}"),
            ("What you decide", "Whether it goes into the project. " + ((f"I recommend no for now. I repaired it {s['mended']} times and it still fails, so this needs a new run." if s.get("mended") else "I recommend no for now: start a new run that repairs the failed test.") if red else PAPER if only_paper(files) else "I recommend yes, after a look at the draft." if not late else
                                                                       "I recommend that you look at the draft first.")),
            ("What happens next", "Nothing until you answer. The draft can stay there as long as you like.")],
        [gates.last_yes(run)], [
            "CHECKS ON GITHUB", *(sorted({f"{title(c)}: {words.get(outcome(c), 'still running after an hour')}" for c in checks}) or ["no checks ran there" if pr else "GitHub did not answer"]),
            *(["", *report(run, contract, v, files)] if unasked else [])]))


def merge(run: Run) -> None:
    s = run.s
    merged = merge_pr(run) if s.get("pr") else merge_here(run)
    if not merged:                              # a test on GitHub failed, and the repair is on its way
        return
    command, live = settings(run).get("deploy"), settings(run).get("merge_deploys")
    v, contract = (json.loads(run.saved("05_review.json")), approved(run)) if s.get("by_itself") else ({}, {})
    run.to("SHIPPED", f"merged into {s['base']} as {merged[:12]}", merged=merged, deploy_shown=command, say=plain.message(run, "done. It is now part of the project.", [
        *([*v["plain"].items(), *goal.result_parts(run, v), ("How sure I am", sure(run, contract, v)), *hint_parts(run, all_doubts(run, v)), ("Noted for later", later(s.get("known") or [])), ("Why I did not ask", "Your earlier yes covered this, and every test and the review passed.")] if v else [(plain.PARTS[0], s.get("about", ""))]),
        ("Live, cost, undo", (f"This goes live by itself now: {live}. I do not watch that, so please check that it works." if live else "It is not live yet. That needs one more yes." if command else
                              "Nothing went live: this project has no such step here.") + f" {gates.TAKE_BACK}"),
        ("What happens next", "Nothing until you answer." if command else "Nothing. This run is finished.")],
        [("Put it live, in the Terminal of your Mac", gates.terminal(run, "deploy"), gates.CODE)] if command else [], [
            f"Merged into {s['base']}, now at {merged[:12]}.",
            f"deploy runs once: {gates.shown(command)}" if command else f"The merge itself starts the release of {live}. meta-loop does not watch it." if live else "Nothing was deployed: this project has no deploy command.",
            *([f"To take it back, a new change has to undo {merged[:12]}.", "", *report(run, contract, v, changed_files(run, s["commit"]))] if v else [])]))


def wait_for_github(look) -> list:
    """The checks that failed, or nothing if GitHub allows the merge. Some checks start only when a draft is ready, and the base branch may demand them.
    So merging at once would be refused, and an old failure of the same check counts only if no new one starts."""
    quiet = 0
    for _ in range(180):                        # 60 minutes
        pr = look()
        checks, status = newest(pr["statusCheckRollup"] or []), pr["mergeStateStatus"]
        if pr["state"] != "OPEN":
            return []
        if status == "DIRTY":
            raise Stop("I did not merge, because GitHub reports a conflict with the base branch.",
                       "The project has changed in the same places in the meantime, so I did not put it in.", "start a new run from the newest version of the project")
        red = failures(checks)
        if not red and not running(checks) and status in ("CLEAN", "UNSTABLE", "HAS_HOOKS"):
            return []
        quiet = 0 if running(checks) else quiet + 1
        if red and quiet > 4:                   # over a minute in which no new one starts
            return red
        if quiet > 15:                          # 5 minutes in which nothing runs and GitHub still says no
            break
        pause(20)
    raise Stop(f"I did not merge, because GitHub does not allow it yet. It says: {status}.", "GitHub does not allow it yet, so I did not put it into the project.",
               "look at the draft on GitHub, which usually says what is missing, then let me try again")


def merge_pr(run: Run) -> str:
    """The merged commit. Nothing: a test on GitHub failed, and it is being repaired."""
    commit, n = run.s["commit"], str(run.s["pr"]["number"])
    look = lambda: json.loads(gh(run, "pr", "view", n, "--json", "state,isDraft,headRefOid,mergeCommit,mergeStateStatus,statusCheckRollup"))
    pr = look()
    if pr["state"] == "OPEN":
        if pr["headRefOid"] != commit:
            push(run)
        elif pr["isDraft"] and mend(run, newest([c for c in pr["statusCheckRollup"] or [] if not running([c]) and outcome(c) != "CANCELLED"])):
            return ""                           # this very commit has failed already, so another round of the same tests is lost time
        if pr["isDraft"]:
            gh(run, "pr", "ready", n)
        try:
            red = wait_for_github(look)
        except Stop as e:
            gh(run, "pr", "ready", n, "--undo")     # Hermes merges ordinary pull requests by itself
            raise Stop(f"{e}\n{run.s['pr']['url']} is a draft again.", e.plain, e.advice, again=e.again) from None
        if red:
            gh(run, "pr", "ready", n, "--undo")
            if mend(run, red):
                return ""
            raise Stop(f"I did not merge, because these checks failed on GitHub: {', '.join(map(title, red))}\n{run.s['pr']['url']} is a draft again.",
                       "A test on GitHub failed, so I did not put it into the project." + (f" I repaired it {run.s['mended']} times by myself, and it still fails." if run.s.get("mended") else ""),
                       "stop here and start a new run that repairs it" if run.s.get("mended") else "let me try again once. If it fails again, stop here and have the reason below looked at")
        pr = look()
    if pr["state"] == "OPEN":
        try:
            effect(run, idempotency_key(run.id, "merge", commit), "merge", lambda: gh(run, "pr", "merge", n, "--merge", "--match-head-commit", commit))
        except Stop:
            if look()["state"] != "MERGED":
                raise
        pr = look()
    if pr["state"] != "MERGED":
        raise Stop(f"GitHub has not merged the pull request, it is {pr['state']}: {run.s['pr']['url']}", "GitHub did not take it into the project.", "look at the draft on GitHub first")
    if pr["headRefOid"] != commit:
        raise Stop(f"The pull request was merged with another commit ({pr['headRefOid'][:12]}) than the one you approved ({commit[:12]}).",
                   "Something else went into the project than what you said yes to.", "stop here and have somebody look at it on GitHub")
    return pr["mergeCommit"]["oid"]


# ---------------------------------------------------------------- a test on GitHub failed: repair it

MENDS = 4                                       # rounds without asking him
failures = lambda checks: [c for c in checks if outcome(c) in RED]


def mend(run: Run, checks: list) -> bool:
    """Hand what a failed test on GitHub printed to a repair. After it everything is tested and reviewed again, and the new commit goes the same way as the first.
    False: nothing failed, nobody can say what, or it was repaired often enough."""
    s, red = run.s, failures(checks)
    if not red or (s.get("mended") or 0) >= MENDS or not (said := "\n\n".join(filter(None, (failed_log(run, c) for c in red[:3])))[:3600]):
        return False
    contract = approved(run)
    opened = list(dict.fromkeys([*(s.get("opened") or []), *named(run, said, contract)]))
    found = {"file": opened[-1] if opened else "?", "line": "?", "problem": f"The project's own tests on GitHub failed ({', '.join(map(title, red))}), although every check here passes.",
             "situation": f"They ran at commit {s['commit'][:12]} and printed this:\n{said}",
             "result": "Find the cause first. Repair the product if the product is wrong. Change an existing test only where it contradicts what the approved specification asks for, only in that point, and so that it still proves everything else."}
    n = s.get("repairs") or 0
    repair(run, contract, [*owned_by(run, contract), *(p for p in opened if p not in (s.get("opened") or []))], [found], problems=[found], opened=opened, mended=(s.get("mended") or 0) + 1, freed=n, auto_pr=True,
           say=plain.message(run, "a test on GitHub failed, and I am repairing it by myself.", [
               ("What happened", f"The tests here passed, and a further test on GitHub failed. This is repair {(s.get('mended') or 0) + 1} of at most {MENDS} that I make for that without asking you."),
               ("What happens next", "I repair it, have everything tested and checked again, and upload it again. You need not do anything.")], [], [
               f"Failed: {', '.join(map(title, red))}", s["pr"]["url"], *([f"The repair may also change: {', '.join(opened)}"] if opened else []), "", said]))
    return True


def failed_log(run: Run, check: dict) -> str:
    """What the failed part of one check printed: without passed tests and repetitions, the first error and the end."""
    if not (job := re.search(r"/job/(\d+)", check.get("detailsUrl") or "")):
        return ""
    try:
        text = gh(run, "run", "view", "--job", job[1], "--log-failed")
    except Stop as e:
        if e.again:                             # no connection. The step tries it again
            raise
        return ""
    lines = (re.sub(r"\x1b\[[0-9;]*m", "", x).split("\t", 2)[-1] for x in text.split("\n"))
    lines = [re.sub(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ?", "", x).rstrip() for x in lines]
    lines = list(dict.fromkeys(x for x in lines if x.strip() and not re.match(r"(?i)\s*(✓|✔|ok\b|PASS\b|##\[group|##\[endgroup|env:|shell:|slow test file)", x)))
    first = next((n for n, x in enumerate(lines) if re.search(r"\berror\b|assert|traceback|\bFAIL|not ok", x, re.I)), 0)
    out = redact("\n".join(lines[max(0, first - 2):]))
    return out if len(out) <= 3400 else f"{out[:2200]}\n[...]\n{out[-1100:]}"


def named(run: Run, text: str, contract: dict) -> list:
    """The files of the project that a failed test names. A repair may change them although the plan did not list them, because his yes was to the result.
    Never what is protected, and never what decides how the project is installed or tested."""
    there, out = git(run.repo, "ls-tree", "-r", "--name-only", "-z", run.s["commit"]).stdout.split("\0"), []
    for word in dict.fromkeys(re.findall(r"[\w./@-]*\w\.\w+", text)):
        same = [p for p in there if p and (p == word or p.endswith("/" + word) or word.endswith("/" + p) and "/" in p)]
        if len(same) == 1 and not goal.guarded(same[0]) and not covers(contract["protected"], same[0]) and same[0] not in out:
            out.append(same[0])
    return out[:10]


def merge_here(run: Run) -> str:
    """No remote: land the approved commit on a release branch from the current base, so the exact merged
    result is tested. Then move the base forward, or change nothing and say which command does it."""
    s, commit, release = run.s, run.s["commit"], f"{branch(run)}-release"
    base = f"refs/heads/{s['base']}"
    while True:
        now = tip(run, base)
        require(now, f"the branch {s['base']} is gone")
        if contains(run, base, commit):         # done before a crash, or by the owner
            return now
        name = f"{s['project']}.{run.id}.release-{now[:12]}"
        if not registered(name):
            git(run.repo, "update-ref", f"refs/heads/{release}", now)
            contract = approved(run)
            ids = [a["id"] for a in contract["assertions"]]
            contract.update(main=release, tasks=[{"id": "release", "brief": "Land the approved commit.", "owns": changed_files(run, commit),
                                                  "depends_on": [], "assertions": ids}])
            run.save(f"release-{now[:12]}.json", dump(contract))
            init_harness(run.dir / "harness" / f"release-{now[:12]}", run.repo, run.dir / f"release-{now[:12]}.json", name)
        out = land_commit(name, "release", commit)
        if out["status"] == "landed":
            break
        if out["status"] not in ("busy", "retry"):
            raise Stop(f"{s['base']} has changed since the build, and the approved commit no longer fits: {out['detail'][:1000]}",
                       "The project has changed in the meantime, and this work no longer fits. I changed nothing.", "stop this run and start a new one from the newest version")
        pause(30)

    require(tip(run, f"refs/heads/{release}") == out["detail"], f"{release} is not the commit that was tested")
    command = f"git -C {run.repo} merge --ff-only {release}"
    left_alone = f"The merged result is tested and waits on {release}. I did not touch {s['base']}, because %s.\nThe one command that finishes it:\n{command}\nThen answer retry in your terminal, with your 6-digit code at the end:\n{gates.terminal(run, 'resume', '--retry')}"
    busy = ("The result is tested, but I could not put it into the project: there is unfinished work in its folder on this Mac. I changed nothing there.",
            "have that work saved first, then type the command from the details")
    where = next((b.splitlines()[0][9:] for b in git(run.repo, "worktree", "list", "--porcelain").stdout.split("\n\n") if f"branch {base}" in b.splitlines()), None)
    key = idempotency_key(run.id, "merge", commit, now)
    if where and git(where, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        raise Stop(left_alone % f"{where} has changes that are not committed", *busy)
    run.log.intent(key, "merge")
    # fetch from the same repository moves a branch forward only, and refuses one that is in use anywhere
    r = git(where, "merge", "--ff-only", "-q", release, check=False) if where else \
        git(run.repo, "fetch", "-q", "--no-tags", "--no-write-fetch-head", ".", f"refs/heads/{release}:{base}", check=False)
    run.log.result(key, "failed" if r.returncode else "done")
    if r.returncode:
        raise Stop(left_alone % f"Git refused: {r.stderr.strip()[:300]}", *busy)
    return tip(run, base)


def deploy(run: Run) -> None:
    s = run.s
    key = idempotency_key(run.id, "deploy", s["deploys"])
    outcome = next((e["outcome"] for e in reversed(run.log.read()) if e["kind"] == "result" and e["key"] == key), None)
    if outcome is None and key in run.log.unresolved():
        outcome = "unknown"                     # cut off in the middle: only the owner can look
        run.log.result(key, outcome)
    if outcome is None:
        run.log.intent(key, "deploy")
        outcome = {0: "done", None: "unknown"}.get(run_deploy(run, s["deploy_shown"]), "failed")
        run.log.result(key, outcome)
    text = {"done": "it is live.", "failed": "going live did not work.", "unknown": "I do not know whether it went live."}[outcome]
    good = outcome == "done"
    run.to("SHIPPED", f"deploy: {outcome}", deployed=outcome, say=plain.message(run, text, [
        ("Live, cost, undo", "It is live now. I cannot undo that. Please check that it works." if good else "It may be live in part. Please look for yourself. I will not repeat it on my own."),
        ("What you decide", "" if good else "Whether I start it once more. I recommend that you look first at what is live now."),
        ("What happens next", "Nothing. This run is finished." if good else "Nothing until you answer.")],
        [] if good else [("Start it once more, in the Terminal of your Mac", gates.terminal(run, "resume", *gates.AGAIN), gates.CODE)], [f"Output: {run.dir / deploy_log(s)}"]))


def deploy_log(s: dict) -> str:
    return f"deploy-{s['deploys']}.log"


def run_deploy(run: Run, command: list, seconds: float = 1800) -> int | None:
    """The exit code, or None if nobody can say."""
    with open(run.dir / deploy_log(run.s), "a") as out:
        try:
            return subprocess.run([os.path.expanduser(a) for a in command], cwd=run.repo, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                  env={**os.environ, "META_LOOP_COMMIT": run.s["merged"]}, timeout=seconds).returncode
        except subprocess.TimeoutExpired:
            return None
        except OSError as exc:
            out.write(f"{exc}\n")
            return 127


# ---------------------------------------------------------------- without an approval: nothing here ships

def verify(run: Run) -> tuple:
    """(all green, one sentence). Runs the approved checks again on the newest commit of the branch."""
    require(registered(harness_name(run)), f"{run.id} has built nothing yet")
    out = harness("audit", "--project", harness_name(run))
    good = out["status"] == "done"
    return good, (f"GREEN: {len(approved(run)['assertions'])} of {len(approved(run)['assertions'])} checks pass at {out['detail'][:12]}." if good else f"RED: {out['detail'][:1500]}")


def clean(run: Run) -> list:
    """Worktrees, private refs and merged branches of a finished run. The run folder stays."""
    s = run.s
    require(s["state"] in FINISHED, f"{run.id} is not finished, it is {s['state']}")
    for state in sorted((run.dir / "harness").glob("*")):
        clean_harness(f"{s['project']}.{run.id}.{state.name}")
    for ref in git(run.repo, "for-each-ref", "--format=%(refname)", f"refs/meta-loop/{run.id}", f"refs/meta-loop/{run.id}-*").stdout.split():
        git(run.repo, "update-ref", "-d", ref, check=False)
    said = []
    for name in (branch(run), f"{branch(run)}-release"):
        if not (head := tip(run, f"refs/heads/{name}")):
            continue
        if contains(run, f"refs/heads/{s['base']}", head) or (s.get("merged") and head == s["commit"]):
            r = git(run.repo, "branch", "-D", name, check=False)
            said.append(f"kept {name}: {r.stderr.strip()[:200]}" if r.returncode else f"deleted {name}, it is merged")
        else:
            said.append(f"kept {name}, it is not merged. To delete it: git -C {run.repo} branch -D {name}")
    return said or ["nothing left to clean"]
