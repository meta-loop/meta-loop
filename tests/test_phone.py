"""Telegram out (8a), the restart after a reboot (8b), Telegram in without a model (8c)."""
import importlib.util
import io
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace as Obj

import pytest

from meta_loop import cli, gates, outbox, phone, run as runs
from meta_loop.bridge import ROOT
from test_plain_messages import top
from test_skeleton import sink
from test_shipping import DONE, GATE_2, message

OWNER, CHAT = "42", "-100777"
CONFIG = "other: 1\napprovals:\n  deny:\n    - gh *\n  destructive_slash_confirm: false\nlast: 2\n"
PROFILES = ("blog", "my-app")


@pytest.fixture
def telegram(lab):
    """Messages go to a stand-in for `hermes send` that writes down where to and what."""
    out = lab.root / "telegram"
    out.mkdir()
    sink(lab, f"import os,sys,time\nname = str(time.time_ns())\nhalf = {str(lab.root)!r} + '/half-' + name\n"
              f"with open(half,'w') as f: f.write(sys.argv[2] + '\\n' + open(sys.argv[1]).read())\nos.replace(half, {str(out)!r} + '/' + name)")      # no test may see half a message
    p = lab.paths["home"] / "projects.yaml"
    p.write_text(p.read_text().replace("'{file}']", f"'{{file}}', '{{to}}']\ntelegram: {{user: '{OWNER}', chat: '{CHAT}', topic: '137'}}").replace("logins: {}", "logins: {}, topic: '8'"))
    return lambda: [tuple(f.read_text().split("\n", 1)) for f in sorted(out.iterdir())]


def send(text, thread="8", user=OWNER, chat=CHAT, message="1", odd=""):
    return phone.heard(text, user, chat, thread, message, odd)


def wait_for(what, seconds=25):
    give_up = time.time() + seconds
    while not (found := what()):
        assert time.time() < give_up
        time.sleep(0.05)
    return found


def newest():
    return max(runs.all_runs(), key=lambda r: r.log.read()[0]["ts"])


# ---- 8a: out

def test_a_message_goes_to_the_topic_of_its_project_or_to_where_the_run_was_started(lab, telegram):
    r = lab.run()
    r.to("WAITING_GATE_1", say="hello")
    outbox.deliver(r)
    assert telegram() == [(f"telegram:{CHAT}:8", "hello")]
    r.to("WAITING_GATE_1", say="again", reply_to=f"telegram:{OWNER}")
    outbox.deliver(r)
    assert telegram()[1] == (f"telegram:{OWNER}", "again")
    p = lab.paths["home"] / "projects.yaml"
    p.write_text(p.read_text().replace(", topic: '8'", ""))
    assert outbox.address(lab.run()) == f"telegram:{CHAT}:137"              # a project without a topic of its own


@pytest.mark.parametrize("trap", ["MEDIA:/etc/hosts", "media: ~/notes.txt", "`MEDIA:/etc/hosts`", "[[as_document]] MEDIA:/a.pngMEDIA:/b.png"])
def test_no_text_can_make_hermes_attach_a_file(lab, telegram, trap):
    """`hermes send` turns MEDIA:<path> into an attachment, and parts of a message are written by models."""
    r = lab.run()
    r.to("WAITING_GATE_1", say=f"Look: {trap}")
    outbox.deliver(r)
    phone.reply(f"Look: {trap}", f"telegram:{CHAT}:8")
    assert len(telegram()) == 2 and not any(re.search(r"media\s*:", text, re.I) for _, text in telegram())
    assert all(text.replace("\u200b", "") == f"Look: {trap}" for _, text in telegram())                      # it still reads the same


# ---- 8c: in, from the phone, without a model

