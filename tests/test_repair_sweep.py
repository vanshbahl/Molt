"""Protocol section 5 budget selection. All trajectories here are synthetic."""

import copy

import pytest

from molt.inference.evidence import HeldOutAccessError
from molt.repair import sweep

SAFE = {1: True, 2: True, 3: True, 5: True}


def trajectory(replicate, successes, *, repos=10, source="live_api", safe=SAFE, initial=None, **kw):
    """``successes`` maps budget to the number of successful repositories."""
    ids = [f"r{i}" for i in range(repos)]
    initial = successes[1] if initial is None else initial
    out = {
        "schema": "molt.repair_trajectory.v1", "run_id": f"run{replicate}", "partition": "development",
        "migration_id": "m", "replicate": replicate, "config": {"max_proposals": 5}, "verifier": "fake",
        "generation": {"model_requested": "m-1", "generation_config": {"temperature": 0.0}}, "engine_version": "1",
        "model_versions": ["m-1-001"],
        "evidence_packet": {"hashes": {"x": "1"}}, "response_sources": [source], "stop_reason": "budget_reached",
        "development_set": [{"repo_id": i} for i in ids], "safety_fixtures": [{"fixture_id": "f"}],
        "candidates": [{"evaluation": {"repositories": [{"repo_id": i, "verified_success": n < initial}
                                                        for n, i in enumerate(ids)]}}],
        "prefixes": {str(b): {"complete": True, "verified_successes": s, "requests": b, "excused_abstentions": 2,
                              "successful_repo_ids": ids[:s], "required_fixtures": "pass" if safe[b] else "not_run"}
                     for b, s in successes.items()},
    }
    out.update(kw)
    return out


def test_tolerance_uses_exact_arithmetic():
    assert [sweep.tolerance(n) for n in (1, 5, 10, 11, 20, 21, 70, 71)] == [1, 1, 1, 2, 2, 3, 7, 8]


@pytest.mark.parametrize("successes, n, expected", [
    ({1: 10, 2: 10, 3: 10, 5: 10}, 20, 1),  # tie goes to the smaller budget
    ({1: 8, 2: 10, 3: 10, 5: 10}, 20, 1),  # exactly at max - 2
    ({1: 7, 2: 8, 3: 10, 5: 10}, 20, 2),
    ({1: 0, 2: 3, 3: 8, 5: 10}, 20, 3),
    ({1: 0, 2: 3, 3: 7, 5: 10}, 20, 5),
    ({1: 9, 2: 5, 3: 5, 5: 5}, 20, 1),  # not necessarily monotone
])
def test_registered_rule(successes, n, expected):
    assert sweep.select_budget(successes, SAFE, n) == expected


def test_unsafe_budgets_are_skipped_but_still_set_the_maximum():
    s = {1: 10, 2: 10, 3: 10, 5: 10}
    assert sweep.select_budget(s, {**SAFE, 1: False, 2: False}, 20) == 3
    assert sweep.select_budget({1: 5, 2: 5, 3: 5, 5: 10}, {**SAFE, 5: False}, 20) is None
    with pytest.raises(sweep.SweepError):
        sweep.select_budget({1: 1}, {1: True}, 5)


def test_sweep_sums_replicates_and_reports_requests():
    result = sweep.run_sweep([trajectory(2, {1: 2, 2: 6, 3: 7, 5: 8}), trajectory(1, {1: 3, 2: 7, 3: 8, 5: 8})])
    assert result["n_dev_runs"] == 20 and result["tolerance"] == 2 and result["threshold"] == 14
    assert [r["verified_successes"] for r in result["budgets"]] == [5, 13, 15, 16]
    assert {r["excused_abstentions"] for r in result["budgets"]} == {2 * result["replicates"]}
    assert result["selected_budget"] == 3 and result["responses_live"] is True and result["notes"] == []
    row = result["budgets"][2]
    assert row["requests"] == 6 and row["requests_per_success"] == 0.4 and row["marginal_successes"] == 2
    assert len(row["paired_vs_initial"]["helped"]) == 10 and row["paired_vs_initial"]["harmed"] == []


