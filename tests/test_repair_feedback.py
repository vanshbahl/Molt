"""Feedback packets: bounds, recorded truncation, withheld probes, untrusted text."""

import copy
import json

import pytest

from molt.inference.evidence import HeldOutAccessError
from molt.repair.feedback import FeedbackLimits, build_feedback, packet_chars, source_snippets


def stage(name="tests", status="fail", out="", err=""):
    return {"name": name, "status": status, "exit_code": 1, "duration_s": None, "stdout_tail": out, "stderr_tail": err,
            "detail": {}}


def site(decision, i=0, reason="r"):
    return {"op_id": "op", "op": "replace_call", "file": f"m{i}.py", "line": i, "column": 0, "decision": decision,
            "reason": reason, "before": "b", "after": "a" if decision == "changed" else None}


def repo(name="r", success=False, stages=(), sites=(), **kw):
    return {"repo_id": name, "partition": "development", "verified_success": success, "engine_reason": "why",
            "sites_summary": {"matched": 0, "changed": 0, "abstained": 0}, "sites": list(sites), "file_issues": [],
            "verification": {"status": "success" if success else "test_failure", "stages": list(stages)},
            "source_snippets": [], **kw}


def candidate(repos=(), fixtures=(), rule=None, outcome="valid", text="{}", issues=()):
    evaluation = {"totals": {"verified_successes": 0}, "repositories": list(repos), "fixtures": list(fixtures)}
    return {"proposal_index": 1, "eligible": True, "evaluation": evaluation if outcome == "valid" else None,
            "proposal": {"outcome": outcome, "issues": list(issues), "rule": rule or {"operations": []},
                         "response_text": text}}


def test_small_packet_is_complete_and_records_no_truncation():
    failing = repo(stages=[stage("install", "pass", out="noise"), stage(out="E  boom")], sites=[site("abstained")])
    built = build_feedback(candidate([failing, repo("ok", success=True)]))
    packet = built["packet"]
    assert packet["truncations"] == [] and built["record"]["limit_scale"] == "1/1"
    assert [s["name"] for s in packet["repositories"][0]["failed_stages"]] == ["tests"]
    assert packet["repositories"][0]["abstentions"][0]["reason"] == "r"
    assert "failed_stages" not in packet["repositories"][1]
    assert built["record"]["chars"] == packet_chars(packet)


def test_long_output_keeps_the_tail_and_items_are_counted():
    limits = FeedbackLimits(max_text_chars=10, max_items=2)
    built = build_feedback(candidate([repo(stages=[stage(out="x" * 50 + "THE END")],
                                           sites=[site("changed", i) for i in range(5)])]), limits=limits)
    r = built["packet"]["repositories"][0]
    assert r["failed_stages"][0]["stdout_tail"] == "xxxTHE END" and len(r["changed_sites"]) == 2
    assert {"path": "repositories[0].failed_stages[0].stdout_tail", "kind": "text_tail", "original": 57,
            "kept": 10} in built["packet"]["truncations"]
    assert {"path": "repositories[0].changed_sites", "kind": "items", "original": 5, "kept": 2} in built["packet"]["truncations"]