def test_an_idea_goes_from_the_phone_to_the_finished_result(lab, telegram):
    send("/ml new Export the header row for an empty month, for the bookkeeper")
    r = newest()
    lab.until(r, "WAITING_IDEA", "ESCALATED")
    assert r.s["project"] == "project-a" and r.saved("00_brief.md") == "Export the header row for an empty month, for the bookkeeper"
    wait_for(lambda: len(telegram()) >= 2)
    assert "I got your idea" in telegram()[0][1] and all(to == f"telegram:{CHAT}:8" for to, _ in telegram())
    send(f"/ml {r.id} please stop at 250000", message="2")
    lab.until(r, "FRAMING", "WAITING_IDEA")
    wait_for(lambda: r.state == "WAITING_IDEA" and "version 2" in message(lab, r))
    lab.until(r, "WAITING_IDEA")
    send(f"/ml {r.id} ok", message="3")
    lab.until(r, "WAITING_GATE_1", "ESCALATED")
    code = lab.code()
    send(f"/ml@my_bot {r.id} approve {code}", message="4")
    lab.until(r, *GATE_2)
    assert r.state == "WAITING_GATE_2", r.s
    entries = [e for e in r.log.read() if e["kind"] == "heard"]
    assert [e["message"] for e in entries] == ["2", "3", "4"] and code not in json.dumps(entries) and {e["carrier"] for e in entries} == {"telegram"}
    wait_for(lambda: not outbox.pending(r))
    texts = [t for _, t in telegram()]
    assert len(texts) == len(set(texts)) and sum("you said yes" in t for t in texts) == 1      # every answer is repeated once, not twice


def test_merge_and_deploy_stay_in_the_terminal_until_the_owner_says_otherwise(lab, telegram):
    r = lab.run(profile="quick")
    runs.drive(r)
    send(f"/ml {r.id} approve {lab.code()}")
    lab.until(r, *GATE_2)
    wait_for(lambda: not outbox.pending(r))                 # the result itself is sent by another process
    before, code = lab.git("rev-parse", "main"), lab.code()
    for word in ("merge", "deploy"):
        send(f"/ml {r.id} {word} {code}")
        assert "only in the Terminal" in telegram()[-1][1] and f"meta-loop {word} {r.id}" in telegram()[-1][1]
    assert r.state == "WAITING_GATE_2" and lab.git("rev-parse", "main") == before
    p = lab.paths["home"] / "projects.yaml"                 # what a yes from the owner would change
    p.write_text(p.read_text().replace("topic: '137'", "topic: '137', merge: true"))
    send(f"/ml {r.id} deploy {code}")
    assert "only in the Terminal" in telegram()[-1][1] and r.state == "WAITING_GATE_2"
    with pytest.raises(gates.Question, match="never passes through a model"):
        gates.answer(f"/ml {r.id} merge {code}")
    assert gates.last_yes(r)[1] == f"/ml {r.id} merge"
    send(f"/ml {r.id} merge {code}")
    lab.until(r, *DONE)
    assert r.state == "SHIPPED" and r.s["merged"] == lab.git("rev-parse", "main") != before


def test_a_merge_from_the_phone_that_goes_live_says_so_before_and_after(lab, telegram):
    """The owner's choice B: omega too, where the merge itself is the release."""
    p = lab.paths["home"] / "projects.yaml"
    p.write_text(p.read_text().replace("topic: '137'", "topic: '137', merge: true").replace("topic: '8'", "topic: '8', merge_deploys: the shop bot"))
    r = lab.run(profile="quick")
    runs.drive(r)
    send(f"/ml {r.id} approve {lab.code()}")
    lab.until(r, *GATE_2)
    wait_for(lambda: not outbox.pending(r))
    asked = telegram()[-1][1]
    assert f"`/ml {r.id} merge` and your 6-digit code" in asked and "the shop bot goes live at once" in top(asked) and "Terminal" not in top(asked)
    send(f"/ml {r.id} merge", message="2")
    assert "6-digit code" in telegram()[-1][1] and r.state == "WAITING_GATE_2"             # never without a code
    send(f"/ml {r.id} merge 000000", message="3")
    assert r.state == "WAITING_GATE_2"
    send(f"/ml {r.id} merge {lab.code()}", message="4")
    lab.until(r, *DONE)
    wait_for(lambda: not outbox.pending(r))
    assert r.state == "SHIPPED" and any("understood" in t and "the shop bot" in top(t) for _, t in telegram())


@pytest.mark.parametrize("who", [{"user": "43"}, {"chat": "-100888"}, {"chat": "43"}])
def test_anybody_else_gets_no_answer_and_starts_nothing(lab, telegram, who):
    send("/ml new Export the header row", **who), send("/ml", **who)
    assert not runs.all_runs() and not telegram()


def test_without_the_telegram_line_nothing_is_accepted(lab):
    send("/ml new Export the header row")
    assert not runs.all_runs() and not lab.sent()


