"""Success rates, paired bootstrap, stage breakdowns and cost models.

Pure functions over run records. ``None`` means unavailable and is reported as
such; it is never replaced by zero.
"""

from __future__ import annotations

import math
import random
import statistics
from fractions import Fraction
from typing import Iterable, Mapping, Optional, Sequence

from .records import ARMS, INFRASTRUCTURE_ERROR, NOT_AVAILABLE, STAGES, SUCCESS, TOKEN_KEYS, add_known, exact_sum

Z_95 = 1.959963984540054
BOOTSTRAP_SEED = 20260924
BOOTSTRAP_ITERATIONS = 10000
NO_FINITE_COST = "no finite cost"
UNAVAILABLE = "unavailable"

# Registered comparisons, always "first minus second".
COMPARISONS = (("D", "A"), ("D", "B"), ("D", "C"), ("D", "E"), ("D", "F"), ("C", "A"), ("C", "B"), ("B", "A"))


# ---------------------------------------------------------------------------
# Success rates
# ---------------------------------------------------------------------------


def wilson_interval(successes: int, n: int, z: float = Z_95) -> Optional[list]:
    """Two-sided Wilson score interval; None when there are no observations."""
    if n < 0 or not 0 <= successes <= max(n, 0):
        raise ValueError("successes must be between 0 and n")
    if n == 0:
        return None
    p, z2 = successes / n, z * z
    centre = (p + z2 / (2 * n)) / (1 + z2 / n)
    half = z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / (1 + z2 / n)
    return [0.0 if successes == 0 else max(0.0, centre - half), 1.0 if successes == n else min(1.0, centre + half)]


def select(records: Iterable[Mapping], **criteria) -> list:
    return [r for r in records if all(r[k] == v for k, v in criteria.items())]


def success_summary(records: Sequence[Mapping]) -> dict:
    """Success of one arm on one migration, partition and replicate.

    The primary rate keeps infrastructure failures in the denominator. A rate
    over evaluable runs only is given as a sensitivity analysis. The interval
    needs one repository per family, since related repositories are not
    independent observations.
    """
    records = [r for r in records if r["terminal_status"] != NOT_AVAILABLE]
    n = len(records)
    k = sum(r["terminal_status"] == SUCCESS for r in records)
    evaluable = sum(r["terminal_status"] != INFRASTRUCTURE_ERROR for r in records)
    families = {(r["migration_id"], r["family_id"]) for r in records}
    interval, reason = None, None
    if n == 0:
        reason = "no evaluated runs"
    elif len(families) != n:
        reason = "several runs share a repository family, so they are not independent"
    else:
        interval = wilson_interval(k, n)
    return {"successes": k, "n": n, "rate": k / n if n else None, "wilson_95": interval, "interval_omitted": reason,
            "families": len(families), "infrastructure_errors": n - evaluable,
            "evaluable_only_rate": k / evaluable if evaluable else None}


def success_by_replicate(records: Sequence[Mapping]) -> dict:
    """Per-replicate summaries plus their mean.

    Replicates share repositories, so the mean carries no interval; the spread
    across replicates shows generation variability.
    """
    reps = sorted({r["replicate"] for r in records})
    per = {str(i): success_summary(select(records, replicate=i)) for i in reps}
    rates = [s["rate"] for s in per.values() if s["rate"] is not None]
    return {"replicates": per, "mean_rate": sum(rates) / len(rates) if rates else None,
            "min_rate": min(rates) if rates else None, "max_rate": max(rates) if rates else None}


def macro_average(rates: Iterable[Optional[float]]) -> Optional[float]:
    """Mean with equal weight per migration."""
    known = [r for r in rates if r is not None]
    return sum(known) / len(known) if known else None


# ---------------------------------------------------------------------------
# Paired family-level bootstrap
# ---------------------------------------------------------------------------


def _repository_means(records: Sequence[Mapping]) -> dict:
    """``family -> {repo: mean success over replicates}``, as exact fractions."""
    outcomes = {}
    for r in records:
        if r["terminal_status"] != NOT_AVAILABLE:
            outcomes.setdefault(r["family_id"], {}).setdefault(r["repo_id"], []).append(r["terminal_status"] == SUCCESS)
    return {f: {repo: Fraction(sum(v), len(v)) for repo, v in repos.items()} for f, repos in outcomes.items()}


