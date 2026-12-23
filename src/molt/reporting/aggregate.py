"""Turn raw run records into one report document.

``build_report`` is a pure function of its inputs: no clock, no environment
and no unordered iteration, so a rerun is byte-identical. ``reconcile``
recounts the summary directly from the raw records.

Cost inputs that are not per-run (rule generation, setup, development
verification) come from a ledger, one JSON object per line:

    {"schema": "molt.cost_ledger.v1", "migration_id", "arm", "replicate",
     "component": "setup"|"rule"|"dev_verification", "amount_usd": number|null,
     "basis": "measured"|"projection"|"operator_assertion", "note"}

``replicate`` is null for an amount shared by all replicates.
"""

from __future__ import annotations

from typing import Mapping, Optional, Sequence

from ..benchmark import metrics
from ..benchmark.records import (
    ARM_NAMES,
    INFRASTRUCTURE_ERROR,
    NOT_AVAILABLE,
    SUCCESS,
    add_known,
    check_run_records,
    sha256_json,
)

REPORT_SCHEMA = "molt.report.v1"
LEDGER_SCHEMA = "molt.cost_ledger.v1"
COMPONENTS = ("setup", "rule", "dev_verification")
BASES = ("measured", "projection", "operator_assertion")
MODEL_ARMS, RULE_ARMS = ("A", "B"), ("C", "D")


class ReportError(ValueError):
    pass


def check_ledger(ledger: Sequence[Mapping]) -> list:
    seen = set()
    for i, e in enumerate(ledger):
        amount = e.get("amount_usd")
        if e.get("schema") != LEDGER_SCHEMA or e.get("component") not in COMPONENTS or e.get("basis") not in BASES:
            raise ReportError(f"ledger entry {i}: wrong schema, component or basis")
        if e.get("arm") not in ARM_NAMES or not e.get("migration_id") or "replicate" not in e:
            raise ReportError(f"ledger entry {i}: migration_id, arm and replicate are required")
        if amount is not None and (not isinstance(amount, (int, float)) or isinstance(amount, bool) or amount < 0):
            raise ReportError(f"ledger entry {i}: amount_usd must be null or a non-negative number")
        key = (e["migration_id"], e["arm"], e["replicate"], e["component"])
        if key in seen:
            raise ReportError(f"ledger entry {i}: duplicate {key}")
        seen.add(key)
    return list(ledger)


def _ledger_amount(ledger, migration_id, arm, replicate, component) -> tuple:
    """``(amount, basis)``. A shared entry applies to every replicate."""
    found = [e for e in ledger if (e["migration_id"], e["arm"], e["component"]) == (migration_id, arm, component)
             and e["replicate"] in (None, replicate)]
    if not found:
        return None, None
    bases = {e["basis"] for e in found}
    basis = "projection" if "projection" in bases else "operator_assertion" if "operator_assertion" in bases else "measured"
    return add_known(e["amount_usd"] for e in found), basis


def is_synthetic(record: Mapping) -> bool:
    return record["provenance"].get("synthetic") is True


def _compute_cost(seconds: Optional[float], price: Optional[Mapping]) -> Optional[float]:
    return None if seconds is None or price is None else seconds / 3600 * price["usd_per_hour"]


def _seconds(record: Mapping, name: str, did_not_run: bool) -> Optional[float]:
    """Recorded seconds; zero only when the step is known not to have run."""
    value = record["runtime_s"][name]
    if value is None and did_not_run and record["terminal_status"] != INFRASTRUCTURE_ERROR:
        return 0.0
    return value


def cost_label(basis: str, amount: Optional[float]) -> str:
    """Display label of a cost: whether it was measured, asserted, projected or never reported."""
    if amount is None:
        return "unavailable"
    text = basis.lower()
    if "projection" in text or "estimate" in text:
        return "projected"
    if "operator_assertion" in text:
        return "operator assertion"
    return "measured"


def _combine_labels(labels) -> str:
    labels = set(labels)
    for name in ("unavailable", "synthetic", "projected", "operator assertion"):
        if name in labels:
            return name
    return "measured"