def test_the_same_message_twice_starts_one_run(lab, telegram):
    send("/ml new Export the header row"), send("/ml new Export the header row")
    assert len(runs.all_runs()) == 1
    send("/ml new Export the header row", message="2")
    assert len(runs.all_runs()) == 2


def test_in_a_topic_without_a_project_the_first_word_names_it(lab, telegram):
    for text, says in (("/ml new Export the header row", "project-a"), ("/ml new", "your idea"), ("/ml new projecta", "your idea")):
        send(text, thread="137")
        assert says in telegram()[-1][1] and not runs.all_runs()
    send("/ml new Project-A Export the header row", thread="137")
    r = newest()
    assert r.saved("00_brief.md") == "Export the header row" and r.s["reply_to"] == f"telegram:{CHAT}:137"
    send("/ml new project-a Export the header row", thread="", chat=OWNER, message="2")
    assert newest().s["reply_to"] == f"telegram:{OWNER}"


@pytest.mark.parametrize("odd, says", [("edited", "edited"), ("forwarded", "forwarded"), ("joined", "together")])
def test_a_message_that_is_not_simply_typed_does_nothing(lab, telegram, odd, says):
    send("/ml new Export the header row", odd=odd)
    assert not runs.all_runs() and says in telegram()[-1][1]


def test_a_message_that_telegram_would_cut_is_refused(lab, telegram):
    send("/ml new " + "x " * 2000)
    assert not runs.all_runs() and "too long" in telegram()[-1][1]


def test_status_and_mistakes_get_an_answer_in_plain_words(lab, telegram):
    send("/ml")
    assert "/ml new" in telegram()[-1][1] and "Nothing is waiting" in telegram()[-1][1]
    r = lab.run(profile="quick")
    runs.drive(r)
    done = lab.run()
    done.to("ABORTED")
    wait_for(lambda: not outbox.pending(r))
    send("/ml status")
    assert f"{r.id} project-a: waits for your answer to the plan" in telegram()[-1][1] and done.id not in telegram()[-1][1]
    send(f"/ml {r.id.upper()}")
    assert "WAITING_GATE_1" in "\n".join(phone.status(r)).split("DETAILS")[1] and "WAITING_GATE_1" not in top(telegram()[-1][1])
    for text, says in ((f"/ml {r.id} approve", "6-digit code"), (f"/ml {r.id} approve 000000", "wrong"), ("/ml zzzz ok", "no run"), ("/ml what is this", "/ml new")):
        send(text)
        assert says in telegram()[-1][1], telegram()[-1]
    send(f"/ml {r.id} abort")
    assert r.state == "ABORTED" and "stopped" in telegram()[-1][1]


def test_the_command_reads_the_text_from_stdin_so_no_code_is_in_the_process_list(lab, telegram):
    r = lab.run()
    runs.drive(r)
    p = subprocess.run([sys.executable, "-m", "meta_loop.cli", "answer", "--carrier", "telegram", "--user", OWNER, "--chat", CHAT, "--thread", "8", "--message", "5"],
                       input=f"/ml {r.id} ok", capture_output=True, text=True, timeout=20)
    assert p.returncode == 0 and not p.stdout and r.state != "WAITING_IDEA", p.stderr


# ---- the plugin inside Hermes

