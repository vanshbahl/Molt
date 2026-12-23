"""Live-client gates and retry policy with a fake transport, plus the replay client. No network."""

import copy
import email.message
import http.client
import io
import json
import urllib.request
import urllib.response
from pathlib import Path

import pytest

from molt.inference import client as cl

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNS = REPO_ROOT / "experiments" / "measured_runs"
REAL_RUN = RUNS / "pyjwt_pilot_20260923T185440Z-b6681d.json"
CONFIG = cl.load_model_config(REPO_ROOT / "experiments" / "pilot_config.json")
TURNS = [{"role": "user", "text": "hello"}]
KEY = "fake-test-key"


def body(text="{}", finish="STOP", usage=None, **extra):
    out = {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": finish}], "modelVersion": "fake"}
    if usage is not None:
        out["usageMetadata"] = usage
    return {**out, **extra}


class FakeTransport:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, url, data, headers, timeout):
        self.calls.append({"url": url, "payload": json.loads(data), "headers": headers, "timeout": timeout})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        status, payload = item
        return status, payload if isinstance(payload, bytes) else json.dumps(payload).encode()


class Clock:
    def __init__(self):
        self.now, self.sleeps = 100.0, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def network_flag_off(monkeypatch):
    """The transport is still fake; only the environment gate is opened."""
    monkeypatch.delenv("MOLT_NO_NETWORK", raising=False)


def make(transport, clock=None, **kw):
    clock = clock or Clock()
    return cl.GeminiClient(CONFIG, **{"api_key": KEY, "free_tier_confirmed": True, "transport": transport,
                                      "sleep": clock.sleep, "clock": clock, **kw})


# --- gates -----------------------------------------------------------------


@pytest.mark.parametrize("kw, match", [
    ({"api_key": None}, "GEMINI_API_KEY"), ({"api_key": "  "}, "GEMINI_API_KEY"),
    ({"api_key": "AIzaFAKE\nSECRET"}, "malformed"), ({"api_key": "AIzaFAKE SECRET"}, "malformed"),
    ({"api_key": "AIzaFAKE\u00e9SECRET"}, "malformed"),
    ({"free_tier_confirmed": False}, "Free Tier"), ({"free_tier_confirmed": "yes"}, "Free Tier"),
])
def test_each_gate_blocks_before_the_transport(network_flag_off, kw, match):
    transport = FakeTransport()
    with pytest.raises(cl.ClientBlocked, match=match) as blocked:
        make(transport, **kw).generate("s", TURNS, purpose="t")
    assert transport.calls == [] and "FAKE" not in str(blocked.value) and "SECRET" not in str(blocked.value)


def test_network_flag_blocks_even_with_everything_else_open():
    transport = FakeTransport()
    with pytest.raises(cl.ClientBlocked, match="MOLT_NO_NETWORK"):
        make(transport).generate("s", TURNS, purpose="t")
    assert transport.calls == []


def test_gates_are_rechecked_on_every_call(network_flag_off, monkeypatch):
    transport = FakeTransport((200, body()))
    client = make(transport)
    client.generate("s", TURNS, purpose="t")
    monkeypatch.setenv("MOLT_NO_NETWORK", "1")
    with pytest.raises(cl.ClientBlocked):
        client.generate("s", TURNS, purpose="t")
    assert len(transport.calls) == 1


def test_from_env_reads_only_an_explicitly_named_file(network_flag_off, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("GEMINI_API_KEY=implicit\n")
    with pytest.raises(cl.ClientBlocked, match="not set"):
        cl.GeminiClient.from_env(CONFIG, free_tier_confirmed=True)
    named = tmp_path / "named.env"
    named.write_text("# c\nOTHER=1\nGEMINI_API_KEY='from-file'\n")
    transport = FakeTransport((200, body()))
    cl.GeminiClient.from_env(CONFIG, env_file=named, free_tier_confirmed=True, transport=transport).generate(
        "s", TURNS, purpose="t")
    assert transport.calls[0]["headers"]["x-goog-api-key"] == "from-file"
    with pytest.raises(cl.ClientBlocked, match="Free Tier"):
        cl.GeminiClient.from_env(CONFIG, env_file=named)


# --- retries ---------------------------------------------------------------


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 413, 422, 451])
def test_permanent_4xx_is_never_retried(network_flag_off, status):
    transport = FakeTransport((status, {"error": {"status": "BAD", "message": f"key {KEY} rejected"}}))
    result = make(transport).generate("s", TURNS, purpose="t")
    assert len(transport.calls) == len(result["attempts"]) == 1
    assert result["permanent_error"] and "not retried" in result["error"]
    assert KEY not in json.dumps(result)