def _economics(records, ledger, migration_id, arm, replicate, compute_price) -> dict:
    """Costs for one arm and replicate, in the recorded run order."""
    fixed, bases = {}, {}
    for component in COMPONENTS:
        fixed[component], bases[component] = _ledger_amount(ledger, migration_id, arm, replicate, component)
    rule = fixed["rule"] if arm in RULE_ARMS else 0.0
    llm = [r["cost_usd"] for r in records]
    mean = metrics.exact_mean(llm)
    successes = sum(r["terminal_status"] == SUCCESS for r in records)
    labels = [cost_label(r["cost_basis"], r["cost_usd"]) for r in records]
    if any(map(is_synthetic, records)):
        labels.append("synthetic")
    if arm in RULE_ARMS:
        labels.append("unavailable" if rule is None else
                      {"projection": "projected", "operator_assertion": "operator assertion"}.get(bases["rule"], "measured"))
    verification = [_compute_cost(_seconds(r, "verification", r["verification"] is None and not r["infrastructure_retries"]), compute_price)
                    for r in records]
    application = [_compute_cost(_seconds(r, "application", r["terminal_status"] == "invalid_rule"), compute_price)
                   for r in records]
    if arm in RULE_ARMS:
        full = metrics.molt_cost_full(fixed["setup"], rule, fixed["dev_verification"],
                                      [add_known(p) for p in zip(llm, application)], verification)
    else:
        # A direct arm's own test runs are tool compute and belong to V_direct.
        if arm in MODEL_ARMS:
            tools = [_compute_cost(r["provenance"].get("test_run_seconds"), compute_price) for r in records]
            verification = [add_known(p) for p in zip(verification, tools)]
        else:
            verification = [add_known(p) for p in zip(verification, application)]
        full = metrics.direct_cost_full(fixed["setup"], llm, verification)
    spend_by_status = {}
    for r in records:
        spend_by_status.setdefault(r["terminal_status"], []).append(r["cost_usd"])
    return {
        "n": len(records), "successes": successes, "rule_cost": rule if arm in RULE_ARMS else None,
        "llm_only": metrics.cost_per_verified_success([rule, *llm], successes), "llm_only_label": _combine_labels(labels),
        "full": metrics.cost_per_verified_success([full], successes),
        "full_label": "unavailable" if full is None else "synthetic" if "synthetic" in labels else "projected",  # compute is priced by a declared rate
        "mean_marginal": None if mean is None else float(mean),
        "cumulative_llm": metrics.cumulative(rule, llm),
        "spend_by_status": {s: add_known(v) for s, v in sorted(spend_by_status.items())},
    }


def _group(records, ledger, migration_id, arm, partition, compute_price) -> dict:
    evaluated = [r for r in records if r["terminal_status"] != NOT_AVAILABLE]
    out = {
        "migration_id": migration_id, "arm": arm, "arm_name": ARM_NAMES[arm], "partition": partition,
        "runs": len(records), "available": bool(evaluated), "status_counts": metrics.status_counts(records),
        "success": metrics.success_by_replicate(evaluated), "stages": metrics.stage_breakdown(evaluated),
        "usage": metrics.usage_summary(evaluated), "runtime_s": metrics.runtime_summary(evaluated),
        "sites": metrics.site_summary(evaluated),
        "infrastructure_retries": sum(r["infrastructure_retries"] for r in records),
        "economics": {}, "not_available_reasons": sorted({
            str(r["provenance"].get("reason") or "no reason recorded") for r in records if r["terminal_status"] == NOT_AVAILABLE}),
    }
    for rep in sorted({r["replicate"] for r in evaluated}):
        subset = metrics.select(evaluated, replicate=rep)
        out["economics"][str(rep)] = _economics(subset, ledger, migration_id, arm, rep, compute_price)
    return out


