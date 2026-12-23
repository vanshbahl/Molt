import math
from fractions import Fraction

import pytest
from benchmark_support import run_record

from molt.benchmark import metrics as m


def test_wilson_known_values():
    lo, hi = m.wilson_interval(8, 10)
    assert (round(lo, 4), round(hi, 4)) == (0.4902, 0.9433)  # standard published example
    assert m.wilson_interval(0, 5)[0] == 0.0 and round(m.wilson_interval(0, 5)[1], 4) == 0.4345
    assert m.wilson_interval(5, 5)[1] == 1.0
    assert m.wilson_interval(0, 0) is None
    with pytest.raises(ValueError):
        m.wilson_interval(3, 2)


def test_infrastructure_errors_stay_in_the_primary_denominator():
    s = m.success_summary([run_record("a"), run_record("b", status="infrastructure_error"), run_record("c", status="abstained"),
                           run_record("d", status="not_available")])
    assert (s["successes"], s["n"], s["infrastructure_errors"]) == (1, 3, 1)
    assert s["rate"] == 1 / 3 and s["evaluable_only_rate"] == 1 / 2 and s["wilson_95"]


def test_related_repositories_get_no_binomial_interval():
    s = m.success_summary([run_record("a", family="f"), run_record("b", family="f")])
    assert s["wilson_95"] is None and "family" in s["interval_omitted"]
    assert m.success_summary([])["rate"] is None


def test_replicates_are_not_pooled():
    recs = [run_record(r, replicate=k, status=s) for k, s in ((1, "success"), (2, "abstained")) for r in "ab"]
    out = m.success_by_replicate(recs)
    assert [v["n"] for v in out["replicates"].values()] == [2, 2]
    assert (out["mean_rate"], out["min_rate"], out["max_rate"]) == (0.5, 0.0, 1.0)


def pair(outcomes, families=None):
    first, second = [], []
    for i, (x, y) in enumerate(outcomes):
        fam = families[i] if families else None
        first.append(run_record(f"r{i}", "D", "success" if x else "abstained", family=fam))
        second.append(run_record(f"r{i}", "A", "success" if y else "abstained", family=fam))
    return first, second


def test_bootstrap_is_paired_seeded_and_clustered():
    d, a = pair([(1, 0)] * 4 + [(1, 1)] * 4)
    out = m.paired_bootstrap(d, a, iterations=2000)
    assert out["difference"] == 0.5 and out["seed"] == 20260924 and out["families"] == 8
    assert out == m.paired_bootstrap(list(reversed(d)), a, iterations=2000)
    assert out["ci_95"] != m.paired_bootstrap(d, a, seed=1, iterations=50)["ci_95"]
    assert out["finding"] and 0 < out["ci_95"][0] < 0.5 < out["ci_95"][1] <= 1
    clustered = m.paired_bootstrap(*pair([(1, 0)] * 4 + [(1, 1)] * 4, ["x"] * 4 + ["y"] * 4), iterations=2000)
    assert clustered["families"] == 2 and clustered["ci_95"] == [0.0, 1.0] and not clustered["finding"]


@pytest.mark.parametrize("d, a", [([3, 3, 1, 0, 3, 3], [3, 2, 0, 1, 1, 1]), ([3, 3, 0, 3, 2, 1, 3], [1, 0, 1, 1, 1, 1, 3])])
def test_an_interval_that_touches_zero_is_not_a_finding(d, a):
    """Successes out of 3 replicates. The exact lower endpoint is 0; float sums of thirds made it about 1e-17."""
    runs = lambda arm, wins: [run_record(f"r{i}", arm, "success" if rep < k else "abstained", replicate=rep + 1)
                              for i, k in enumerate(wins) for rep in range(3)]
    out = m.paired_bootstrap(runs("D", d), runs("A", a))
    assert out["ci_95"][0] == 0.0 and out["ci_95"][1] > 0.5 and out["finding"] is False
    assert out["difference"] == float(Fraction(sum(d) - sum(a), 3 * len(d)))


def test_bootstrap_edges():
    d, a = pair([(1, 1)] * 3)
    same = m.paired_bootstrap(d, a, iterations=100)
    assert same["ci_95"] == [0.0, 0.0] and not same["finding"]
    assert m.paired_bootstrap(d[:1], a[:1])["ci_95"] is None
    lone = m.paired_bootstrap(d, a[:2], iterations=100)
    assert lone["unpaired_repositories"] == ["r2"] and lone["repositories"] == 2
    missing = m.paired_bootstrap(d, [run_record(arm="F", status="not_available", repo=f"r{i}") for i in range(3)])
    assert missing["difference"] is None and missing["note"]


