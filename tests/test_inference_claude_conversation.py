"""The multi-turn Claude client. The CLI is scripted, or replaced by a small local Python process."""

import json
import os
import subprocess
import sys
import time

import pytest
from benchmark_support import GOOD_PATCH, MIGRATION, fake_verify, manifest, write_tree
from test_inference_claude_code import CONFIG, NO_TEXT, REFUSED, SIGNED_IN, TOO_LONG, FakeCLI, failure, limit, stream

from molt.baselines.base import ArmFailed, ArmPaused
from molt.baselines.direct_llm import SYSTEM_PROMPT, DirectArm, DirectBudget, DirectContext
from molt.inference import claude_conversation as conv
from molt.inference.client import EMPTY_REPLY, ClientBlocked

USER = {"role": "user", "text": "evidence"}
FINISH = json.dumps({"tool": "finish", "summary": "done"})
EDIT = json.dumps({"actions": [{"tool": "edit_file", "path": "app/mod.py", "old": "lib.old()", "new": "lib.new()"}, {"tool": "run_tests"}]})


class FakeSpawn:
    """Starts scripted CLI processes. Each reply is stdout bytes, or an exception to raise."""

    def __init__(self, *replies):
        self.replies, self.processes = list(replies), []

    def __call__(self, argv, env, cwd):
        if self.replies and isinstance(self.replies[0], OSError):
            raise self.replies.pop(0)
        assert all(p.closed for p in self.processes), "two conversations are open at once"
        self.processes.append(FakeProcess(self, argv, env, cwd))
        return self.processes[-1]

    @property
    def sent(self):
        return [m["message"]["content"][0]["text"] for p in self.processes for m in p.messages]


class FakeProcess:
    def __init__(self, spawn, argv, env, cwd):
        self.spawn, self.argv, self.env, self.cwd = spawn, argv, env, cwd
        self.files, self.messages, self.late, self.closed = os.listdir(cwd), [], b"", False
        self.late_on_close = b""

    def ask(self, data, timeout):
        assert data.endswith(b"\n") and data.count(b"\n") == 1 and not self.closed
        self.messages.append(json.loads(data))
        reply = self.spawn.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def unread(self):
        late, self.late = self.late, b""
        return late

    def stderr(self):
        return b""

    def close(self):
        self.closed, self.late = True, self.late + self.late_on_close


@pytest.fixture(autouse=True)
def gate_open(monkeypatch):
    """The CLI is still scripted; only the environment gate is opened."""
    monkeypatch.delenv("MOLT_NO_NETWORK", raising=False)


def make(*replies, cli=None, **kwargs):
    spawn = FakeSpawn(*replies)
    kwargs.setdefault("usage_credits_off", True)
    return conv.ClaudeConversationClient(CONFIG, executable="/fake/bin/claude", runner=cli or FakeCLI(), spawn=spawn, **kwargs), spawn


def say(client, turns):
    return client.generate("SYSTEM", turns, purpose="t")


def then(turns, reply, text):
    return [*turns, {"role": "model", "text": reply}, {"role": "user", "text": text}]


# -- the conversation ------------------------------------------------------


def test_one_process_receives_only_the_new_turns():
    client, spawn = make(stream("one"), stream("two"), stream("three"))
    turns = [USER]
    for reply, text in (("one", "r1"), ("two", "r2")):
        assert say(client, turns)["text"] == reply
        turns = then(turns, reply, text)
    assert say(client, turns)["text"] == "three"
    process, = spawn.processes
    assert spawn.sent == ["evidence", "r1", "r2"] and all(m["client_composed"] is True for m in process.messages)
    assert client.requests_sent == 3 and client.calls_left == client.max_calls - 3
    client.close()
    client.close()
    assert process.closed and not os.path.exists(process.cwd)


