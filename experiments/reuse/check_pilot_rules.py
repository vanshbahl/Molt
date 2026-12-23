#!/usr/bin/env python3
"""Apply the rules of one pilot run, unedited, and compare them with the manual rule.

Each generated rule is applied to a copy of the synthetic fixture, whose own
tests are then run, and statically to the three pinned development
repositories. No code from those repositories is executed.

    .venv/bin/python experiments/reuse/check_pilot_rules.py RUN.json --cache DIR
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

import run_reuse as reuse

from molt.engine import apply_rule  # noqa: E402  (run_reuse adds src to the path)

FIXTURE = reuse.ROOT / "tests" / "fixtures" / "pyjwt_repo"
VERIFY = ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"]
PROSE = {"id", "description", "reason"}


def operations(rule: dict) -> list:
    """What a rule does, without names and explanations."""
    ops = [{k: v for k, v in op.items() if k not in PROSE} for op in rule["operations"]]
    return sorted(json.dumps(op, sort_keys=True) for op in ops)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run", type=Path)
    ap.add_argument("--cache", required=True, type=Path, help="clones made by run_reuse.py, outside this repository")
    args = ap.parse_args(argv)
    run = json.loads(args.run.read_text(encoding="utf-8"))
    labels = json.loads((reuse.BENCH / "site_labels.json").read_text(encoding="utf-8"))["repositories"]
    manifests = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((reuse.BENCH / "manifests").glob("*.json"))]
    manual_rule = json.loads(reuse.RULE.read_text(encoding="utf-8"))
    manual = {r["repo_id"]: r for r in json.loads(reuse.RESULTS.read_text(encoding="utf-8"))["repositories"]}
    manual_fixture = apply_rule(reuse.RULE, FIXTURE, repo_label="pyjwt_repo").to_dict()
    replicates = []
    with tempfile.TemporaryDirectory(prefix="molt-pilot-") as tmp:
        for rep in run["replicates"]:
            row = {"replicate": rep["replicate"], "outcome": rep["outcome"], "rule_sha256": rep["rule_sha256"]}
            replicates.append(row)
            if rep["outcome"] != "valid":
                continue
            reuse.RULE = Path(tmp) / f"rule_{rep['replicate']}.json"
            reuse.RULE.write_text(json.dumps(rep["rule"]), encoding="utf-8")
            fixture = apply_rule(reuse.RULE, FIXTURE, repo_label="pyjwt_repo", verify_command=VERIFY).to_dict()
            row["same_operations_as_manual_rule"] = operations(rep["rule"]) == operations(manual_rule)
            row["fixture"] = {"status": fixture["status"], "tests": fixture["verification"]["status"], "summary": fixture["summary"],
                              "same_diff_as_manual_rule": fixture["diff"] == manual_fixture["diff"]}
            row["repositories"] = [
                {**{k: r[k] for k in ("repo_id", "commit_sha", "required_sites", "required_sites_changed", "declared_abstentions",
                                      "label_mismatches", "deterministic", "second_pass_changed", "test_suite")},
                 "same_diff_as_manual_rule": r["diff"] == manual[r["repo_id"]]["diff"]}
                for r in (reuse.evaluate(m, labels[m["repo_id"]], args.cache.resolve()) for m in manifests)]
    out = {"schema": "molt.pilot_rule_check.v1", "run_id": run["run_id"], "model": run["model_requested"],
           "evidence": "fixture tests ran; the real repositories were transformed statically and their test suites were not run",
           "replicates": replicates}
    path = Path(__file__).resolve().parent / f"pilot_check_{run['run_id']}.json"
    path.write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
