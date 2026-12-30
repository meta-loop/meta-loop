import json
import os
import time
from pathlib import Path

import pytest

from meta_loop import fake, gates, run as runs
from meta_loop.bridge import ctl


class Lab:
    """A private META_LOOP_HOME, HARNESS_HOME and repository, with stand-ins for every AI."""

    def __init__(self, root: Path):
        self.root, self.paths = root, fake.lab(root)
        self.repo, self.fake = self.paths["repo"], self.paths["fake"]

    def script(self, **behaviour):
        """script(claude_council=["rate_limit"], work=[...]): what each stand-in does, call by call."""
        (self.fake / "script.json").write_text(json.dumps({k.replace("_", ":", 1): v for k, v in behaviour.items()}))

    def calls(self, event="done"):
        p = self.fake / "calls.log"
        return [x["who"] for x in map(json.loads, p.read_text().splitlines()) if x["event"] == event] if p.exists() else []

    def run(self, brief="Export the header row for an empty month", **kw):
        return runs.create(brief, project="project-a", **{"profile": "standard", **kw})

    def confirm(self, run):
        """The owner's ok to the polished idea, without starting a driver."""
        assert run.state == "WAITING_IDEA", run.s
        gates.REPLIES["WAITING_IDEA"](run, "ok", None, "model")
        return run

    def code(self, fresh=True):
        """What the authenticator app would show. fresh: forget earlier codes, so tests need not wait 30 seconds."""
        gov = ctl.open_governor()
        if fresh:
            gov.put("totp", {"used": 0, "wrong": []})
        gov.close()
        return ctl.totp((self.paths["harness_home"] / "approver.key").read_text().strip(), int(time.time() // 30))

    def git(self, *args):
        return fake.git(self.repo, *args)

    def until(self, run, *states, seconds=60):      # only a limit for a stuck run: one of these takes 19 s alone and 27 s on a busy computer
        give_up = time.time() + seconds
        while run.state not in states:
            assert time.time() < give_up, (run.state, run.s, (run.dir / "driver.log").read_text()[-3000:] if (run.dir / "driver.log").exists() else "")
            time.sleep(0.05)
        while runs.is_live(run) and time.time() < give_up:
            time.sleep(0.02)
        return run

    def said(self, run):
        """The texts of the last transition."""
        return [e for e in run.log.read() if e["kind"] == "state"][-1]["say"]

    def sent(self, run=None):
        """Texts that really reached the sink."""
        p = self.paths["home"] / "messages.log"
        parts = [x for x in p.read_text().split("\n--- end of message ---\n") if x.strip()] if p.exists() else []
        return [x for x in parts if run is None or run.id in x]


@pytest.fixture
def lab(tmp_path, monkeypatch):
    lab = Lab(tmp_path)
    for k, v in lab.paths["env"].items():
        monkeypatch.setenv(k, v)
    return lab
