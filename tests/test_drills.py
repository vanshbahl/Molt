"""The recorded live failure drills must cover the failures M4 asks for. No Docker needed."""

import json
from pathlib import Path

import pytest

RECORD = json.loads((Path(__file__).resolve().parents[1] / "experiments/verification/drills.json").read_text())
DRILLS = {d["drill"]: d for d in RECORD["drills"]}
# ROADMAP M4: install failure, timeout, test failure, invalid syntax, wrong dependency version,
# changed test collection, forbidden patch paths, missing artifacts.
REQUIRED = {
    "release-does-not-exist": ("install_failure", "missing_artifact"),
    "tests-hang": ("timeout", "timeout"),
    "patch-fails-a-test": ("test_failure", "tests_failed"),
    "patch-does-not-compile": ("syntax_error", None),
    "repository-installs-another-version": ("wrong_dependency_version", None),
    "patch-switches-a-test-off": ("collection_changed", "collection_changed"),
    "test-file-edited": ("policy_violation", None),
    "test-runner-missing": ("infrastructure_error", "missing_artifact"),
    "container-killed": ("infrastructure_error", "container_lost"),
}


@pytest.mark.parametrize("name", DRILLS)
def test_drill_was_classified_as_expected_and_cleaned_up(name):
    drill = DRILLS[name]
    assert drill["observed"] == drill["expected"] and drill["as_expected"] and drill["containers_removed"]


@pytest.mark.parametrize("name", REQUIRED)
def test_required_failure_was_provoked(name):
    observed = DRILLS[name]["observed"]
    assert (observed["status"], observed["category"]) == REQUIRED[name]


def test_the_control_passed_and_nothing_was_left_running():
    assert DRILLS["control-migrated"]["observed"]["status"] == "success"
    assert RECORD["containers_left_running"] == 0