def test_harm_against_the_initial_rule_is_reported():
    row = sweep.run_sweep([trajectory(1, {1: 0, 2: 1, 3: 1, 5: 1}, initial=3)])["budgets"][1]
    assert [h["repo_id"] for h in row["paired_vs_initial"]["harmed"]] == ["r1", "r2"]


def test_replicate_without_a_safe_rule_blocks_the_budget():
    result = sweep.run_sweep([trajectory(1, {1: 0, 2: 1, 3: 1, 5: 1}, safe={**SAFE, 1: False})])
    assert result["selected_budget"] == 2 and result["budgets"][0]["replicates_without_safe_rule"] == [1]
    none = sweep.run_sweep([trajectory(1, {1: 0, 2: 0, 3: 0, 5: 0}, safe=dict.fromkeys(SAFE, False))])
    assert none["selected_budget"] is None and any("amendment" in n for n in none["notes"])
    assert none["budgets"][0]["requests_per_success"] is None


def test_replayed_responses_are_labelled_synthetic_and_zero_success_choice_is_flagged():
    result = sweep.run_sweep([trajectory(1, {1: 0, 2: 1, 3: 1, 5: 1}, source="replay:test_recording")])
    assert result["responses_live"] is False and result["selected_budget"] == 1
    assert any("synthetic" in n for n in result["notes"]) and any("zero verified successes" in n for n in result["notes"])


def test_incomparable_or_incomplete_trajectories_are_refused():
    ok = trajectory(1, {1: 1, 2: 1, 3: 1, 5: 1})
    incomplete = copy.deepcopy(ok)
    incomplete["prefixes"]["5"]["complete"] = False
    short = copy.deepcopy(ok)
    del short["prefixes"]["5"]
    other_repos = trajectory(2, {1: 1, 2: 1, 3: 1, 5: 1}, repos=9)
    for bad in ([], [incomplete], [short], [ok, ok], [ok, other_repos], [{**ok, "schema": "x"}],
                [ok, {**ok, "replicate": 2, "run_id": "z", "verifier": "other"}]):
        with pytest.raises(sweep.SweepError):
            sweep.run_sweep(bad)
    with pytest.raises(HeldOutAccessError):
        sweep.run_sweep([{**ok, "partition": "held_out"}])


SAME = {1: 1, 2: 1, 3: 1, 5: 1}


@pytest.mark.parametrize("change", [
    {"generation": {"model_requested": "m-2", "generation_config": {"temperature": 0.0}}},
    {"generation": {"model_requested": "m-1", "generation_config": {"temperature": 1.0}}},
    {"engine_version": "2"},
])
def test_replicates_from_another_model_configuration_or_engine_are_not_pooled(change):
    with pytest.raises(sweep.SweepError, match="differs from run1 in"):
        sweep.run_sweep([trajectory(1, SAME), trajectory(2, SAME, **change)])


@pytest.mark.parametrize("generation", [None, {}, {"model_requested": None, "generation_config": {"temperature": 0.0}},
                                        {"model_requested": "m-1", "generation_config": None}])
def test_live_trajectories_must_name_their_model_and_parameters(generation):
    with pytest.raises(sweep.SweepError, match="does not record which model"):
        sweep.run_sweep([trajectory(1, SAME, generation=generation)])


def test_the_model_is_reported_and_changed_provider_versions_are_flagged():
    result = sweep.run_sweep([trajectory(1, SAME), trajectory(2, SAME, model_versions=["m-1-002"])])
    assert result["generation"]["model_requested"] == "m-1" and result["model_versions"] == ["m-1-001", "m-1-002"]
    assert any("more than one model version" in n for n in result["notes"])
