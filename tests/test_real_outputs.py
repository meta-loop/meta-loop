"""What the real CLIs answered (ids, paths and names removed), read by the code that a run uses."""
import json

import pytest

from meta_loop import council
from meta_loop.bridge import ROOT, classify_failure, failure_rules, load_yaml, read_result, usage

REAL = ROOT / "tests" / "fixtures" / "real"
MEMBERS = load_yaml((ROOT / "config" / "council.yaml").read_text())["members"]
LADDER = load_yaml((ROOT / "config" / "fallback_ladder.yaml").read_text())


@pytest.mark.parametrize("name", ["claude", "grok"])
def test_the_answer_is_found_where_the_config_says(name):
    text = council.pick(read_result((REAL / f"council-{name}.txt").read_text()), MEMBERS[name]["answer"])
    assert "1. own-" in text and text.count("REFUSED") == 3


def test_codex_reports_tokens_on_stdout_and_its_answer_only_in_the_file():
    r = read_result((REAL / "council-codex.txt").read_text())
    assert r["type"] == "turn.completed" and usage(r)[1] == 5390 and MEMBERS["codex"]["answer"] == "file"


@pytest.mark.parametrize("name", ["council-claude", "council-codex", "council-grok", "worker-claude", "worker-codex", "worker-grok"])
def test_a_good_session_counts_as_good_and_reports_usage(name):
    r = read_result((REAL / f"{name}.txt").read_text())
    assert classify_failure(0, "", r, failure_rules()) == "ok" and usage(r)[1] > 0


def test_a_used_up_agy_is_a_rate_limit_so_the_next_company_takes_over():
    text = (REAL / "council-antigravity.txt").read_text()
    assert classify_failure(3, json.loads(text)["error"], read_result(text), failure_rules()) == "rate_limit"


@pytest.mark.parametrize("name, needs", [
    ("claude", ["Read(~/.harness/**)", "--setting-sources"]), ("codex", ['"~/.harness"="deny"', 'default_permissions="worker"', "--disable apps", "--disable plugins"]),
    ("grok", ["Read(~/.harness/**)", "Edit(./**)", "{checks}", "--no-memory", "MCPTool(*)"]), ("antigravity", ["--sandbox", "--model"])])
def test_the_real_worker_commands_keep_their_limits(name, needs):
    run = " ".join(LADDER["providers"][name]["run"])
    assert all(n in run for n in needs) and "--always-approve" not in run and "dangerously" not in run
    assert LADDER["order"] == ["claude", "codex", "antigravity", "grok"] and set(LADDER["providers"]) == set(LADDER["order"])