def test_the_process_is_isolated_and_uses_the_pin(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.setenv(name, "must-not-pass")
    client, spawn = make(stream())
    say(client, [USER])
    process, = spawn.processes
    assert process.files == [] and "must-not-pass" not in process.env.values()
    assert process.env["CLAUDE_CODE_DISABLE_ATTACHMENTS"] == "1" and process.env["DISABLE_AUTO_COMPACT"] == "1"
    for flag, value in (("--model", "claude-opus-5-6"), ("--effort", "low"), ("--tools", ""), ("--system-prompt", "SYSTEM"),
                        ("--input-format", "stream-json"), ("--max-turns", "1")):
        assert process.argv[process.argv.index(flag) + 1] == value
    assert {"--safe-mode", "--restricted", "--strict-mcp-config", "--no-session-persistence"} <= set(process.argv)


def test_a_first_turn_starts_a_new_conversation():
    client, spawn = make(stream("one"), stream("two"))
    say(client, [USER])
    say(client, [USER])
    first, second = spawn.processes
    assert first.closed and not second.closed and first.cwd != second.cwd


@pytest.mark.parametrize("turns", [
    [], [{"role": "model", "text": "x"}], [{"role": "user", "text": "  "}],
    then([USER], "another reply", "r"), then([{"role": "user", "text": "edited"}], "one", "r"),
    [USER, {"role": "user", "text": "r"}], then(then([USER], "one", "r"), "x", "r"), [USER, {"role": "model", "text": "one"}],
])
def test_changed_history_is_refused_before_anything_is_sent(turns):
    client, spawn = make(stream("one"), stream("never"))
    say(client, [USER])
    with pytest.raises(ValueError):
        say(client, turns)
    assert spawn.sent == ["evidence"] and client.requests_sent == 1
    with pytest.raises(ValueError, match="do not continue"):
        client.generate("OTHER SYSTEM", then([USER], "one", "r"), purpose="t")


def test_replies_without_text_or_with_surrogates_can_be_continued():
    client, spawn = make(stream(""), stream("bad \ud800"), stream("end"))
    turns = [USER]
    assert say(client, turns)["text"] == ""
    turns = then(turns, EMPTY_REPLY, "r1")
    assert say(client, turns)["text"] == "bad \ud800"
    assert say(client, then(turns, "bad ?", "r2"))["text"] == "end"
    assert len(spawn.processes) == 1


def test_the_price_of_each_message_is_a_share_of_the_running_total():
    client, _ = make(stream("one", total_cost_usd=0.05), stream("two", total_cost_usd=0.07), stream("three", total_cost_usd=None),
                     stream("four", total_cost_usd=0.09))
    turns, seen = [USER], []
    for reply in ("one", "two", "three", "four"):
        raw = say(client, turns)["raw_response"]
        seen.append((raw["list_price_equivalent_usd"], raw["conversation_list_price_equivalent_usd"]))
        turns = then(turns, reply, "r")
    assert seen == [(0.05, 0.05), (0.02, 0.07), (None, None), (None, 0.09)]


# -- gates and failures ----------------------------------------------------


def test_gates_are_checked_before_every_message():
    cli = FakeCLI()
    client, spawn = make(stream("one"), stream("never"), cli=cli)
    say(client, [USER])
    cli.auth = {**SIGNED_IN, "authMethod": "api_key"}
    with pytest.raises(ClientBlocked, match="not signed in"):
        say(client, then([USER], "one", "r"))
    assert spawn.sent == ["evidence"]
    for options in ({"usage_credits_off": False}, {"max_calls": 0}):
        client, spawn = make(stream(), **options)
        with pytest.raises(ClientBlocked):
            say(client, [USER])
        assert spawn.processes == [] and client.requests_sent == 0


@pytest.mark.parametrize("event", [
    limit("allowed_warning"), {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "isUsingOverage": True}}])
@pytest.mark.parametrize("late", [False, True])
def test_a_warning_or_paid_usage_stops_the_next_message(event, late):
    client, spawn = make(stream("one", extra=() if late else [event]), stream("never"))
    assert say(client, [USER])["text"] == "one"
    if late:
        spawn.processes[0].late = json.dumps(event).encode()
    with pytest.raises(ClientBlocked, match="Claude plan"):
        say(client, then([USER], "one", "r"))
    assert spawn.sent == ["evidence"]