def _percentile(ordered: Sequence[Fraction], q: Fraction) -> Fraction:
    pos = q * (len(ordered) - 1)
    low = math.floor(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def paired_bootstrap(first: Sequence[Mapping], second: Sequence[Mapping], *, seed: int = BOOTSTRAP_SEED,
                     iterations: int = BOOTSTRAP_ITERATIONS) -> dict:
    """Difference in success rate (first minus second) with a 95% percentile
    interval from resampling whole families.

    Both arms must cover the same repositories; unpaired ones are listed and
    left out. Replicates are averaged within a repository first, so the
    interval is conditional on the frozen bundles and generations. Arithmetic
    is exact: rounding residue must not move an endpoint off zero.
    """
    if iterations < 1:
        raise ValueError("iterations must be positive")
    a, b = _repository_means(first), _repository_means(second)
    units, unpaired = [], []
    for family in sorted(set(a) | set(b)):
        ra, rb = a.get(family, {}), b.get(family, {})
        shared = sorted(set(ra) & set(rb))
        unpaired += sorted(set(ra) ^ set(rb))
        if shared:
            units.append((sum(ra[x] - rb[x] for x in shared), len(shared)))
    out = {"method": "family-level paired percentile bootstrap", "seed": seed, "iterations": iterations,
           "families": len(units), "repositories": sum(n for _, n in units), "unpaired_repositories": unpaired,
           "difference": None, "ci_95": None, "finding": False, "note": None}
    if not units:
        out["note"] = "no repository was evaluated under both arms"
        return out
    out["difference"] = float(sum(d for d, _ in units) / out["repositories"])
    if len(units) < 2:
        out["note"] = "an interval needs at least two families"
        return out
    scale = math.lcm(*(d.denominator for d, _ in units))  # whole numbers keep the resampling loop fast
    units = [(int(d * scale), n) for d, n in units]
    rng = random.Random(seed)
    draws = []
    for _ in range(iterations):
        sample = rng.choices(units, k=len(units))
        draws.append(Fraction(sum(d for d, _ in sample), scale * sum(n for _, n in sample)))
    draws.sort()
    low, high = _percentile(draws, Fraction(25, 1000)), _percentile(draws, Fraction(975, 1000))
    out["ci_95"], out["finding"] = [float(low), float(high)], low > 0 or high < 0
    return out


def repair_effect(initial: Sequence[Mapping], repaired: Sequence[Mapping]) -> dict:
    """Paired C versus D outcome per repository and replicate."""
    c = {(r["repo_id"], r["replicate"]): r["terminal_status"] == SUCCESS for r in initial}
    d = {(r["repo_id"], r["replicate"]): r["terminal_status"] == SUCCESS for r in repaired}
    pairs = sorted(set(c) & set(d))
    label = lambda key: f"{key[0]} (replicate {key[1]})"  # noqa: E731
    return {"pairs": len(pairs), "helped": [label(p) for p in pairs if d[p] and not c[p]],
            "harmed": [label(p) for p in pairs if c[p] and not d[p]],
            "unchanged": sum(c[p] == d[p] for p in pairs), "unpaired": len(set(c) ^ set(d))}


# ---------------------------------------------------------------------------
# Breakdowns
# ---------------------------------------------------------------------------


def stage_breakdown(records: Sequence[Mapping]) -> dict:
    """Stage results with their own denominators.

    ``pass_rate`` divides by stages that ran. Stages that did not run, do not
    apply, or belong to a run without verification are counted apart.
    """
    out = {}
    for name in STAGES:
        counts = {k: 0 for k in ("pass", "fail", "timeout", "error", "not_run", "not_applicable", "no_verification")}
        for r in records:
            if r["verification"] is None:
                counts["no_verification"] += 1
                continue
            status = next((s["status"] for s in r["verification"]["stages"] if s["name"] == name), "not_run")
            counts[status] += 1
        ran = counts["pass"] + counts["fail"] + counts["timeout"] + counts["error"]
        out[name] = {**counts, "ran": ran, "pass_rate": counts["pass"] / ran if ran else None}
    return out


def status_counts(records: Sequence[Mapping]) -> dict:
    out = {}
    for r in records:
        out[r["terminal_status"]] = out.get(r["terminal_status"], 0) + 1
    return dict(sorted(out.items()))


def _measured(values: Sequence[Optional[float]]) -> dict:
    """A total only when every value was reported; the partial sum is kept apart."""
    known = [v for v in values if v is not None]
    return {"total": add_known(values), "reported": len(known), "missing": len(values) - len(known),
            "reported_subtotal": sum(known) if known else None}


def usage_summary(records: Sequence[Mapping]) -> dict:
    return {k: _measured([(r["usage"] or {}).get(k) for r in records]) for k in ("calls",) + TOKEN_KEYS}


def runtime_summary(records: Sequence[Mapping]) -> dict:
    out = {}
    for name in ("generation", "application", "verification"):
        values = [r["runtime_s"][name] for r in records]
        known = [v for v in values if v is not None]
        out[name] = {**_measured(values), "median": statistics.median(known) if known else None}
    return out


def site_summary(records: Sequence[Mapping]) -> dict:
    return {k: _measured([(r["sites"] or {}).get(k) for r in records]) for k in ("matched", "changed", "abstained")}


# ---------------------------------------------------------------------------
# Costs
# ---------------------------------------------------------------------------


def cost_per_verified_success(costs: Sequence[Optional[float]], successes: int) -> dict:
    """All spend, including failures, divided by verified successes.

    With no success there is no finite cost, whatever was spent. With a
    success but an unreported cost the ratio is unavailable.
    """
    if successes < 0:
        raise ValueError("successes must not be negative")
    spend = _measured(list(costs))
    out = {"spend": spend, "successes": successes}
    if successes == 0:
        return {**out, "status": "no_finite_cost", "value": NO_FINITE_COST}
    if spend["total"] is None:
        return {**out, "status": UNAVAILABLE, "value": UNAVAILABLE}
    return {**out, "status": "finite", "value": spend["total"] / successes}


def direct_cost_simple(n: int, per_repository: Optional[float]) -> Optional[float]:
    """``C_direct(n) = n L``."""
    return None if per_repository is None else n * per_repository


def molt_cost_simple(n: int, rule: Optional[float], per_repository: Optional[float]) -> Optional[float]:
    """``C_Molt(n) = R + n D``."""
    return None if rule is None or per_repository is None else rule + n * per_repository


def direct_cost_full(setup: Optional[float], llm: Sequence[Optional[float]],
                     verification: Sequence[Optional[float]]) -> Optional[float]:
    """``C_direct_full = S_direct + sum(L_i + V_direct_i)``."""
    if len(llm) != len(verification):
        raise ValueError("each repository needs one model cost and one verification cost")
    return add_known([setup, *llm, *verification])


def molt_cost_full(setup: Optional[float], rule: Optional[float], dev_verification: Optional[float],
                   application: Sequence[Optional[float]], verification: Sequence[Optional[float]]) -> Optional[float]:
    """``C_Molt_full = S_Molt + R + V_dev + sum(D_i + V_Molt_i)``."""
    if len(application) != len(verification):
        raise ValueError("each repository needs one application cost and one verification cost")
    return add_known([setup, rule, dev_verification, *application, *verification])


def cumulative(fixed: Optional[float], marginal: Sequence[Optional[float]]) -> list:
    """Cumulative cost after 1..n repositories; None from the first unknown on."""
    out, total = [], fixed
    for value in marginal:
        total = None if total is None or value is None else total + value
        out.append(total)
    return out


def exact_mean(costs: Iterable[Optional[float]]) -> Optional[Fraction]:
    costs = list(costs)
    total = exact_sum(costs)
    return None if total is None or not costs else total / len(costs)


def break_even(rule: Optional[float], direct: Optional[float], application: Optional[float],
               n_observed: int = 0) -> dict:
    """Crossing of the simple cost lines, from ``R``, mean ``L`` and mean ``D``.

    Pass means from ``exact_mean``: a mean rounded to a float can move an
    integer crossing by one.

    ``first_cheaper_n`` is ``floor(R / (L - D)) + 1``. It is labelled a
    projection unless it lies within the observed number of repositories.
    """
    shown = [None if v is None else float(v) for v in (rule, direct, application)]
    out = {"R": shown[0], "L": shown[1], "D": shown[2], "n_observed": n_observed, "equal_at_n": None,
           "first_cheaper_n": None, "label": None}
    if rule is None or direct is None or application is None:
        return {**out, "status": UNAVAILABLE}
    if min(rule, direct, application) < 0:
        raise ValueError("costs must not be negative")
    r, margin = Fraction(str(rule)), Fraction(str(direct)) - Fraction(str(application))
    if margin <= 0:
        return {**out, "status": "no_crossover"}  # L <= D: reuse never becomes cheaper
    first = math.floor(r / margin) + 1
    return {**out, "status": "crosses", "equal_at_n": float(r / margin), "first_cheaper_n": first,
            "label": "within observed range" if first <= n_observed else "projection"}


def sorted_arms(records: Iterable[Mapping]) -> list:
    present = {r["arm"] for r in records}
    return [a for a in ARMS if a in present]
