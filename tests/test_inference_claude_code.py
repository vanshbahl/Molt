"""The Claude Code client with a scripted CLI. No process is started and no model is called."""

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

from molt.inference import claude_code as cc
from molt.inference.client import REPLAY_MEASURED, ClientBlocked, ReplayClient, ReplayError, load_model_config
from molt.inference.generate import propose
from molt.inference.usage import UsageLedger

ROOT = Path(__file__).resolve().parent.parent
CONFIG = load_model_config(ROOT / "experiments" / "claude_config.json")
RULE = (ROOT / "migrations" / "pyjwt-1-to-2" / "rule.json").read_text(encoding="utf-8")
MODEL = "claude-opus-5-6"
TURNS = [{"role": "user", "text": "evidence"}]
SIGNED_IN = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "email": "someone@example.com"}


def stream(text="{}", *, model=MODEL, stop="end_turn", key="none", tools=(), extra=(), ids=("m1",), **result):
    usage = {"input_tokens": 10, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 30, "output_tokens": 50,
             "output_tokens_details": {"thinking_tokens": 20}}
    events = [{"type": "system", "subtype": "init", "model": model, "tools": list(tools), "mcp_servers": [],
               "apiKeySource": key, "cwd": "/private/secret-path", "claude_code_version": "2.1.355"}, *extra]
    for mid in ids:
        events.append({"type": "assistant", "message": {"id": mid, "model": model, "stop_reason": None,
                                                        "content": [{"type": "thinking", "thinking": "hm"}]}})
        events.append({"type": "assistant", "message": {"id": mid, "model": model, "stop_reason": None,
                                                        "content": [{"type": "text", "text": text}]}})
    events.append({"type": "result", "subtype": "success", "is_error": False, "stop_reason": stop, "num_turns": 1,
                   "usage": usage, "total_cost_usd": 0.01, **result})
    return "\n".join(["[claude-code:diagnostic] not json", *map(json.dumps, events)]).encode()


def limit(status):
    return {"type": "rate_limit_event", "rate_limit_info": {"status": status, "resetsAt": 1}}


def failure(kind, http=None, message="failed", replies=(), **result):
    """An answer that the CLI reports as an error, after any partial replies."""
    return "\n".join(map(json.dumps, [
        {"type": "system", "subtype": "init", "tools": [], "mcp_servers": [], "apiKeySource": "none"},
        *({"type": "assistant", "message": {"id": f"m{i}", "model": MODEL, "content": [{"type": "text", "text": t}]}} for i, t in enumerate(replies)),
        {"type": "assistant", "error": kind, "is_api_error_message": True, "message": {"model": "<synthetic>", "content": []}},
        {"type": "result", "subtype": "success", "is_error": True, "result": message, "api_error_status": http, **result}])).encode()


class FakeCLI:
    def __init__(self, *replies, version="2.1.355 (Claude Code)", auth=SIGNED_IN):
        self.replies, self.version, self.auth, self.calls = list(replies), version, auth, []

    def __call__(self, argv, stdin, env, cwd, timeout):
        if argv[1:] == ["--version"]:
            return 0, self.version.encode(), b""
        if argv[1] == "auth":
            return 0, json.dumps(self.auth).encode(), b""
        self.calls.append({"argv": argv, "stdin": stdin.decode(), "env": env, "files": os.listdir(cwd), "timeout": timeout})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, tuple) else (0, reply, b"")


@pytest.fixture
def gate_open(monkeypatch):
    """The CLI is still scripted; only the environment gate is opened."""
    monkeypatch.delenv("MOLT_NO_NETWORK", raising=False)


def make(cli, **kwargs):
    kwargs.setdefault("usage_credits_off", True)
    return cc.ClaudeCodeClient(CONFIG, executable="/fake/bin/claude", runner=cli, **kwargs)


def ask(client, turns=TURNS):
    return client.generate("SYSTEM", turns, purpose="test")


def test_a_reply_is_read_with_separate_thinking_tokens(gate_open):
    cli = FakeCLI(stream("hello", extra=[limit("allowed")]))
    result = ask(make(cli))
    assert (result["text"], result["error"], result["model_version"], result["truncated"]) == ("hello", None, MODEL, False)
    assert result["usage"] == {"prompt_tokens": 240, "cached_prompt_tokens": 30, "output_tokens": 30,
                               "thinking_tokens": 20, "total_tokens": 290}
    assert "secret-path" not in json.dumps(result) and "example.com" not in json.dumps(result)


