"""Repair-budget selection, protocol section 5 rule 2.

``S(b)`` is the number of verified development successes of the rule selected
at budget ``b``, summed over repositories and generation replicates. The
selected budget is the smallest ``b`` in {1, 2, 3, 5} with

    S(b) >= max S - max(1, ceil(0.10 * N_dev_runs))

at which every required safety fixture passes. Requests per success are
reported next to it and do not affect the choice.
"""

from __future__ import annotations

from typing import Iterable

from ..inference.client import LIVE
from ..inference.evidence import require_development
from .controller import SWEEP_BUDGETS, TRAJECTORY_SCHEMA

SWEEP_SCHEMA = "molt.repair_sweep.v1"


class SweepError(ValueError):
    """The trajectories cannot be compared, so no budget is selected."""


def tolerance(n_dev_runs: int) -> int:
    """max(1, ceil(0.10 * n)) in integer arithmetic (0.1 * 70 is above 7 in floats)."""
    return max(1, (n_dev_runs + 9) // 10)


def select_budget(successes: dict, safety: dict, n_dev_runs: int):
    """Apply the registered rule to ``{budget: S(b)}`` and ``{budget: bool}``. None if no budget qualifies."""
    if set(successes) != set(SWEEP_BUDGETS) or set(safety) != set(SWEEP_BUDGETS):
        raise SweepError(f"every registered budget {SWEEP_BUDGETS} needs a value")
    threshold = max(successes.values()) - tolerance(n_dev_runs)
    return next((b for b in SWEEP_BUDGETS if successes[b] >= threshold and safety[b] is True), None)


def _check(trajectories: list) -> None:
    if not trajectories:
        raise SweepError("no trajectories")
    first = trajectories[0]

    def comparable(t: dict) -> dict:
        return {"migration": t["migration_id"], "development set": t["development_set"],
                "safety fixtures": t["safety_fixtures"], "configuration": t["config"],
                "evidence": t["evidence_packet"]["hashes"], "verifier": t["verifier"],
                "response source": t["response_sources"], "engine version": t.get("engine_version"),
                "model, generation parameters or prompts": t.get("generation")}

    for t in trajectories:
        if t.get("schema") != TRAJECTORY_SCHEMA:
            raise SweepError(f"expected {TRAJECTORY_SCHEMA!r}, got {t.get('schema')!r}")
        require_development(t, f"trajectory {t.get('run_id')!r}")
        generation = t.get("generation") or {}
        if LIVE in t["response_sources"] and not (generation.get("model_requested") and generation.get("generation_config")):
            raise SweepError(f"trajectory {t['run_id']} does not record which model and generation parameters it used")
        reference = comparable(first)
        different = [k for k, v in comparable(t).items() if v != reference[k]]
        if different:
            raise SweepError(f"trajectory {t['run_id']} differs from {first['run_id']} in: {', '.join(different)}")
        missing = [b for b in SWEEP_BUDGETS if not t["prefixes"].get(str(b), {}).get("complete")]
        if missing:
            raise SweepError(f"trajectory {t['run_id']} has no complete result for budgets {missing} "
                             f"(stopped: {t['stop_reason']})")
    for key in ("replicate", "run_id"):
        values = [t[key] for t in trajectories]
        if len(set(values)) != len(values):
            raise SweepError(f"trajectories must be independent replicates; {key} values repeat")


def _paired(trajectories: list, budget: int) -> dict:
    """Repositories gained and lost against the same replicate's unrepaired initial proposal (Arm C)."""
    out = {"helped": [], "harmed": [], "unchanged": 0}
    for t in trajectories:
        evaluation = t["candidates"][0]["evaluation"]
        initial = {r["repo_id"] for r in (evaluation or {}).get("repositories", []) if r["verified_success"]}
        repaired = set(t["prefixes"][str(budget)]["successful_repo_ids"])
        for repo in (r["repo_id"] for r in t["development_set"]):
            if (repo in initial) == (repo in repaired):
                out["unchanged"] += 1
            else:
                out["helped" if repo in repaired else "harmed"].append({"replicate": t["replicate"], "repo_id": repo})
    return out


def run_sweep(trajectories: Iterable[dict]) -> dict:
    """Evaluate the registered rule over complete development trajectories (one per replicate)."""
    trajectories = sorted(trajectories, key=lambda t: t.get("replicate", 0))
    _check(trajectories)
    n_repos = len(trajectories[0]["development_set"])
    n_runs = n_repos * len(trajectories)

    rows, previous = [], None
    for b in SWEEP_BUDGETS:
        prefixes = [(t["replicate"], t["prefixes"][str(b)]) for t in trajectories]
        successes = sum(p["verified_successes"] for _, p in prefixes)
        requests = sum(p["requests"] for _, p in prefixes)
        # A replicate with no eligible rule ran no fixtures for a selected rule. Not run is not a pass.
        blocking = [r for r, p in prefixes if p["required_fixtures"] != "pass"]
        rows.append({
            "budget": b, "verified_successes": successes, "requests": requests,
            "api_requests": sum(p.get("api_requests", p["requests"]) for _, p in prefixes),
            "excused_abstentions": sum(p["excused_abstentions"] for _, p in prefixes),
            "requests_per_success": round(requests / successes, 4) if successes else None,
            "marginal_successes": None if previous is None else successes - previous,
            "required_fixtures_pass": not blocking, "replicates_without_safe_rule": blocking,
            "paired_vs_initial": _paired(trajectories, b),
        })
        previous = successes

    by_budget = {r["budget"]: r["verified_successes"] for r in rows}
    selected = select_budget(by_budget, {r["budget"]: r["required_fixtures_pass"] for r in rows}, n_runs)
    best = max(by_budget.values())
    live = trajectories[0]["response_sources"] == [LIVE]
    versions = sorted({v for t in trajectories for v in t.get("model_versions", [])})
    notes = []
    if len(versions) > 1:
        notes.append(f"the provider reported more than one model version for the requested model: {', '.join(versions)}")
    if not live:
        notes.append("synthetic: at least one response was replayed or fake; this cannot select the V1 cap")
    if best == 0:
        notes.append("no budget produced a verified success; the rule then selects on tolerance alone")
    elif selected is not None and by_budget[selected] == 0:
        notes.append("the selected budget has zero verified successes: the tolerance covers the whole gain")
    if selected is None:
        notes.append("no budget satisfies the rule; protocol section 5 requires a dated amendment")
    return {
        "schema": SWEEP_SCHEMA, "migration_id": trajectories[0]["migration_id"], "partition": "development",
        "rule": "smallest b in {1,2,3,5} with S(b) >= max S - max(1, ceil(0.10*N_dev_runs)) and all required safety "
                "fixtures passing (protocol.md section 5)",
        "run_ids": [t["run_id"] for t in trajectories], "replicates": len(trajectories),
        "development_repositories": n_repos, "n_dev_runs": n_runs, "max_successes": best,
        "tolerance": tolerance(n_runs), "threshold": best - tolerance(n_runs), "budgets": rows,
        "selected_budget": selected, "responses_live": live, "response_sources": trajectories[0]["response_sources"],
        "generation": trajectories[0].get("generation"), "model_versions": versions,
        "verifier": trajectories[0]["verifier"], "notes": notes,
    }
