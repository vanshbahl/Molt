"""The recorded arm smoke test must agree with the container evidence and the pilot. No Docker needed."""

import json
from pathlib import Path

from molt.schema import load_rule

ROOT = Path(__file__).resolve().parents[1]
RUNS = json.loads((ROOT / "experiments/smoke/results.json").read_text())["runs"]
EVIDENCE = {r["repo_id"]: r["stages"]["patched_target"]
            for r in json.loads((ROOT / "experiments/verification/results.json").read_text())["runs"] if r["patch"] == "rule"}


def test_arm_c_reproduced_the_manual_patch_and_its_test_counts():
    runs = [r for r in RUNS if r["arm"] == "C" and r["repo_id"] in EVIDENCE]
    assert len(runs) == 6
    for r in runs:
        expected = EVIDENCE[r["repo_id"]]
        assert [r[k] for k in ("patch_sha256", "passed", "collected")] == [expected[k] for k in ("patch_sha256", "passed", "collected")]


def test_no_run_is_a_success_and_every_run_ended():
    assert len(RUNS) == 16 and {r["terminal_status"] for r in RUNS} == {"abstained", "not_available", "verification_failed"}


def test_the_rules_are_the_unedited_pilot_answers():
    pilot = json.loads((ROOT / "experiments/measured_runs/pyjwt_claude_pilot_20261223T095855Z-6e15f1.json").read_text())
    for r in pilot["replicates"]:
        path = ROOT / f"experiments/smoke/claude_rule_{r['replicate']}.json"
        assert path.read_text().rstrip("\n") == r["response_text"].rstrip("\n") and load_rule(path).sha256 == r["rule_sha256"]
