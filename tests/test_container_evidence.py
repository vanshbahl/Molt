"""The recorded container results must match the patches and manifests in the repository. No Docker needed."""

import json
from pathlib import Path

import pytest

from molt.verification import evaluate_policy, load_manifest, patch_digest

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "benchmarks" / "pyjwt-1-to-2"
RUNS = json.loads((ROOT / "experiments/verification/results.json").read_text())["runs"]
RULE_DIFFS = {r["repo_id"]: r["diff"] for r in json.loads((ROOT / "experiments/reuse/results.json").read_text())["repositories"]}
IDS = [f"{r['repo_id']}-{r['patch']}" for r in RUNS]


def reference(repo_id: str) -> str:
    return (BENCH / "reference_patches" / f"{repo_id}.patch").read_bytes().decode()


def test_every_repository_was_run_with_both_patches():
    assert sorted((r["repo_id"], r["patch"]) for r in RUNS) == sorted((i, k) for i in RULE_DIFFS for k in ("rule", "reference"))


@pytest.mark.parametrize("run", RUNS, ids=IDS)
def test_recorded_run_matches_the_current_inputs(run):
    manifest = load_manifest(BENCH / "manifests" / f"{run['repo_id']}.json")
    patch = RULE_DIFFS[run["repo_id"]] if run["patch"] == "rule" else reference(run["repo_id"])
    assert run["commit_sha"] == manifest.commit_sha
    assert run["stages"]["patched_target"]["patch_sha256"] == patch_digest(patch)
    assert run["stages"]["old_baseline"]["patch_sha256"] is None
    for stage in run["stages"].values():
        assert stage["image"] == f"{manifest.image}@{manifest.image_digest}"
        assert stage["passed"] + stage["failed"] == stage["collected"]


@pytest.mark.parametrize("run", RUNS, ids=IDS)
def test_only_the_reference_patches_are_recorded_as_reproduced(run):
    assert run["rounds"] == 2 and run["checks"]["outcomes_identical"]
    assert run["stages"]["old_baseline"]["failed"] == 0
    assert run["stages"]["unmodified_target"]["failed"] > 0
    assert run["reproduced"] is (run["patch"] == "reference")
    assert (run["stages"]["patched_target"]["failed"] == 0) is run["reproduced"]


@pytest.mark.parametrize("repo_id", sorted(RULE_DIFFS))
def test_reference_patches_obey_the_edit_policy(repo_id):
    manifest = load_manifest(BENCH / "manifests" / f"{repo_id}.json")
    result = evaluate_policy(reference(repo_id), manifest)
    assert not result.violations, result.violations