def test_transient_errors_retry_twice_then_give_up(network_flag_off):
    clock = Clock()
    transport = FakeTransport((503, {"error": {"message": "busy"}}), TimeoutError("slow"), (429, b"not json"))
    result = make(transport, clock).generate("s", TURNS, purpose="t")
    assert [a["http_status"] for a in result["attempts"]] == [503, None, 429]
    assert result["error"].startswith("gave up after 3 attempts") and not result["permanent_error"]
    assert result["usage"] == cl.empty_usage() and result["text"] == ""
    assert clock.sleeps == [4.0, 4]  # max(backoff, 60/15 rpm spacing)
    assert transport.calls[0]["timeout"] == 60


def test_retry_then_success_keeps_every_attempt(network_flag_off):
    transport = FakeTransport(http.client.IncompleteRead(b""), (200, body("[1]")))
    result = make(transport).generate("s", TURNS, purpose="t")
    assert result["error"] is None and result["text"] == "[1]" and len(result["attempts"]) == 2
    assert result["source"] == "live_api"


@pytest.mark.parametrize("closes", ["ceiling", "network flag"])
def test_a_gate_that_closes_between_attempts_stops_the_retries(network_flag_off, monkeypatch, closes):
    config, sent = copy.deepcopy(CONFIG), []

    def transport(*args):
        sent.append(args)
        if closes == "network flag":
            monkeypatch.setenv("MOLT_NO_NETWORK", "1")
        return 503, b"{}"

    if closes == "ceiling":
        config["price_schedule"]["quotas"]["requests_per_day"] = 1
    client = cl.GeminiClient(config, api_key=KEY, free_tier_confirmed=True, transport=transport, sleep=lambda s: None)
    result = client.generate("s", TURNS, purpose="t")
    assert len(sent) == client.requests_sent == len(result["attempts"]) == 1
    assert result["error"].startswith("stopped after 1 attempts") and not result["permanent_error"]


def test_redirects_are_not_followed(network_flag_off, monkeypatch):
    opened = []

    def reply(code):
        def open_(self, req):
            opened.append(req.full_url)
            headers = email.message.Message()
            headers["Location"] = "http://attacker.example/x"
            response = urllib.response.addinfourl(io.BytesIO(json.dumps(body("{}")).encode()), headers, req.full_url, code)
            response.msg = "x"
            return response
        return open_

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", reply(302))
    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", reply(200))
    result = make(cl.urllib_transport).generate("s", TURNS, purpose="t")
    assert len(opened) == 1 and opened[0].startswith(cl.API_ROOT)
    assert result["permanent_error"] and result["attempts"][0]["http_status"] == 302 and result["text"] == ""


def test_a_locally_rejected_request_is_reported_without_the_key(network_flag_off):
    transport = FakeTransport(ValueError(f"Invalid header value b'{KEY}'"))
    result = make(transport).generate("s", TURNS, purpose="t")
    assert result["permanent_error"] and len(result["attempts"]) == 1 and KEY not in json.dumps(result)


@pytest.mark.parametrize("status, data", [
    (400, json.dumps({"error": {"message": "m" * (500 - 5) + KEY}}).encode()),
    (403, b"p" * (200 - 5) + KEY.encode()),
    (200, b"p" * (4000 - 5) + KEY.encode()),
    (200, json.dumps(body(KEY, note={KEY: [KEY]})).encode()),
    (400, b'{"error": {"message": "' + b"m" * (500 - 5) + KEY.replace("f", "\\u0066", 1).encode() + b'"}}'),
])
def test_no_part_of_the_key_survives_redaction(network_flag_off, status, data):
    text = json.dumps(make(FakeTransport((status, data))).generate("s", TURNS, purpose="t"))
    assert KEY[:5] not in text and KEY[-5:] not in text


def test_unreadable_200_is_reported_and_not_resent(network_flag_off):
    transport = FakeTransport((200, b"<html>"))
    result = make(transport).generate("s", TURNS, purpose="t")
    assert "unreadable body" in result["error"] and len(transport.calls) == 1
    assert result["raw_response"] == {"undecodable_body": "<html>"}


def test_requests_are_spaced_and_capped(network_flag_off):
    clock = Clock()
    transport = FakeTransport((200, body()), (200, body()))
    client = make(transport, clock)
    client.generate("s", TURNS, purpose="t")
    clock.now += 1
    client.generate("s", TURNS, purpose="t")
    assert clock.sleeps == [3.0]
    client.requests_sent = CONFIG["price_schedule"]["quotas"]["requests_per_day"]
    with pytest.raises(cl.ClientBlocked, match="ceiling"):
        client.generate("s", TURNS, purpose="t")


