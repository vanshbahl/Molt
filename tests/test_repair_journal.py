"""An interrupted live sweep goes on without repeating a model call. The CLI and the containers are fakes."""

import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest
from test_inference_claude_code import CONFIG, FakeCLI, failure, limit, stream

from molt.inference import claude_code as cc
from molt.repair.journal import JournalError, JournalVerifier, SweepJournal
from molt.verification.policy import patch_digest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("run_sweep_journal", ROOT / "experiments/repair/run_sweep.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
WIDE = json.loads((ROOT / "migrations/pyjwt-1-to-2/rule_wide.json").read_text())


def rule(n):
    """Different valid rules, so that no trajectory ends early on a duplicate."""
    return json.dumps({**WIDE, "bundle_version": f"0.1.{n}"})


class FakeVerifier:
    """Fails every target run with output that names its number, so a repeated run would change the prompt."""

    runs = 0

    def __init__(self, *args, **kwargs):
        pass

    def __call__(self, manifest, patch, environment="target"):
        FakeVerifier.runs += environment == "target"
        status = "success" if environment == "old" else "test_failure"
        return {"schema": "molt.verification.v1", "repo_id": manifest["repo_id"], "commit_sha": manifest["commit_sha"], "environment": environment,
                "patch_sha256": patch_digest(patch), "status": status,
                "stages": [{"name": "tests", "status": "fail", "exit_code": 1, "stdout_tail": f"run {FakeVerifier.runs}", "stderr_tail": ""}]}


class CLI(FakeCLI):
    """Also plays an operator who presses Ctrl-C during a call."""

    def __call__(self, argv, *rest):
        if argv[1] == "-p" and self.replies[0] is KeyboardInterrupt:
            raise self.replies.pop(0)
        return super().__call__(argv, *rest)


@pytest.fixture
def sweep(tmp_path, monkeypatch):
    monkeypatch.delenv("MOLT_NO_NETWORK", raising=False)
    monkeypatch.setattr(cc, "LOCAL_WAIT_S", 0)
    source = tmp_path / "source"
    for path in runner.MANIFESTS.glob("*.json"):
        repo_id = json.loads(path.read_text())["repo_id"]
        (source / repo_id).mkdir(parents=True)
        (source / repo_id / "mod.py").write_text("import jwt\n")
    FakeVerifier.runs = 0
    for name, value in {"approval_problem": lambda: "", "checkout_problem": lambda *a: "", "STARTED": tmp_path / "started.json",
                        "load_human_decisions": lambda *a: {p.name: () for p in source.iterdir()},
                        "Verifier": FakeVerifier, "DockerBackend": lambda: None, "GitSource": lambda *a: None}.items():
        monkeypatch.setattr(runner, name, value)
    monkeypatch.setattr(runner.start_problem, "__defaults__", (tmp_path / "started.json",))

    def run(*replies, resume=False, out="out", version="2.1.355 (Claude Code)"):
        cli = CLI(*replies, version=version)
        monkeypatch.setattr(runner, "ClaudeCodeClient", lambda model, **kw: cc.ClaudeCodeClient(CONFIG, executable="/fake/claude", runner=cli, **kw))
        code = runner.main(["--source-root", str(source), "--out-dir", str(tmp_path / out), "--confirm-usage-credits-off", *(["--resume"] if resume else [])])
        return code, cli
    run.out, run.started = tmp_path / "out", tmp_path / "started.json"
    return run


def result(sweep):
    return json.loads((sweep.out / "sweep.json").read_text())


def test_an_uninterrupted_sweep_makes_ten_calls_and_cannot_be_repeated(sweep, capsys):
    code, cli = sweep(*[stream(rule(i)) for i in range(10)])
    assert code == 0 and len(cli.calls) == 10 and result(sweep)["calls"] == {"started": 10, "answered": 10, "failed": [], "interrupted": 0}
    for options in ({}, {"resume": True}, {"out": "elsewhere"}):
        code, cli = sweep(stream(rule(0)), **options)
        assert code == 2 and cli.calls == []
    assert "must not be repeated" in capsys.readouterr().err


@pytest.mark.parametrize("warned", [1, 3, 5, 6, 9])
def test_a_plan_warning_pauses_and_the_rest_is_asked_later(sweep, warned):
    replies = [stream(rule(i), extra=[limit("allowed_warning")] if i == warned - 1 else ()) for i in range(10)]
    code, first = sweep(*replies)
    assert code in (2, 3) and len(first.calls) == warned and not (sweep.out / "sweep.json").exists()
    code, second = sweep(*[stream(rule(i)) for i in range(warned, 10)], resume=True)
    assert code == 0 and len(second.calls) == 10 - warned
    done = result(sweep)
    assert done["calls"]["started"] == 10 and [b["requests"] for b in done["budgets"]] == [2, 4, 6, 10] and done["responses_live"]
    assert len((sweep.out / "usage.jsonl").read_text().splitlines()) == 10
    if warned not in (3, 6):
        return
    # The resumed prompts are the ones an uninterrupted sweep would have sent.
    prompts = [c["stdin"] for c in first.calls + second.calls]
    FakeVerifier.runs = 0
    sweep.started.unlink()
    code, whole = sweep(*[stream(rule(i)) for i in range(10)], out="whole")
    assert code == 0 and [c["stdin"] for c in whole.calls] == prompts


def test_a_failed_request_stops_the_sweep_and_counts(sweep, capsys):
    code, cli = sweep(stream(rule(0)), failure("overloaded", 529))
    assert code == 3 and len(cli.calls) == 2 and "transport_failure" in capsys.readouterr().err
    code, cli = sweep(*[stream(rule(i)) for i in range(1, 10)], resume=True)
    assert code == 3 and len(cli.calls) == 8 and "ceiling of 10" in capsys.readouterr().err  # 2 + 8: the ceiling holds across commands


def test_an_interrupted_call_counts_and_the_replicate_goes_on(sweep):
    with pytest.raises(KeyboardInterrupt):
        sweep(stream(rule(0)), KeyboardInterrupt)
    code, cli = sweep(limit_after(rule(1)), resume=True)
    assert code == 3 and len(cli.calls) == 1 and "0.1.0" in cli.calls[0]["stdin"]
    started = list((sweep.out / "journal" / "calls").glob("*.started.json"))
    assert len(started) == 3


def limit_after(text):
    return stream(text, extra=[limit("allowed_warning")])


def test_a_resumed_sweep_needs_the_same_cli_and_files(sweep, capsys):
    sweep(limit_after(rule(0)))
    code, cli = sweep(stream(rule(1)), resume=True, version="2.2.0 (Claude Code)")
    assert code == 2 and cli.calls == [] and "another cli_version" in capsys.readouterr().err


def test_a_cli_update_between_calls_stops_the_sweep(sweep, capsys):
    class Updated(FakeCLI):
        def __call__(self, argv, *rest):
            if self.calls:
                self.version = "2.2.0 (Claude Code)"
            return super().__call__(argv, *rest)

    cli = Updated(stream(rule(0)), stream(rule(1)))
    client = cc.ClaudeCodeClient(CONFIG, executable="/fake/claude", runner=cli, usage_credits_off=True)
    client.check_gates()
    client.generate("S", [{"role": "user", "text": "x"}], purpose="t")
    with pytest.raises(cc.ClientBlocked, match="no longer version"):
        client.generate("S", [{"role": "user", "text": "x"}], purpose="t")
    assert len(cli.calls) == 1


def test_infrastructure_errors_are_not_kept_and_wait_before_the_next_try(tmp_path):
    waits, answers = [], [{"status": "infrastructure_error"}, {"status": "success", "n": 1}, {"status": "success", "n": 2}]
    journal = SweepJournal(tmp_path, {}, resume=False)
    verify = JournalVerifier(lambda *a, **k: answers.pop(0), journal, 1, sleep=waits.append)
    assert [verify({}, "p").get("n") for _ in range(3)] == [None, 1, 2] and waits == [20]
    again = JournalVerifier(lambda *a, **k: pytest.fail("ran again"), SweepJournal(tmp_path, {}, resume=True), 1)
    assert [again({}, "p")["n"] for _ in range(2)] == [1, 2]
    with pytest.raises(JournalError):
        SweepJournal(tmp_path, {}, resume=False)


def test_checkouts_must_be_clean_copies_of_the_pinned_commit(tmp_path):
    repo = tmp_path / "r"
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    sha = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    assert runner.checkout_problem(tmp_path, [{"repo_id": "r", "commit_sha": sha}]) == ""
    assert "not a clean copy" in runner.checkout_problem(tmp_path, [{"repo_id": "r", "commit_sha": "0" * 40}])
    (repo / ".DS_Store").write_text("x")
    assert re.search("not a clean copy", runner.checkout_problem(tmp_path, [{"repo_id": "r", "commit_sha": sha}]))