def test_the_call_is_isolated_and_uses_the_pin(gate_open, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK"):
        monkeypatch.setenv(name, "must-not-pass")
    cli = FakeCLI(stream())
    ask(make(cli), [*TURNS, {"role": "user", "text": "feedback"}])
    call = cli.calls[0]
    argv = call["argv"]
    assert "must-not-pass" not in call["env"].values() and call["files"] == []
    assert call["stdin"] == "evidence\n\nfeedback"
    for flag, value in (("--model", MODEL), ("--effort", "low"), ("--tools", ""), ("--system-prompt", "SYSTEM"), ("--max-turns", "1")):
        assert argv[argv.index(flag) + 1] == value
    assert {"--safe-mode", "--restricted", "--strict-mcp-config", "--no-session-persistence"} <= set(argv)
    assert call["env"]["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "8192"
    assert call["env"]["CLAUDE_CODE_DISABLE_ATTACHMENTS"] == "1"  # "@file" in repository text stays text


@pytest.mark.parametrize("cli, options, message", [
    (FakeCLI(), {"usage_credits_off": False}, "usage credits are off"),
    (FakeCLI(), {"max_calls": 0}, "ceiling of 0"),
    (FakeCLI(version="2.1.268 (Claude Code)"), {}, "too old"),
    (FakeCLI(version="nonsense"), {}, "too old"),
    (FakeCLI(auth={"loggedIn": False, "authMethod": "none"}), {}, "not signed in"),
    (FakeCLI(auth={**SIGNED_IN, "authMethod": "api_key"}), {}, "not signed in"),
    (FakeCLI(auth={**SIGNED_IN, "apiProvider": "bedrock"}), {}, "not signed in"),
])
def test_closed_gates_send_nothing(gate_open, cli, options, message):
    client = make(cli, **options)
    with pytest.raises(ClientBlocked, match=message) as caught:
        ask(client)
    assert cli.calls == [] and client.requests_sent == 0 and "example.com" not in str(caught.value)


def test_the_network_flag_blocks_calls():
    cli = FakeCLI(stream())
    with pytest.raises(ClientBlocked, match="MOLT_NO_NETWORK"):
        ask(make(cli))
    assert cli.calls == []


def test_model_turns_are_refused_before_a_call(gate_open):
    cli = FakeCLI(stream())
    for turns in ([], [*TURNS, {"role": "model", "text": "x"}]):
        with pytest.raises(ValueError, match="user turns only"):
            ask(make(cli), turns)
    assert cli.calls == []


def test_a_limit_warning_keeps_the_answer_and_pauses_later_calls(gate_open):
    cli = FakeCLI(stream("kept", extra=[limit("allowed_warning")]), stream())
    client = make(cli)
    assert ask(client)["text"] == "kept"
    with pytest.raises(ClientBlocked, match="Claude plan"):
        ask(client)
    assert len(cli.calls) == 1


def test_paid_usage_reported_by_the_cli_pauses_later_calls(gate_open):
    paid = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "isUsingOverage": True}}
    client = make(FakeCLI(stream("kept", extra=[paid])))
    assert ask(client)["text"] == "kept"
    with pytest.raises(ClientBlocked, match="usage credits are being used"):
        ask(client)


def test_a_refusal_by_the_plan_limit_is_reported_as_429_and_pauses(gate_open):
    client = make(FakeCLI(failure("rate_limit", message="limit reached")))
    result = ask(client)
    assert result["attempts"][-1]["http_status"] == 429 and "limit reached" in result["error"] and not result["permanent_error"]
    with pytest.raises(ClientBlocked):
        ask(client)