@pytest.mark.parametrize("n_repos, chars", [(1, 100_000), (5, 20_000), (300, 4_000)])
def test_total_bound_always_holds(n_repos, chars):
    limits = FeedbackLimits(max_total_chars=6000)
    noisy = [repo(f"r{i}", stages=[stage(out="\\\n\"" * (chars // 3))], sites=[site("abstained", j, "z" * 500) for j in range(40)])
             for i in range(n_repos)]
    big_rule = {"operations": [{"description": "d" * 500} for _ in range(32)]}
    built = build_feedback(candidate(noisy, rule=big_rule, text="\x00" * 50_000), limits=limits)
    assert built["record"]["chars"] <= 6000 and built["packet"]["truncations"]
    assert built["packet"]["truncations"] == built["record"]["truncations"]
    json.loads(json.dumps(built["packet"]))


def test_oversized_rule_is_marked_as_an_excerpt():
    rule = {"operations": [{"description": "d" * 400} for _ in range(10)]}
    packet = build_feedback(candidate(rule=rule), limits=FeedbackLimits(max_rule_chars=1000))["packet"]
    assert packet["previous_rule"] is None and len(packet["previous_rule_excerpt"]) == 1000


def test_invalid_output_reports_issues_and_the_raw_text():
    packet = build_feedback(candidate(outcome="malformed_json", text="{oops", issues=["invalid JSON: x"]))["packet"]
    assert packet["previous_response_excerpt"] == "{oops" and packet["validation_issues"] == ["invalid JSON: x"]
    assert "repositories" not in packet


def test_harness_detail_is_included_and_bounded():
    failed = {**stage("policy"), "detail": {"violations": ["tests/x.py is not in the allowlist"], "pad": "p" * 3000}}
    packet = build_feedback(candidate([repo(stages=[failed])]))["packet"]
    [shown] = packet["repositories"][0]["failed_stages"]
    assert len(shown["detail_json"]) == 2000 and packet["truncations"][0]["path"].endswith(".detail")
    small = {**stage("policy"), "detail": {"violations": ["x"], "artifacts": [{"path": "/Users/me/x"}]}}
    packet = build_feedback(candidate([repo(stages=[small])]))["packet"]
    assert packet["repositories"][0]["failed_stages"][0]["detail_json"] == '{"violations": ["x"]}'


def test_probe_output_is_withheld():
    probe = {**stage("probe", out="SECRET PROBE"), "detail": {"why": "SECRET PROBE"}}
    packet = build_feedback(candidate([repo(stages=[probe])]))["packet"]
    assert "SECRET PROBE" not in json.dumps(packet)
    assert "withheld" in packet["repositories"][0]["failed_stages"][0]["output"]


def test_failed_fixtures_are_shown_with_expected_and_actual():
    base = {"fixture_id": "f", "required": True, "unsafe_edits": 1, "error": None, "source": "s", "expected": None, "actual": "z"}
    packet = build_feedback(candidate(fixtures=[{**base, "passed": False}, {**base, "fixture_id": "g", "passed": True}]))["packet"]
    assert packet["failed_safety_fixtures"] == [{"fixture_id": "f", "required": True, "error": None, "source": "s",
                                                 "expected": None, "actual": "z"}]


def test_non_development_evaluations_are_refused():
    with pytest.raises(HeldOutAccessError):
        build_feedback(candidate([repo(partition="held_out")]))


def test_building_feedback_does_not_change_the_candidate():
    c = candidate([repo(stages=[stage(out="x" * 9000)])])
    before = copy.deepcopy(c)
    build_feedback(c)
    assert c == before


def test_limits_are_validated():
    with pytest.raises(ValueError):
        FeedbackLimits(max_total_chars=10)
    with pytest.raises(ValueError):
        FeedbackLimits(max_items=0)


def test_source_snippets_map_container_paths_and_stay_inside_the_tree(tmp_path):
    tree = tmp_path / "tree"
    (tree / "app").mkdir(parents=True)
    (tree / "app" / "auth.py").write_text("\n".join(f"line{i}" for i in range(1, 21)))
    outside = tmp_path / "secret.py"
    outside.write_text("password")
    (tree / "link.py").symlink_to(outside)
    out = ('/work/repo/app/auth.py:10: AttributeError\napp/auth.py:10: again\nFile "/x/app/auth.py", line 2, in f\n'
           f"../secret.py:1\n{outside}:1\nlink.py:1\nmissing.py:3\napp/auth.py:999")
    snippets = source_snippets(tree, [stage(out=out), stage("probe", out="app/auth.py:15")])
    assert [(s["file"], s["reported_line"], s["first_line"]) for s in snippets] == [
        ("app/auth.py", 10, 7), ("app/auth.py", 2, 1)]
    assert snippets[0]["text"].splitlines()[0] == "line7"
    assert source_snippets(tree, [stage(status="pass", out="app/auth.py:10")]) == []


@pytest.mark.parametrize("bad", ["/" + "A" * 300 + "/x.py:3", "app.py:" + "9" * 4400, 'File "' + "x" * 300 + '.py", line 3',
                                 'File "app.py", line ' + "9" * 4400, 'File "a\0b.py", line 3'])
def test_unusable_locations_in_untrusted_output_are_ignored(tmp_path, bad):
    (tmp_path / "app.py").write_text("one\ntwo\n")
    [only] = source_snippets(tmp_path, [stage(out=f"{bad}\napp.py:2: E")])
    assert (only["file"], only["reported_line"]) == ("app.py", 2)


def test_logs_are_cut_before_rules():
    rule = {"operations": [{"description": "d" * 400} for _ in range(10)]}  # longer than the manual wide rule
    noisy = [repo(f"r{i}", stages=[stage(out="x" * 9000)], sites=[site("changed", j, "z" * 400) for j in range(15)]) for i in range(4)]
    built = build_feedback(candidate(noisy, rule=rule), reference=candidate(noisy, rule=rule))
    packet = built["packet"]
    assert packet["previous_rule"] == packet["reference_rule"] == rule
    assert built["record"]["limit_scale"] in ("1/4", "1/8") and built["record"]["chars"] <= 24000