def _break_evens(groups, records) -> list:
    def mean_cost(group, replicate):  # exact, unlike the rounded mean that is displayed
        rows = metrics.select(records, migration_id=group["migration_id"], partition=group["partition"], arm=group["arm"], replicate=replicate)
        return metrics.exact_mean(r["cost_usd"] for r in rows if r["terminal_status"] != NOT_AVAILABLE)

    out = []
    index = {(g["migration_id"], g["partition"], g["arm"]): g for g in groups}
    for (mid, partition, arm), g in sorted(index.items()):
        if arm not in RULE_ARMS:
            continue
        for direct in MODEL_ARMS:
            other = index.get((mid, partition, direct))
            if other is None:
                continue
            for rep, econ in g["economics"].items():
                match = other["economics"].get(rep)
                if match is None:
                    continue
                out.append({"migration_id": mid, "partition": partition, "molt_arm": arm, "direct_arm": direct, "replicate": int(rep),
                            "input_label": _combine_labels([econ["llm_only_label"], match["llm_only_label"]]),
                            **metrics.break_even(econ["rule_cost"], mean_cost(other, int(rep)), mean_cost(g, int(rep)),
                                                 min(econ["n"], match["n"]))})
    return out


def build_report(records: Sequence[Mapping], *, ledger: Sequence[Mapping] = (), header: Optional[Mapping] = None,
                 audit: Optional[Mapping] = None, migration_info: Optional[Mapping] = None,
                 compute_price: Optional[Mapping] = None, study_scope: Optional[str] = None,
                 seed: int = metrics.BOOTSTRAP_SEED, iterations: int = metrics.BOOTSTRAP_ITERATIONS) -> dict:
    """Aggregate records.

    ``header`` is the runner's ``run_header.json``; with it, assigned runs that
    have no record are listed. ``migration_info`` maps a migration to its
    ``tier`` and ``exposure``. ``compute_price`` is ``{"usd_per_hour", "basis"}``.
    """
    records = check_run_records(records)
    ledger = check_ledger(ledger)
    if compute_price is not None and (not compute_price.get("basis") or compute_price.get("usd_per_hour", -1) < 0):
        raise ReportError("compute_price needs a non-negative usd_per_hour and a basis")
    keys = sorted({(r["migration_id"], r["partition"], r["arm"]) for r in records})
    groups = [_group(metrics.select(records, migration_id=m, partition=p, arm=a), ledger, m, a, p, compute_price)
              for m, p, a in keys]
    comparisons, repairs = [], []
    for mid, partition in sorted({(m, p) for m, p, _ in keys}):
        by_arm = {a: metrics.select(records, migration_id=mid, partition=partition, arm=a) for a in ARM_NAMES}
        for x, y in metrics.COMPARISONS:
            if by_arm[x] and by_arm[y]:
                comparisons.append({"migration_id": mid, "partition": partition, "first": x, "second": y,
                                    **metrics.paired_bootstrap(by_arm[x], by_arm[y], seed=seed, iterations=iterations)})
        if by_arm["C"] and by_arm["D"]:
            repairs.append({"migration_id": mid, "partition": partition, **metrics.repair_effect(by_arm["C"], by_arm["D"])})
    macro = []
    for partition, arm in sorted({(p, a) for _, p, a in keys}):
        rates = {g["migration_id"]: g["success"]["mean_rate"] for g in groups if (g["partition"], g["arm"]) == (partition, arm)}
        macro.append({"partition": partition, "arm": arm, "migrations": sum(r is not None for r in rates.values()),
                      "macro_rate": metrics.macro_average(rates.values())})
    info = migration_info or {}
    tiers = []
    for tier in sorted({str(v.get("tier")) for v in info.values()}):
        members = {m for m, v in info.items() if str(v.get("tier")) == tier}
        for partition, arm in sorted({(p, a) for m, p, a in keys if m in members}):
            tiers.append({"tier": tier, "partition": partition, "arm": arm, "macro_rate": metrics.macro_average(
                g["success"]["mean_rate"] for g in groups
                if g["migration_id"] in members and (g["partition"], g["arm"]) == (partition, arm))})
    assigned = [a["run_id"] for a in header["assignments"]] if header else None
    done = {r["run_id"] for r in records}
    if assigned is not None and done - set(assigned):
        raise ReportError(f"records outside the run plan: {sorted(done - set(assigned))}")
    synthetic = sum(is_synthetic(r) for r in records)
    return {
        "schema": REPORT_SCHEMA,
        "data_label": "empty" if not records else "measured" if not synthetic else "synthetic" if synthetic == len(records) else "mixed",
        "study_scope": study_scope,
        "inputs": {"runs": len(records), "runs_sha256": sha256_json(records), "ledger_entries": len(ledger),
                   "ledger_sha256": sha256_json(ledger), "header_sha256": sha256_json(header) if header else None,
                   "compute_price": dict(compute_price) if compute_price else None},
        "bootstrap": {"seed": seed, "iterations": iterations},
        "completeness": {"assigned": len(assigned) if assigned is not None else None, "recorded": len(records),
                         "missing": sorted(set(assigned) - done) if assigned is not None else None},
        "groups": groups, "comparisons": comparisons, "repair_effects": repairs, "break_even": _break_evens(groups, records),
        "macro": macro, "tiers": tiers, "migration_info": info, "audit": dict(audit) if audit else None,
        "runs": [{k: r[k] for k in ("run_id", "migration_id", "repo_id", "family_id", "partition", "arm", "replicate",
                                    "terminal_status", "cost_usd", "cost_basis", "patch_sha256", "rule_sha256",
                                    "infrastructure_retries")} | {"record_sha256": sha256_json(r)}
                 for r in sorted(records, key=lambda r: r["run_id"])],
    }