@pytest.mark.parametrize("reply, message, permanent", [
    (failure("authentication_failed", 401), "authentication_failed", True),
    (failure("overloaded", 529), "overloaded", False),
    (stream(model="claude-sonnet-5-6"), "not by the pinned", True),
    (stream(key="ANTHROPIC_API_KEY"), "did not run as configured", True),
    (stream(tools=["Bash"]), "did not run as configured", True),
    ((1, b"", b"boom"), "status 1", False),
    (b"", "no result", False),
    (b'{"type": "result", "is_error": false}', "no model reply", False),
    (subprocess.TimeoutExpired("claude", 300), "no answer within", False),
    (OSError("gone"), "could not be started", False),
])
def test_failures_are_returned_not_raised(gate_open, reply, message, permanent):
    result = ask(make(FakeCLI(reply)))
    assert message in result["error"] and result["permanent_error"] is permanent and len(result["attempts"]) == 1


def test_cut_off_and_refused_answers_are_marked(gate_open):
    assert ask(make(FakeCLI(stream(stop="max_tokens"))))["truncated"]
    assert ask(make(FakeCLI(stream(ids=("m1", "m2")))))["truncated"]
    assert ask(make(FakeCLI(stream(stop="refusal"))))["blocked"]


# As the installed CLI reports them: four cut replies, two refusals, two empty replies.
TOO_LONG = failure("max_output_tokens", replies=["cut"] * 4, stop_reason="stop_sequence", num_turns=4)
REFUSED = failure("invalid_request", stop_reason="refusal", num_turns=2)
NO_TEXT = b'{"type": "system", "subtype": "init", "apiKeySource": "none"}\n' \
          b'{"type": "result", "is_error": false, "stop_reason": "end_turn", "num_turns": 2, "result": ""}'


@pytest.mark.parametrize("reply, field, requests", [(TOO_LONG, "truncated", 4), (REFUSED, "blocked", 2), (NO_TEXT, None, 2)])
def test_an_unusable_answer_uses_a_proposal_and_is_not_a_transport_failure(gate_open, tmp_path, reply, field, requests):
    result = ask(make(FakeCLI((1, reply, b""))))  # the CLI exits with 1 after an error
    if field:
        assert result["error"] is None and not result["permanent_error"] and result[field]
        assert result["raw_response"]["api_requests"] == requests
    proposal = propose(make(FakeCLI(reply)), "SYSTEM", TURNS, purpose="t", ledger=UsageLedger(tmp_path / "u.jsonl"), raw_dir=tmp_path)
    assert not proposal.valid and proposal.outcome != "transport_failure" and proposal.error is None


def test_a_complete_answer_survives_a_bad_end_of_the_process(gate_open):
    for reply, note in (((1, stream("kept"), b""), "status 1"), (subprocess.TimeoutExpired("claude", 300, stream("kept")), "no answer within")):
        result = ask(make(FakeCLI(reply)))
        assert result["error"] is None and result["text"] == "kept" and note in result["raw_response"]["process_note"]


def test_one_failed_sign_in_check_is_repeated_and_sends_nothing(gate_open, monkeypatch):
    monkeypatch.setattr(cc, "LOCAL_WAIT_S", 0)
    fails = [subprocess.TimeoutExpired("claude", 30), OSError("busy")]

    class Flaky(FakeCLI):
        def __call__(self, argv, *rest):
            if argv[1] == "auth" and fails:
                raise fails.pop(0)
            return super().__call__(argv, *rest)

    cli = Flaky(stream("ok"))
    assert ask(make(cli))["text"] == "ok" and len(cli.calls) == 1
    fails.extend([OSError("gone")] * 3)
    with pytest.raises(ClientBlocked, match="could not be started"):
        ask(make(cli))


def test_a_billing_refusal_stops_later_calls(gate_open):
    client = make(FakeCLI(failure("unknown", 402)))
    assert ask(client)["permanent_error"]
    with pytest.raises(ClientBlocked, match="billing"):
        ask(client)


def test_paid_usage_is_not_booked_as_free(gate_open, tmp_path):
    paid = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed_warning", "isUsingOverage": True}}
    ledger = UsageLedger(tmp_path / "usage.jsonl")
    propose(make(FakeCLI(stream(extra=[paid]))), "SYSTEM", TURNS, purpose="t", ledger=ledger, raw_dir=tmp_path / "raw")
    entry, = ledger.entries()
    assert entry["cost_usd"] is None