def test_repair_effect():
    c = [run_record("a", "C", "abstained"), run_record("b", "C"), run_record("c", "C"), run_record("d", "C")]
    d = [run_record("a", "D"), run_record("b", "D", "verification_failed"), run_record("c", "D")]
    out = m.repair_effect(c, d)
    assert out == {"pairs": 3, "helped": ["a (replicate 1)"], "harmed": ["b (replicate 1)"], "unchanged": 1, "unpaired": 1}


def test_unrun_stages_are_not_passes():
    out = m.stage_breakdown([run_record("a"), run_record("b", status="forbidden_edit"), run_record("c", status="abstained")])
    assert out["policy"]["ran"] == 2 and out["policy"]["pass_rate"] == 0.5
    assert out["tests"] == {"pass": 1, "fail": 0, "timeout": 0, "error": 0, "not_run": 1, "not_applicable": 0,
                            "no_verification": 1, "ran": 1, "pass_rate": 1.0}
    assert out["probe"]["pass_rate"] is None and out["probe"]["not_applicable"] == 1


def test_missing_usage_is_unavailable():
    recs = [run_record("a"), run_record("b", usage=None)]
    out = m.usage_summary(recs)["prompt_tokens"]
    assert out == {"total": None, "reported": 1, "missing": 1, "reported_subtotal": 100}
    assert m.usage_summary(recs[:1])["prompt_tokens"]["total"] == 100


def test_cost_per_verified_success():
    assert m.cost_per_verified_success([1.0, 2.0, 3.0], 2)["value"] == 3.0
    zero = m.cost_per_verified_success([1.0, 2.0], 0)
    assert zero["value"] == "no finite cost" and zero["spend"]["total"] == 3.0
    assert m.cost_per_verified_success([0.0], 0)["value"] == "no finite cost"
    partial = m.cost_per_verified_success([1.0, None], 1)
    assert partial["value"] == "unavailable" and partial["spend"]["reported_subtotal"] == 1.0
    assert m.cost_per_verified_success([0.0], 1)["value"] == 0.0


def test_cost_models():
    assert m.direct_cost_simple(4, 0.5) == 2.0 and m.molt_cost_simple(4, 3.0, 0.1) == pytest.approx(3.4)
    assert m.direct_cost_simple(4, None) is None and m.molt_cost_simple(4, None, 0.1) is None
    assert m.direct_cost_full(1.0, [2.0, 3.0], [0.5, 0.5]) == 7.0
    assert m.molt_cost_full(1.0, 5.0, 2.0, [0.1, 0.1], [0.5, 0.5]) == pytest.approx(9.2)
    assert m.molt_cost_full(1.0, None, 2.0, [0.1], [0.5]) is None
    with pytest.raises(ValueError):
        m.direct_cost_full(0, [1], [])
    assert m.cumulative(1.0, [1.0, None, 1.0]) == [2.0, None, None]


@pytest.mark.parametrize("rule, direct, application", [(3.0, 0.5, 0.1), (1.0, 0.3, 0.2), (0.0, 0.1, 0.0), (0.7, 0.8, 0.1)])
def test_break_even_is_the_first_cheaper_integer(rule, direct, application):
    out = m.break_even(rule, direct, application, n_observed=5)
    n = out["first_cheaper_n"]
    from fractions import Fraction as F
    r, l, d = (F(str(v)) for v in (rule, direct, application))
    assert r + n * d < n * l and not (n > 0 and r + (n - 1) * d < (n - 1) * l)
    assert out["label"] == ("within observed range" if n <= 5 else "projection")
    assert math.isclose(out["equal_at_n"], float(r / (l - d)))


def test_break_even_at_an_exact_crossing():
    """Equal at exactly n = 10, so 11 is the first cheaper one. The float mean of these costs is below 0.1 or above it."""
    for n in (3, 6, 7, 10):
        out = m.break_even(1.0, m.exact_mean([0.1] * n), m.exact_mean([0.0] * n))
        assert (out["equal_at_n"], out["first_cheaper_n"], out["L"]) == (10.0, 11, 0.1)
    assert m.exact_mean([]) is None and m.exact_mean([0.1, None]) is None


def test_break_even_without_a_crossing():
    assert m.break_even(1.0, 0.1, 0.1)["status"] == "no_crossover"
    assert m.break_even(1.0, 0.1, 0.2)["first_cheaper_n"] is None
    assert m.break_even(None, 0.1, 0.0)["status"] == "unavailable"
    with pytest.raises(ValueError):
        m.break_even(-1, 1, 0)


def test_macro_average_weights_migrations_equally():
    assert m.macro_average([1.0, 0.0, None]) == 0.5 and m.macro_average([]) is None
