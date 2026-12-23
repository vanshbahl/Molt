"""One-proposal generation: failure classes, retention, ledger. All responses are synthetic test recordings."""

import copy
import json
import os
import stat
from pathlib import Path

import pytest

from molt.inference import generate as gen
from molt.inference.client import GeminiClient, NoRequestMade, ReplayClient, ReplayError, load_model_config
from molt.inference.usage import LedgerError, UsageLedger, cost_record, make_entry, strict_totals, token_coverage

REPO_ROOT = Path(__file__).resolve().parent.parent
RULE = json.loads((REPO_ROOT / "migrations" / "pyjwt-1-to-2" / "rule.json").read_text())
TURNS = [{"role": "user", "text": "hello"}]


def response(text, finish="STOP", usage=None):
    out = {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": finish}], "modelVersion": "synthetic"}
    if usage is not None:
        out["usageMetadata"] = usage
    return out


def edited(**kw):
    rule = copy.deepcopy(RULE)
    rule.update(kw)
    return json.dumps(rule)


def run(resp, tmp_path=None, **kw):
    client = ReplayClient.from_responses([resp])
    if tmp_path is not None:
        kw.update(ledger=UsageLedger(tmp_path / "usage.jsonl"), raw_dir=tmp_path / "raw")
    return gen.propose(client, "sys", TURNS, purpose="test", **kw)


UNKNOWN_OP = [{"op": "run_python", "id": "x", "code": "import os"}]
CHAIN = [{"op": "rename_symbol", "id": "a", "qualified_old_name": "jwt.A", "qualified_new_name": "jwt.A"}]

CASES = {
    "valid": (response(json.dumps(RULE)), "valid", None),
    "fenced": (response("```json\n" + json.dumps(RULE) + "\n```"), "valid", None),
    "malformed": (response('{"schema_version": '), "malformed_json", "invalid_json"),
    "prose around json": (response("Here you go: " + json.dumps(RULE)), "malformed_json", "invalid_json"),
    "two documents": (response("{}{}"), "malformed_json", "invalid_json"),
    "duplicate key": (response('{"a": 1, "a": 2}'), "malformed_json", "invalid_json"),
    "nan": (response('{"a": NaN}'), "malformed_json", "invalid_json"),
    "lone surrogate": (response('{"a": "\\ud800"}'), "malformed_json", "invalid_json"),
    "deep nesting": (response("[" * 200000), "malformed_json", "invalid_json"),
    "moderate nesting": (response('{"operations": ' + "[" * 600 + "]" * 600 + "}"), "malformed_json", "invalid_json"),
    "empty": (response(""), "malformed_json", "empty_response"),
    "text refusal": (response("I cannot help with that."), "malformed_json", "invalid_json"),
    "safety refusal": (response(json.dumps(RULE), finish="SAFETY"), "refused", "provider_block"),
    "prompt blocked": ({"promptFeedback": {"blockReason": "SAFETY"}}, "refused", "provider_block"),
    "truncated": (response(json.dumps(RULE)[:200], finish="MAX_TOKENS"), "truncated", "output_limit"),
    "truncated but parses": (response(json.dumps(RULE), finish="MAX_TOKENS"), "truncated", "output_limit"),
    "unknown op": (response(edited(operations=UNKNOWN_OP)), "schema_invalid", "unknown_operation"),
    "schema version": (response(edited(schema_version="molt.rule.v3")), "schema_invalid", "unsupported_schema_version"),
    "extra field": (response(edited(shell="rm")), "schema_invalid", "schema_violation"),
    "not an object": (response("[]"), "schema_invalid", "not_an_object"),
    "semantic": (response(edited(operations=CHAIN)), "semantic_invalid", "semantic_violation"),
    "transport": ({"error": "HTTP 503"}, "transport_failure", "transient_error"),
    "permanent": ({"error": "HTTP 400", "permanent": True}, "transport_failure", "permanent_error"),
}


@pytest.mark.parametrize("name", CASES)
def test_failure_classes(name, tmp_path):
    resp, outcome, code = CASES[name]
    p = run(resp, tmp_path)
    assert p.outcome == outcome and p.outcome in gen.OUTCOMES
    assert p.valid == (outcome == "valid") and p.consumed == (outcome != "transport_failure")
    if code:
        assert code in p.codes and p.issues
    # Every attempt, good or bad, is retained and charged.
    assert json.loads(Path(p.raw_path).read_text())["proposal_id"] == p.proposal_id
    entries = UsageLedger(tmp_path / "usage.jsonl").entries()
    assert [e["outcome"] for e in entries] == [outcome]
    json.dumps(p.to_dict())


def test_valid_rule_is_returned_unedited_with_its_canonical_hash():
    p = run(CASES["fenced"][0])
    assert p.rule == RULE and p.fence_stripped and p.rule_sha256 == gen.rule_sha256(RULE)
    assert not run(CASES["valid"][0]).fence_stripped
    json.dumps(p.to_dict())


def test_raw_response_is_read_only_and_complete(tmp_path):
    p = run(CASES["malformed"][0], tmp_path)
    path = Path(p.raw_path)
    assert not stat.S_IMODE(os.stat(path).st_mode) & 0o222
    raw = json.loads(path.read_text())
    assert raw["turns"] == TURNS and raw["system"] == "sys"
    assert raw["response"]["raw_response"] == CASES["malformed"][0]
    with pytest.raises(FileExistsError):
        gen.write_immutable_json(path, {})


def test_a_refusing_client_consumes_and_records_nothing(tmp_path):
    ledger = UsageLedger(tmp_path / "usage.jsonl")
    with pytest.raises(ReplayError):
        gen.propose(ReplayClient.from_responses([]), "s", TURNS, purpose="t", ledger=ledger, raw_dir=tmp_path / "raw")
    assert ledger.entries() == [] and not (tmp_path / "raw").exists()


def test_live_client_requires_retention():
    class Live:
        source = "live_api"

        def generate(self, *a, **k):
            pytest.fail("must be refused before any request")

    with pytest.raises(ValueError, match="ledger"):
        gen.propose(Live(), "s", TURNS, purpose="t")


def live(data, monkeypatch, sent):
    """The real live client on a fake transport that always answers HTTP 200."""
    monkeypatch.delenv("MOLT_NO_NETWORK")
    config = load_model_config(REPO_ROOT / "experiments" / "pilot_config.json")
    return GeminiClient(config, api_key="fake-test-key", free_tier_confirmed=True, sleep=lambda s: None,
                        transport=lambda *a: (sent.append(1), (200, data))[1])


def nested(depth):
    return b'{"x": ' + b"[" * depth + b"]" * depth + b"}"


@pytest.mark.parametrize("data, outcome", [
    (json.dumps(response(None)).encode(), "malformed_json"),
    (json.dumps({"candidates": {"a": 1}}).encode(), "malformed_json"),
    (json.dumps({"candidates": [{"content": {"parts": 5}, "finishReason": ["x"]}]}).encode(), "malformed_json"),
    (json.dumps(response("{}", usage={"promptTokenCount": "4712"})).encode(), "schema_invalid"),
    (b"[" * 200000, "transport_failure"), (nested(600), "transport_failure"), (b"\xff", "transport_failure"),
])
def test_every_served_request_is_retained_whatever_the_body(tmp_path, monkeypatch, data, outcome):
    sent, ledger = [], UsageLedger(tmp_path / "usage.jsonl")
    p = gen.propose(live(data, monkeypatch, sent), "s", TURNS, purpose="t", ledger=ledger, raw_dir=tmp_path / "raw")
    assert p.outcome == outcome and len(sent) == 1
    assert len(list((tmp_path / "raw").iterdir())) == 1
    assert [(e["outcome"], e["requests_sent"]) for e in ledger.entries()] == [(outcome, 1)]


@pytest.mark.parametrize("blocked", ["raw", "usage.jsonl"])
def test_nothing_is_sent_when_the_response_could_not_be_retained(tmp_path, monkeypatch, blocked):
    if blocked == "raw":
        (tmp_path / "raw").write_text("not a directory")
    else:
        (tmp_path / "usage.jsonl").mkdir()
    sent = []
    with pytest.raises(NoRequestMade, match="could not be retained"):
        gen.propose(live(b"{}", monkeypatch, sent), "s", TURNS, purpose="t",
                    ledger=UsageLedger(tmp_path / "usage.jsonl"), raw_dir=tmp_path / "raw")
    assert sent == []


def test_a_failed_raw_write_still_reaches_the_ledger(tmp_path, monkeypatch):
    def full(*args):
        raise OSError("disk full")

    monkeypatch.setattr(gen, "write_immutable_json", full)
    with pytest.raises(OSError, match="disk full"):
        run(response("{}"), tmp_path)
    assert [e["outcome"] for e in UsageLedger(tmp_path / "usage.jsonl").entries()] == ["not_classified"]


# --- ledger ----------------------------------------------------------------


def test_absent_usage_stays_null_in_the_ledger(tmp_path):
    p = run(response("{}"), tmp_path)
    assert set(p.usage.values()) == {None}
    line = json.loads((tmp_path / "usage.jsonl").read_text())
    assert set(line["usage"].values()) == {None}
    assert line["cost_usd"] is None and line["requests_sent"] == 0 and line["source"] == "replay:test_recording"


def test_cost_is_null_unless_a_live_call_had_the_assertion():
    assert cost_record("live_api", True)["cost_usd"] == 0.0
    assert cost_record("live_api", False)["cost_usd"] is None
    assert cost_record("replay:measured_run", True)["cost_usd"] is None


def entry(source="live_api", **usage):
    base = {"prompt_tokens": None, "cached_prompt_tokens": None, "output_tokens": None, "thinking_tokens": None,
            "total_tokens": None}
    return make_entry({"source": source, "usage": {**base, **usage}, "attempts": [{}]}, purpose="t", outcome="valid",
                      model_requested="m", free_tier_confirmed=False)


def test_ledger_appends_and_separates_sources(tmp_path):
    ledger = UsageLedger(tmp_path / "u.jsonl")
    assert ledger.entries() == [] and ledger.summary() == {}
    ledger.append(entry(prompt_tokens=5))
    before = ledger.path.read_bytes()
    ledger.append(entry())
    ledger.append(entry("replay:measured_run", prompt_tokens=1000))
    assert ledger.path.read_bytes().startswith(before)
    s = ledger.summary()
    assert s["live_api"]["requests_sent"] == 2 and s["replay:measured_run"]["requests_sent"] == 0
    assert s["live_api"]["tokens"]["prompt_tokens"] == {"reported_sum": 5, "reported": 1, "missing": 1}
    assert s["live_api"]["tokens"]["output_tokens"] == {"reported_sum": None, "reported": 0, "missing": 2}


def test_ledger_rejects_invented_values_and_damage(tmp_path):
    ledger = UsageLedger(tmp_path / "u.jsonl")
    for bad in (True, -1, 1.5, "3"):
        with pytest.raises(LedgerError):
            ledger.append(entry(prompt_tokens=bad))
    with pytest.raises(LedgerError, match="cost_usd"):
        ledger.append({**entry(), "cost_usd": 0.0})
    ledger.append(entry())
    with open(ledger.path, "a") as f:
        f.write('{"torn')
    with pytest.raises(LedgerError, match=":2:"):
        ledger.entries()


def test_totals_are_null_when_any_call_lacks_the_field():
    usages = [{"prompt_tokens": 3, "output_tokens": 0}, {"prompt_tokens": 4}]
    assert strict_totals(usages) == {"calls": 2, "prompt_tokens": 7, "cached_prompt_tokens": None,
                                     "output_tokens": None, "thinking_tokens": None}
    assert strict_totals([])["prompt_tokens"] is None
    assert token_coverage([None])["prompt_tokens"]["missing"] == 1