def test_retries_inside_the_cli_are_counted(gate_open):
    retry = {"type": "system", "subtype": "api_retry", "attempt": 1, "error_status": 529, "error": "overloaded"}
    attempts = ask(make(FakeCLI(stream(extra=[retry]))))["attempts"]
    assert [(a["attempt"], a["http_status"]) for a in attempts] == [(1, 529), (2, 200)]


def test_missing_usage_stays_unknown(gate_open):
    assert set(ask(make(FakeCLI(stream(usage={}))))["usage"].values()) == {None}


def test_a_proposal_is_validated_and_booked_at_no_extra_cost(gate_open, tmp_path):
    ledger = UsageLedger(tmp_path / "usage.jsonl")
    proposal = propose(make(FakeCLI(stream(RULE))), "SYSTEM", TURNS, purpose="t", ledger=ledger, raw_dir=tmp_path / "raw")
    entry, = ledger.entries()
    assert proposal.valid and entry["cost_usd"] == 0.0 and "usage credits off" in entry["cost_basis"]


# -- pilot runner --


@pytest.fixture
def pilot():
    spec = importlib.util.spec_from_file_location("run_claude_pilot", ROOT / "experiments" / "run_claude_pilot.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pilot_writes_one_run_with_both_replicates(gate_open, pilot, tmp_path):
    cli = FakeCLI(stream(RULE), stream("not json"))
    assert pilot.main([], client=make(cli, max_calls=2), out_dir=tmp_path) == 0
    path, = tmp_path.glob("*.json")
    record = json.loads(path.read_text(encoding="utf-8"))
    assert [r["outcome"] for r in record["replicates"]] == ["valid", "malformed_json"]
    assert record["summary"]["replicates_completed"] == 2 and record["summary"]["valid_proposals"] == 1
    assert record["generation_config"]["cli_version"] == "2.1.355" and record["status"].startswith("measured")
    assert all((tmp_path / r["raw_path"]).is_file() for r in record["replicates"])
    assert cli.calls[0]["stdin"] == cli.calls[1]["stdin"]


def test_pilot_keeps_the_first_answer_when_the_plan_limit_nears(gate_open, pilot, tmp_path):
    cli = FakeCLI(stream(RULE, extra=[limit("allowed_warning")]))
    assert pilot.main([], client=make(cli), out_dir=tmp_path) == 1
    record = json.loads(next(tmp_path.glob("*.json")).read_text(encoding="utf-8"))
    assert record["summary"]["replicates_completed"] == 1 and "Claude plan" in record["stopped_early"]


def test_pilot_without_confirmation_or_with_check_calls_no_model(gate_open, pilot, tmp_path, capsys):
    cli = FakeCLI()
    assert pilot.main([], client=make(cli, usage_credits_off=False), out_dir=tmp_path) == 2
    assert pilot.main(["--check"], client=make(cli), out_dir=tmp_path) == 0
    assert cli.calls == [] and list(tmp_path.iterdir()) == [] and "No model call" in capsys.readouterr().out


def test_config_pins_opus_at_low_effort():
    assert CONFIG["model_id"] == MODEL and CONFIG["request_parameters"]["effort"] == "low"
    assert CONFIG["generation_replicates_pyjwt_pilot"] == 2


def test_the_measured_claude_run_replays_without_a_call(pilot):
    path, = (ROOT / "experiments" / "measured_runs").glob("pyjwt_claude_pilot_*.json")
    run = json.loads(path.read_text(encoding="utf-8"))
    client = ReplayClient.from_measured_run(path)
    packet = pilot.load_markdown_packet(ROOT / "experiments" / "pilot_evidence_packet.md", ROOT / "experiments" / "rule_schema.json",
                                        migration_id="pyjwt-1-to-2")
    with pytest.raises(ReplayError, match="different prompt"):
        client.generate("other", TURNS, purpose="t")
    for rep in run["replicates"]:
        proposal = propose(client, pilot.SYSTEM_PROMPT, pilot.initial_turns(packet), purpose="replay")
        assert proposal.valid and proposal.rule_sha256 == rep["rule_sha256"] and proposal.source == REPLAY_MEASURED
        assert proposal.model_version == client.model_requested == MODEL
    assert client.generation_config["effort"] == "low"