@pytest.mark.parametrize("reply, message", [
    (failure("overloaded", 529), "overloaded"),
    (b"", "no result"),
    (subprocess.TimeoutExpired("claude", 300, b""), "no answer within"),
    (BrokenPipeError("gone"), "could not be started"),
    (stream(model="claude-sonnet-5-6"), "not by the pinned"),
    (stream(tools=["Bash"]), "did not run as configured"),
    (stream(extra=[{"type": "system", "subtype": "compact_boundary"}]), "with a summary"),
])
def test_any_error_ends_the_conversation(reply, message):
    client, spawn = make(stream("one"), reply, stream("fresh"))
    say(client, [USER])
    turns = then([USER], "one", "r")
    assert message in say(client, turns)["error"]
    assert spawn.processes[0].closed and not os.path.exists(spawn.processes[0].cwd)
    with pytest.raises(ValueError, match="do not continue"):
        say(client, turns)
    assert say(client, [USER])["text"] == "fresh" and len(spawn.processes) == 2


def test_an_answer_nobody_asked_for_is_an_error():
    client, spawn = make(stream("one"), stream("never"))
    say(client, [USER])
    spawn.processes[0].late = stream("surprise")
    assert "not asked for" in say(client, then([USER], "one", "r"))["error"]
    assert spawn.sent == ["evidence"] and spawn.processes[0].closed


PAID = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "isUsingOverage": True}}


@pytest.mark.parametrize("event", [limit("allowed_warning"), PAID])
def test_a_warning_after_the_last_answer_stops_the_next_conversation(event):
    for close_first in (True, False):
        client, spawn = make(stream("one"), stream("never"))
        say(client, [USER])
        spawn.processes[0].late = json.dumps(event).encode()
        if close_first:
            client.close()
        with pytest.raises(ClientBlocked, match="Claude plan"):
            say(client, [USER])
        assert spawn.sent == ["evidence"]


@pytest.mark.parametrize("late", [json.dumps(limit("allowed_warning")).encode(), stream("surprise")])
def test_output_that_arrives_during_the_sign_in_check_is_read_before_sending(late):
    cli = FakeCLI()
    client, spawn = make(stream("one"), stream("never"), cli=lambda argv, *rest: arrive(argv) or cli(argv, *rest))

    def arrive(argv):
        if argv[1] == "auth" and spawn.processes:
            spawn.processes[0].late = late

    say(client, [USER])
    try:
        assert "not asked for" in say(client, then([USER], "one", "r"))["error"]
    except ClientBlocked as exc:
        assert "Claude plan" in str(exc)
    assert spawn.sent == ["evidence"]


def test_a_failed_message_does_not_carry_the_price_of_the_conversation():
    client, _ = make(stream("one", total_cost_usd=0.05), failure("overloaded", 529, total_cost_usd=0.05))
    say(client, [USER])
    raw = say(client, then([USER], "one", "r"))["raw_response"]
    assert (raw["list_price_equivalent_usd"], raw["conversation_list_price_equivalent_usd"]) == (0.0, 0.05)


def test_a_conversation_continues_after_a_cut_or_empty_reply_but_not_after_a_refusal():
    client, spawn = make(TOO_LONG, NO_TEXT, REFUSED, stream("fresh"))
    assert say(client, [USER])["truncated"]
    turns = then([USER], "cut" * 4, "r1")
    assert say(client, turns)["error"] is None
    turns = then(turns, EMPTY_REPLY, "r2")
    refused = say(client, turns)
    assert refused["blocked"] and refused["error"] is None and refused["conversation_open"] is False and spawn.processes[0].closed
    assert say(client, [USER])["text"] == "fresh"


def test_an_updated_cli_does_not_start_another_conversation():
    cli = FakeCLI()
    client, spawn = make(stream("one"), stream("two"), stream("never"), cli=cli)
    say(client, [USER])
    cli.version = "2.2.0 (Claude Code)"
    assert say(client, then([USER], "one", "r"))["text"] == "two"  # the running process is still the old program
    with pytest.raises(ClientBlocked, match="no longer version 2.1.355"):
        say(client, [USER])
    assert len(spawn.processes) == 1


def test_a_missing_program_is_reported():
    client, spawn = make(OSError("gone"))
    assert "could not be started" in say(client, [USER])["error"] and spawn.processes == []


# -- the direct arm on top of it -------------------------------------------


