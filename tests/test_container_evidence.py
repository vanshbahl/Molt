"""The recorded container results must match the patches and manifests in the repository. No Docker needed."""

import json
from pathlib import Path

import pytest

from molt.schema import load_rule
from molt.verification import evaluate_policy, load_manifest, patch_digest

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "benchmarks" / "pyjwt-1-to-2"
RUNS = json.loads((ROOT / "experiments/verification/results.json").read_text())["runs"]


def diffs(results: str) -> dict:
    return {r["repo_id"]: r["diff"] for r in json.loads((ROOT / "experiments/reuse" / results).read_text())["repositories"]}


RULE_DIFFS, WIDE_DIFFS = diffs("results.json"), diffs("results_wide.json")
PASSING = {(r, "reference") for r in WIDE_DIFFS} | {("drf-jwt", "wide"), ("pyapns2", "wide"), ("social-core", "wide")}
IDS = [f"{r['repo_id']}-{r['patch']}" for r in RUNS]


def reference(repo_id: str) -> str:
    return (BENCH / "reference_patches" / f"{repo_id}.patch").read_bytes().decode()


@pytest.mark.parametrize("scope", ["", "_wide"])
def test_static_results_belong_to_the_committed_rule_and_labels(scope):
    """Without the clones the results cannot be recomputed, but they must fit the rule and labels they were made from."""
    results = json.loads((ROOT / f"experiments/reuse/results{scope}.json").read_text())
    rule = load_rule(ROOT / f"migrations/pyjwt-1-to-2/rule{scope}.json")
    labels = json.loads((ROOT / f"benchmarks/pyjwt-1-to-2/site_labels{scope}.json").read_text())["repositories"]
    assert {r["repo_id"] for r in results["repositories"]} == set(labels)
    for r in results["repositories"]:
        label = labels[r["repo_id"]]
        assert r["rule_sha256"] == rule.sha256
        expected = {(s["file"], s["line"]): s["expected"] for s in label["in_scope"] + label["human_decision"]}
        assert {(s["file"], s["line"]): s["decision"] for s in r["sites"]} == expected
        assert r["required_sites"] == r["required_sites_changed"] == len(label["in_scope"])
        assert r.get("unlabelled_calls", []) == [] and ("unlabelled_calls" in r) is bool(scope)
        assert (r["label_mismatches"], r["second_pass_changed"], r["deterministic"]) == ([], 0, True)


def test_every_repository_was_run_with_every_patch():
    assert sorted((r["repo_id"], r["patch"]) for r in RUNS) == sorted(
        [(i, "rule") for i in RULE_DIFFS] + [(i, k) for i in WIDE_DIFFS for k in ("wide", "reference")])


@pytest.mark.parametrize("run", RUNS, ids=IDS)
def test_recorded_run_matches_the_current_inputs(run):
    manifest = load_manifest(BENCH / "manifests" / f"{run['repo_id']}.json")
    patch = {"rule": RULE_DIFFS, "wide": WIDE_DIFFS}.get(run["patch"], {}).get(run["repo_id"]) or reference(run["repo_id"])
    assert run["commit_sha"] == manifest.commit_sha
    assert run["stages"]["patched_target"]["patch_sha256"] == patch_digest(patch)
    assert run["stages"]["old_baseline"]["patch_sha256"] is None
    for stage in run["stages"].values():
        assert stage["image"] == f"{manifest.image}@{manifest.image_digest}"
        assert stage["passed"] + stage["failed"] == stage["collected"]


@pytest.mark.parametrize("run", RUNS, ids=IDS)
def test_recorded_outcomes_are_the_documented_ones(run):
    assert run["rounds"] == 2 and run["checks"]["outcomes_identical"]
    assert run["stages"]["old_baseline"]["failed"] == 0
    assert run["stages"]["unmodified_target"]["failed"] > 0
    assert run["reproduced"] is ((run["repo_id"], run["patch"]) in PASSING)
    assert (run["stages"]["patched_target"]["failed"] == 0) is run["reproduced"]


@pytest.mark.parametrize("repo_id", sorted(WIDE_DIFFS))
def test_reference_patches_obey_the_edit_policy(repo_id):
    manifest = load_manifest(BENCH / "manifests" / f"{repo_id}.json")
    result = evaluate_policy(reference(repo_id), manifest)
    assert not result.violations, result.violations