# --- payload and extraction ------------------------------------------------


def test_payload_merges_same_role_turns_and_maps_assistant():
    turns = [{"role": "user", "text": "a"}, {"role": "user", "text": "b"}, {"role": "assistant", "text": "c"}]
    contents = cl.build_payload(CONFIG, "sys", turns)["contents"]
    assert [(c["role"], [p["text"] for p in c["parts"]]) for c in contents] == [("user", ["a", "b"]), ("model", ["c"])]
    with pytest.raises(ValueError):
        cl.build_payload(CONFIG, "sys", [{"role": "system", "text": "x"}])


def test_missing_usage_is_null_and_zero_is_kept():
    assert cl.extract_response(body())["usage"] == cl.empty_usage()
    usage = cl.extract_response(body(usage={"promptTokenCount": 0, "totalThoughtTokens": 7}))["usage"]
    assert usage["prompt_tokens"] == 0 and usage["thinking_tokens"] == 7 and usage["output_tokens"] is None


@pytest.mark.parametrize("value", ["4712", 4712.0, True, -1, [1]])
def test_a_value_that_is_not_a_token_count_is_unavailable(value):
    out = cl.extract_response(body(usage={"promptTokenCount": value, "candidatesTokenCount": 3}))
    assert out["usage"]["prompt_tokens"] is None and out["usage"]["output_tokens"] == 3
    assert out["raw_response"]["usageMetadata"]["promptTokenCount"] is value


def test_blocked_truncated_and_thought_parts():
    assert cl.extract_response(body(finish="SAFETY"))["blocked"]
    assert cl.extract_response({"promptFeedback": {"blockReason": "OTHER"}})["blocked"]
    assert cl.extract_response(body(finish="MAX_TOKENS"))["truncated"]
    parts = {"candidates": [{"content": {"parts": [{"text": "hidden", "thought": True}, {"text": "shown"}]}}]}
    assert cl.extract_response(parts)["text"] == "shown"


# --- replay ----------------------------------------------------------------


def test_replay_of_a_measured_run_includes_its_failures():
    client = cl.ReplayClient.from_measured_run(REAL_RUN, check_prompt=False)
    first, second = (client.generate("s", TURNS, purpose="t") for _ in range(2))
    assert first["model_version"] == "gemini-3.7-flash" and first["usage"]["prompt_tokens"] == 4712
    assert first["usage"]["thinking_tokens"] is None and first["source"] == "replay:measured_run"
    assert first["replayed_from"]["replicate"] == 1
    assert second["error"].startswith("gave up") and len(second["attempts"]) == 3
    with pytest.raises(cl.ReplayError, match="exhausted"):
        client.generate("s", TURNS, purpose="t")


def test_every_recorded_run_file_can_be_replayed():
    for path in sorted(RUNS.glob("*.json")):
        run = json.loads(path.read_text())
        client = cl.ReplayClient.from_measured_run(path, check_prompt=False)
        for rep in run["replicates"]:
            result = client.generate("s", TURNS, purpose="t")
            answered = rep["request_status"] == "ok" if "request_status" in rep else rep["outcome"] != "transport_failure"
            assert (result["error"] is None) == answered


def test_replay_refuses_a_different_prompt():
    client = cl.ReplayClient.from_measured_run(REAL_RUN)
    with pytest.raises(cl.ReplayError, match="different prompt"):
        client.generate("s", TURNS, purpose="t")


def test_replay_detects_an_edited_recording(tmp_path):
    run = json.loads(REAL_RUN.read_text())
    run["replicates"][0]["response_text"] += " "
    edited = tmp_path / "run.json"
    edited.write_text(json.dumps(run))
    with pytest.raises(cl.ReplayError, match="differs from its raw response"):
        cl.ReplayClient.from_measured_run(edited)


def test_replay_from_a_recordings_file(tmp_path):
    path = tmp_path / "rec.json"
    path.write_text(json.dumps({"schema": cl.RECORDINGS_SCHEMA, "responses": [body("x"), {"error": "down"}]}))
    client = cl.ReplayClient.from_responses(path)
    assert client.generate("s", TURNS, purpose="t")["text"] == "x"
    assert client.generate("s", TURNS, purpose="t")["error"] == "down"
    path.write_text(json.dumps({"responses": []}))
    with pytest.raises(cl.ReplayError):
        cl.ReplayClient.from_responses(path)