@pytest.fixture
def plugin(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("hermes_meta_loop", ROOT / "cockpit" / "hermes" / "plugin" / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    (tmp_path / "runs" / "7f3k").mkdir(parents=True)
    module.started = []

    class Popen:
        def __init__(self, argv, **kw):
            if module.PROGRAM.name == "gone":
                raise FileNotFoundError
            self.stdin = io.BytesIO()
            self.stdin.close = lambda: None
            module.started.append((argv, kw, self.stdin))
    monkeypatch.setattr(module, "HOME", tmp_path)
    monkeypatch.setattr(module, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(module.subprocess, "Popen", Popen)
    return module


def event(text, platform="telegram", event_text=None, **raw):
    fields = dict(text=text, message_id=7, message_thread_id=8, is_topic_message=True, edit_date=None, forward_origin=None, via_bot=None)
    return Obj(text=text if event_text is None else event_text, source=Obj(platform=Obj(value=platform)),
               raw_message=Obj(**{**fields, "from_user": Obj(id=42), "chat": Obj(id=-100777), **raw}))


@pytest.mark.parametrize("text", ["/ml 7f3k approve 123456", "/ml", "/ML new an idea", "/ml@some_bot 7f3k ok", "ml 7F3K ok", "ml new an idea", "ml status", "/ml anything at all"])
def test_the_plugin_hands_the_raw_text_over_and_drops_the_message(plugin, monkeypatch, text):
    monkeypatch.setenv("SOME_API_KEY", "secret")
    assert plugin.on_message(event=event(text, event_text="changed by somebody on the way"), gateway=None, session_store=None)["action"] == "skip"
    [(argv, kw, stdin)] = plugin.started
    assert stdin.getvalue().decode() == text and "123456" not in " ".join(argv) and kw["start_new_session"]
    assert argv[1:] == ["answer", "--carrier", "telegram", "--user", "42", "--chat", "-100777", "--thread", "8", "--message", "7", "--odd", ""]
    assert "SOME_API_KEY" not in kw["env"] and {"HOME", "PATH"} <= set(kw["env"])


@pytest.mark.parametrize("e", [event("hello"), event("mlx is fast"), event("ml team, please look"), event("/mlx"), event("please /ml 7f3k ok"), event(None, event_text="/ml 7f3k ok"),
                               event("/ml 7f3k ok", platform="discord"), Obj(text="/ml 7f3k ok", source=Obj(platform=Obj(value="telegram")), raw_message=None)])
def test_the_plugin_leaves_everything_else_alone(plugin, e):
    assert plugin.on_message(event=e) is None and not plugin.started


def reply_to(text, bot=True):
    return {"reply_to_message": Obj(text=text, from_user=Obj(id=1, is_bot=bot))}


@pytest.mark.parametrize("about, given", [
    ("7f3k webshop: may I build this?\n\nWHAT YOU GET\n...", "/ml 7f3k approve 123456"), ("(2/3) 7f3k webshop\n\nDETAILS", "/ml 7f3k approve 123456"),
    ("7f3k: That code is wrong.", "/ml 7f3k approve 123456"), ("meta-loop: what is open", "/ml approve 123456")])
def test_a_reply_to_a_message_of_meta_loop_goes_there_too(plugin, about, given):
    """The owner answered with Telegram's reply function and no /ml, and it reached a model. With a code in it, the code would have, too."""
    assert plugin.on_message(event=event("approve 123456", **reply_to(about)))["action"] == "skip"
    assert plugin.started[0][2].getvalue().decode() == given


@pytest.mark.parametrize("about", [reply_to("Good morning, the owner."), reply_to("zzzz is not a run"), reply_to("7f3k webshop: written by a person", bot=False), reply_to(None), {"reply_to_message": None}])
def test_other_replies_stay_with_hermes(plugin, about):
    assert plugin.on_message(event=event("approve 123456", **about)) is None and not plugin.started


def test_every_answer_says_first_who_it_is_from(lab, telegram):
    """The plugin knows a message of meta-loop by its beginning."""
    r = lab.run(profile="quick")
    runs.drive(r)
    wait_for(lambda: not outbox.pending(r))
    for n, text in enumerate((f"/ml {r.id} approve", f"/ml {r.id} approve 000000", f"/ml {r.id} merge 000000", f"/ml {r.id}", f"/ml {r.id} abort", f"/ml {r.id} ok")):
        send(text, message=str(n))
        assert re.match(rf"{r.id}\b", telegram()[-1][1]), telegram()[-1]
    for text in ("/ml", "/ml zzzz ok", "/ml new", "/ml new " + "x " * 2000):
        send(text)
        assert telegram()[-1][1].startswith("meta-loop: "), telegram()[-1]


@pytest.mark.parametrize("what, odd", [({"edit_date": 1}, "edited"), ({"forward_origin": object()}, "forwarded"), ({"via_bot": object()}, "forwarded")])
def test_the_plugin_says_when_a_message_was_not_simply_typed(plugin, what, odd):
    plugin.on_message(event=event("/ml 7f3k ok", **what))
    plugin.on_message(event=event("ml 7f3k ok", event_text="ml 7f3k ok\nand something else"))
    assert [a[0][-1] for a in plugin.started] == [odd, "joined"]


def test_if_meta_loop_is_gone_the_answer_reaches_no_model_either(plugin, monkeypatch):
    monkeypatch.setattr(plugin, "PROGRAM", plugin.PROGRAM.with_name("gone"))
    assert plugin.on_message(event=event("/ml 7f3k approve 123456")) == {"action": "rewrite", "text": "/ml"}      # the code is taken out
    monkeypatch.setattr(plugin, "PROGRAM", plugin.PROGRAM.with_name("meta-loop"))
    assert plugin.on_message(event=event("/ml 7f3k approve 123456", chat=None)) == {"action": "rewrite", "text": "/ml"}      # any other surprise
    seen = {}
    plugin.register(Obj(register_hook=lambda name, f: seen.update({name: f}), register_command=lambda name, f, **kw: seen.update({name: f, "kw": kw})))
    assert seen["pre_gateway_dispatch"] is plugin.on_message and "nothing was done" in seen["ml"]("7f3k approve 123456") and seen["kw"]["busy_policy"] == "dispatch"


def test_the_plugin_points_at_this_project():
    text = (ROOT / "cockpit" / "hermes" / "plugin" / "__init__.py").read_text()
    assert "program.txt" in text and "import meta_loop" not in text


# ---- what is installed outside, shown first and undone completely

# Like the real one: "disable" keeps the name in a second list, only "remove" forgets it. A link is removed, not what it points to.
FAKE_HERMES = '''
import os, shutil, sys
from pathlib import Path

home, (_, word, name) = Path(os.environ["HERMES_HOME"]), sys.argv[1:]
open(Path.home() / "calls", "a").write(f"hermes {home} plugins {word} {name}\\n")
f, folder = home / "config.yaml", home / "plugins" / name
if not folder.exists():
    sys.exit("unknown plugin")
t = f.read_text().replace(f"  - {name}\\n", "").replace("  disabled:\\n", "  disabled: []\\n").replace("  disabled: []\\n\\n", "  disabled: []\\n")
if word == "enable":
    t = t.replace("  disabled: []", f"  - {name}\\n  disabled: []")
if word == "disable":
    t = t.replace("  disabled: []", f"  disabled:\\n  - {name}")
if word == "remove":
    folder.unlink() if folder.is_symlink() else shutil.rmtree(folder)
f.write_text(t)
'''
SETUP = ROOT / "cockpit" / "setup.py"


@pytest.fixture
def mac(tmp_path):
    """A made-up home folder with a Hermes in it, and stand-ins for hermes and launchctl that write down their calls."""
    h = tmp_path / "home"
    hermes = h / ".hermes"
    enabled = CONFIG + "plugins:\n  enabled:\n  - tokeneconomizer\n  disabled: []\n"
    for folder in (hermes, *(hermes / "profiles" / p for p in PROFILES)):
        (folder / "plugins").mkdir(parents=True)
        (folder / "config.yaml").write_text(enabled)
    (hermes / "skills" / "meta-loop").mkdir(parents=True)
    (hermes / "skills" / "meta-loop" / "SKILL.md").write_text("old text\n")
    (h / "Library" / "LaunchAgents").mkdir(parents=True)
    (h / ".local" / "bin").mkdir(parents=True)
    (h / ".local" / "bin" / "hermes").write_text(f"#!{sys.executable}\n{FAKE_HERMES}")
    (h / "bin").mkdir()
    (h / "bin" / "launchctl").write_text("#!/bin/sh\necho \"launchctl $*\" >> \"$HOME/calls\"\n")
    for f in (h / ".local" / "bin" / "hermes", h / "bin" / "launchctl"):
        f.chmod(0o755)
    return h


def setup(h, *args):
    return subprocess.run([sys.executable, SETUP, *args], env={"HOME": str(h), "PATH": f"{h}/bin:/usr/bin:/bin"}, capture_output=True, text=True)


def content(h):
    return {str(p.relative_to(h)): os.readlink(p) if p.is_symlink() else p.read_text() for p in sorted(h.rglob("*")) if (p.is_file() or p.is_symlink()) and p.name != "calls"}


@pytest.mark.parametrize("part", ["telegram", "restart", "update", "builders"])
def test_first_it_only_shows_then_it_writes_and_the_undo_restores_everything(mac, part):
    if part == "update":                                                        # an older add-on is installed
        assert setup(mac, "telegram", "--write").returncode == 0
        (mac / ".hermes" / "plugins" / "meta-loop" / "__init__.py").write_text("old = 1\n")
        (mac / "calls").unlink()
    if part == "builders":
        (mac / ".harness").mkdir()
        (mac / ".harness" / "fallback_ladder.yaml").write_text("old: 1\n")
    before = content(mac)
    r = setup(mac, part)
    assert r.returncode == 0 and "NOTHING WAS CHANGED" in r.stdout and content(mac) == before and not (mac / "calls").exists(), r.stderr
    r = setup(mac, part, "--write")
    assert r.returncode == 0 and content(mac) != before, r.stderr
    assert setup(mac, part, "--write").returncode != 0                         # a second time is refused
    undo = r.stdout.split("To undo:\n")[1].strip()
    p = subprocess.run(["sh", "-ec", undo], env={"HOME": str(mac), "PATH": f"{mac}/bin:/usr/bin:/bin"}, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    kept = lambda files: {n: t for n, t in files.items() if ".before-" not in n}
    assert kept(content(mac)) == kept(before)


def test_the_plugin_is_one_copy_that_every_topic_uses(mac):
    assert setup(mac, "telegram", "--write").returncode == 0
    one = mac / ".hermes" / "plugins" / "meta-loop"
    assert not one.is_symlink() and (one / "__init__.py").read_text() == (ROOT / "cockpit" / "hermes" / "plugin" / "__init__.py").read_text()
    for p in PROFILES:
        assert (mac / ".hermes" / "profiles" / p / "plugins" / "meta-loop").resolve() == one.resolve()
    assert (one / "program.txt").read_text() == str(ROOT / ".venv" / "bin" / "meta-loop")
    calls = (mac / "calls").read_text().splitlines()
    assert len(calls) == 1 + len(PROFILES) and all(c.endswith("plugins enable meta-loop") for c in calls)
    assert "/ml" in (mac / ".hermes" / "skills" / "meta-loop" / "SKILL.md").read_text()


def test_the_first_installation_adds_the_skill_and_the_undo_removes_it(mac):
    shutil.rmtree(mac / ".hermes" / "skills" / "meta-loop")
    before = content(mac)
    r = setup(mac, "telegram", "--write")
    assert r.returncode == 0 and "/ml" in (mac / ".hermes" / "skills" / "meta-loop" / "SKILL.md").read_text(), r.stderr
    undo = r.stdout.split("To undo:\n")[1].strip()
    subprocess.run(["sh", "-ec", undo], env={"HOME": str(mac), "PATH": f"{mac}/bin:/usr/bin:/bin"}, check=True)
    assert {n: t for n, t in content(mac).items() if ".before-" not in n} == before


def test_the_restart_job_runs_tick_every_five_minutes_and_at_login(mac):
    r = setup(mac, "restart", "--write")
    job = plistlib.loads((mac / "Library" / "LaunchAgents" / "local.meta-loop.plist").read_bytes())
    assert job["ProgramArguments"] == [str(ROOT / ".venv" / "bin" / "meta-loop"), "tick"] and job["RunAtLoad"] and job["StartInterval"] == 300
    assert job["AbandonProcessGroup"] and not {"EnvironmentVariables", "KeepAlive"} & set(job)
    assert re.search(r"launchctl bootstrap gui/\d+ .*meta-loop.plist", (mac / "calls").read_text()), r.stdout


def test_a_run_started_with_a_bare_environment_finds_its_programs_and_goes_on(lab):
    """What launchd does: no PATH to speak of, no logins, another folder, and the parent ends at once."""
    r = lab.run()
    env = {"HOME": os.environ["HOME"], "PATH": "/usr/bin:/bin", **lab.paths["env"]}
    p = subprocess.run([sys.executable, "-m", "meta_loop.cli", "tick"], env=env, cwd="/", capture_output=True, text=True, timeout=20)
    assert p.returncode == 0 and r.id in p.stdout, p.stderr
    lab.until(r, "WAITING_IDEA", "ESCALATED")
    assert r.state == "WAITING_IDEA", r.s


def test_doctor_names_where_messages_go(lab, telegram, capsys):
    cli.main(["doctor", "--project", "project-a"])
    assert f"telegram:{CHAT}:8" in capsys.readouterr().out
