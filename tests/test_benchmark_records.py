import pytest
from benchmark_support import run_record, verification

from molt.benchmark.records import (
    RecordError, add_known, append_jsonl, check_run_records, read_jsonl, recover_torn_tail, run_record_issues, sha256_json, sum_usage, verification_issues,
)


def test_valid_record_and_duplicate_ids():
    rec = run_record()
    assert run_record_issues(rec) == []
    with pytest.raises(RecordError, match="duplicate"):
        check_run_records([rec, rec])


@pytest.mark.parametrize("change, message", [
    ({"terminal_status": "passed"}, "terminal_status"),
    ({"arm": "G"}, "arm"),
    ({"partition": "test"}, "partition"),
    ({"cost_usd": -1}, "cost_usd"),
    ({"cost_usd": True}, "cost_usd"),
    ({"infrastructure_retries": 3}, "infrastructure_retries"),
    ({"usage": {"calls": 1}}, "usage"),
    ({"sites": {"matched": 1}}, "sites"),
    ({"verification": None}, "requires a successful verification"),
    ({"extra": 1}, "unexpected keys"),
])
def test_invalid_records_are_named(change, message):
    assert message in "; ".join(run_record_issues(run_record(**change)))


def test_success_claim_needs_its_stages():
    assert verification_issues(verification()) == []
    assert "tests stage did not pass" in "; ".join(verification_issues(verification(stages={"tests": "not_run"})))
    assert "did not pass" in "; ".join(verification_issues(verification(stages={"install": "error"})))
    assert "probe" in "; ".join(verification_issues(verification(), require_probe=True))
    assert "expected 'other'" in "; ".join(verification_issues(verification(), repo_id="other"))


def test_a_success_must_have_been_compared_with_the_old_version():
    alone = verification()
    next(s for s in alone["stages"] if s["name"] == "tests")["detail"]["baseline"] = "absent"
    assert verification_issues(alone) == []
    assert "old-version baseline" in "; ".join(verification_issues(alone, require_baseline=True))
    assert "old-version baseline" in "; ".join(run_record_issues(run_record(verification=alone)))


def test_sums_are_exact_in_decimal():
    assert add_known([0.1, 0.2]) == 0.3 and add_known([0.1] * 3) == 0.3
    assert add_known([1, 2]) == 3 and isinstance(add_known([1, 2]), int) and add_known([1, None]) is None


def test_missing_usage_never_becomes_zero():
    known = {"calls": 1, "prompt_tokens": 5, "cached_prompt_tokens": None, "output_tokens": 2, "thinking_tokens": 1}
    total = sum_usage([known, known])
    assert total["calls"] == 2 and total["prompt_tokens"] == 10 and total["cached_prompt_tokens"] is None
    assert sum_usage([known, None]) is None


def test_a_lone_surrogate_can_be_logged_and_hashed(tmp_path):
    entry = {"summary": "done \ud800 \\", "ok": "\u00e9"}
    append_jsonl(tmp_path / "x.jsonl", entry)
    assert read_jsonl(tmp_path / "x.jsonl") == [entry] and len(sha256_json(entry)) == 64


def test_jsonl_round_trip_and_torn_tail(tmp_path):
    path = tmp_path / "x.jsonl"
    assert read_jsonl(path) == []
    append_jsonl(path, {"a": 1})
    append_jsonl(path, {"b": "\u2028"})
    with open(path, "ab") as fh:
        fh.write(b'{"torn": ')
    with pytest.raises(RecordError, match="x.jsonl:3"):
        read_jsonl(path)
    assert recover_torn_tail(path) == '{"torn": '
    assert read_jsonl(path) == [{"a": 1}, {"b": "\u2028"}]
    assert (tmp_path / "x.jsonl.torn").read_text() == '{"torn": \n'
    assert recover_torn_tail(path) is None