def reconcile(report: Mapping, records: Sequence[Mapping]) -> list:
    """Recount every headline figure from the raw records. Empty means it matches."""
    out = []
    if report["inputs"]["runs_sha256"] != sha256_json(list(records)):
        out.append("the report was built from different records")
    if [(r["run_id"], r["record_sha256"]) for r in report["runs"]] != sorted((r["run_id"], sha256_json(r)) for r in records):
        out.append("the run list does not match the records")
    seen = 0
    for g in report["groups"]:
        rows = [r for r in records if (r["migration_id"], r["partition"], r["arm"]) == (g["migration_id"], g["partition"], g["arm"])]
        name = f"{g['migration_id']}/{g['partition']}/{g['arm']}"
        seen += len(rows)
        if g["runs"] != len(rows) or sum(g["status_counts"].values()) != len(rows):
            out.append(f"{name}: run counts do not match")
        rows = [r for r in rows if r["terminal_status"] != NOT_AVAILABLE]
        for rep, s in g["success"]["replicates"].items():
            mine = [r for r in rows if r["replicate"] == int(rep)]
            wins = [r for r in mine if r["terminal_status"] == SUCCESS and r["verification"]["status"] == "success"]
            infra = [r for r in mine if r["terminal_status"] == INFRASTRUCTURE_ERROR]
            if (s["successes"], s["n"], s["infrastructure_errors"]) != (len(wins), len(mine), len(infra)):
                out.append(f"{name} replicate {rep}: success counts do not match")
        if sum(s["n"] for s in g["success"]["replicates"].values()) != len(rows):
            out.append(f"{name}: replicate denominators do not add up")
        for stage, c in g["stages"].items():
            if sum(c[k] for k in ("ran", "not_run", "not_applicable", "no_verification")) != len(rows):
                out.append(f"{name}: stage {stage} does not add up")
        for rep, e in g["economics"].items():
            costs = [r["cost_usd"] for r in rows if r["replicate"] == int(rep)]
            fixed = [e["rule_cost"]] if g["arm"] in RULE_ARMS else [0.0]
            if e["llm_only"]["spend"]["total"] != add_known(fixed + costs):
                out.append(f"{name} replicate {rep}: spend does not match")
    if seen != len(records):
        out.append("some records belong to no group")
    return out