def run_arm(client, tmp_path, budget=DirectBudget(max_requests=5)):
    repo = tmp_path / "repo"
    write_tree(None, repo)
    schedule = {"input": 0, "cached_input": 0, "output": 0, "basis": client.zero_cost_basis}
    arm = DirectArm("A", client, {MIGRATION: DirectContext("## Facts\n")}, budget=budget, price_schedule=schedule)
    return arm.run(manifest(), repo, replicate=1, run_tests=lambda patch: fake_verify(manifest(), patch))


def test_the_tool_loop_runs_in_one_conversation(tmp_path):
    client, spawn = make(stream("not json", total_cost_usd=0.01), stream(EDIT, total_cost_usd=0.03), stream(FINISH, total_cost_usd=0.04))
    result = run_arm(client, tmp_path)
    process, = spawn.processes
    assert result.patch == GOOD_PATCH and result.terminal_status is None and process.closed
    assert process.argv[process.argv.index("--system-prompt") + 1] == SYSTEM_PROMPT
    assert spawn.sent[0].startswith("## Facts") and "the reply is not one JSON object" in spawn.sent[1] and "status: success" in spawn.sent[2]
    assert result.usage == {"calls": 3, "prompt_tokens": 720, "cached_prompt_tokens": 90, "output_tokens": 90, "thinking_tokens": 60}
    assert result.cost_usd == 0.0 and "usage credits off" in result.cost_basis
    assert result.provenance["list_price_equivalent_usd"] == 0.04 and result.provenance["client_config"]["cli_version"] == "2.1.355"
    responses = json.loads(result.artifacts["responses.json"])
    assert len(responses) == 3 and "secret-path" not in result.artifacts["responses.json"]


def test_a_full_context_ends_the_run_instead_of_editing_history(tmp_path):
    listing = json.dumps({"tool": "read_file", "path": "app/mod.py"})
    client, spawn = make(stream(EDIT), *[stream(listing)] * 4)
    result = run_arm(client, tmp_path, DirectBudget(max_requests=5, max_context_chars=900))
    assert result.terminal_status == "budget_exhausted" and result.verify_anyway and result.provenance["context_full"]
    assert 1 <= len(spawn.sent) < 5 and not any("removed" in t for t in spawn.sent)


def test_a_run_that_may_not_fit_the_call_ceiling_is_not_started(tmp_path):
    client, spawn = make(stream(FINISH), max_calls=4)
    with pytest.raises(ArmPaused, match="4 model calls are left") as caught:
        run_arm(client, tmp_path)
    assert spawn.processes == [] and caught.value.usage["calls"] == 0 and caught.value.cost_usd == 0.0


def test_a_cut_reply_is_malformed_and_the_run_goes_on(tmp_path):
    retry = {"type": "system", "subtype": "api_retry", "error_status": 529, "error": "overloaded"}
    client, _ = make(stream(EDIT, extra=[retry]), TOO_LONG, stream(FINISH))
    result = run_arm(client, tmp_path)
    assert result.patch == GOOD_PATCH and result.terminal_status is None and result.provenance["malformed_replies"] == 1
    assert result.provenance["requests"] == 3 and result.provenance["api_requests"] == 2 + 4 + 1
    assert '"http_status": 529' in result.artifacts["responses.json"]


def test_a_refusal_ends_the_run_and_the_patch_so_far_is_verified(tmp_path):
    client, spawn = make(stream(EDIT), REFUSED, stream("never"))
    result = run_arm(client, tmp_path)
    assert result.patch == GOOD_PATCH and result.terminal_status == "budget_exhausted" and result.verify_anyway
    assert result.provenance["ended_by_refusal"] and result.provenance["malformed_replies"] == 1 and len(spawn.sent) == 2


@pytest.mark.parametrize("late", [False, True])
def test_paid_usage_is_never_recorded_as_free(tmp_path, late):
    client, spawn = make(stream(EDIT), stream(FINISH, extra=() if late else [PAID]))
    if late:
        start = client._spawn
        client._spawn = lambda *a: (setattr(process := start(*a), "late_on_close", json.dumps(PAID).encode()), process)[1]
    result = run_arm(client, tmp_path)
    assert result.terminal_status is None and result.cost_usd is None and "usage credits were being used" in result.cost_basis


@pytest.mark.parametrize("reply, kind", [
    (stream(model="claude-sonnet-5-6"), ArmPaused), (stream(key="ANTHROPIC_API_KEY"), ArmPaused), (failure("unknown", 402), ArmPaused),
    (failure("invalid_request", 400), ArmFailed),
    (stream("x", extra=[limit("allowed_warning")]), ArmPaused), (failure("rate_limit", 429), ArmPaused), (failure("overloaded", 529), ArmFailed)])
def test_a_stopped_run_closes_the_process_and_keeps_what_was_said(tmp_path, reply, kind):
    client, spawn = make(stream(EDIT), reply)
    with pytest.raises(ArmFailed) as caught:
        run_arm(client, tmp_path)
    assert type(caught.value) is kind and spawn.processes[0].closed
    assert "lib.new()" in caught.value.artifacts["transcript.json"] and caught.value.usage["calls"] == 2


# -- the real pipe handling, with a Python process instead of the CLI ------

CHILD = """
import json, sys, time
print("started", file=sys.stderr, flush=True)
for line in sys.stdin:
    text = json.loads(line)["message"]["content"][0]["text"]
    if text == "die": sys.exit(3)
    if text == "hang": print(json.dumps({"type": "assistant"}), flush=True); time.sleep(60)
    print("not json"); print(json.dumps({"type": "assistant", "n": len(text)})); print(json.dumps({"type": "result", "text": text[-3:]}), flush=True)
    if text == "late": print(json.dumps({"type": "rate_limit_event"}), flush=True)
"""


@pytest.fixture
def child(tmp_path):
    process = conv.CliProcess([sys.executable, "-c", CHILD], dict(os.environ), str(tmp_path))
    yield process
    process.close()


def ask(process, text, timeout=20):
    return [json.loads(line) for line in process.ask(conv.user_message(text), timeout).splitlines() if line.startswith(b"{")]


def test_a_process_answers_message_by_message(child):
    for text in ("one", "zwei \u2028 \ud800 \U0001f600 end", "x" * 1_000_000 + "end"):
        assert ask(child, text) == [{"type": "assistant", "n": len(text)}, {"type": "result", "text": text[-3:]}]
    ask(child, "late")
    late, deadline = b"", time.monotonic() + 10
    while not late and time.monotonic() < deadline:
        late = child.unread()
        time.sleep(0.01)
    assert json.loads(late)["type"] == "rate_limit_event" and child.unread() == b"" and b"started" in child.stderr()


def test_an_idle_process_may_finish_what_it_was_writing(tmp_path):
    code = "import sys, time\nsys.stdin.readline(); print('{\"type\": \"result\"}', flush=True)\nsys.stdin.read(); time.sleep(0.2); print('last')"
    process = conv.CliProcess([sys.executable, "-c", code], dict(os.environ), str(tmp_path))
    process.ask(conv.user_message("x"), 20)
    process.close()
    assert process.unread() == b"last\n" and process._process.returncode == 0


def test_a_process_that_ends_or_hangs_does_not_block(child, tmp_path):
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        child.ask(conv.user_message("hang"), 0.5)
    assert b"assistant" in caught.value.output
    start = time.monotonic()
    child.close()
    assert child._process.returncode is not None and time.monotonic() - start < conv.CLOSE_WAIT_S
    other = conv.CliProcess([sys.executable, "-c", CHILD], dict(os.environ), str(tmp_path))
    try:
        assert other.ask(conv.user_message("die"), 20) == b"" and other.ask(conv.user_message("x"), 20) == b"" and other.unread() == b""
    finally:
        other.close()


def test_a_process_that_does_not_read_can_still_be_stopped(tmp_path):
    process = conv.CliProcess([sys.executable, "-c", "import time; time.sleep(60)"], dict(os.environ), str(tmp_path))
    with pytest.raises(subprocess.TimeoutExpired):
        process.ask(conv.user_message("x" * 1_000_000), 0.3)
    start = time.monotonic()
    process.close()
    assert time.monotonic() - start < conv.CLOSE_WAIT_S
