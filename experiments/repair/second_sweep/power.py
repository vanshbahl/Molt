#!/usr/bin/env python3
"""How often would a repair sweep select more than one proposal? A toy simulation with ASSUMED inputs.

It uses the registered selection rule (molt.repair.sweep.select_budget). The inputs are guesses, not measurements:
a first rule is incomplete with probability q; it then has one defect, which breaks one repository and each other
one with probability 0.4; each further proposal repairs it with probability 0.8.

    python3 experiments/repair/second_sweep/power.py      # rewrites power.json
"""
import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "src"))
from molt.repair.sweep import select_budget, tolerance  # noqa: E402

BUDGETS, SPREAD, REPAIR, SWEEPS = (1, 2, 3, 5), 0.4, 0.8, 5000


def sweep(rng, q, replicates, repos, passable):
    """One simulated sweep. Only the first `passable` repositories can pass at all."""
    successes = dict.fromkeys(BUDGETS, 0)
    for _ in range(replicates):
        broken = {rng.randrange(repos)} | {i for i in range(repos) if rng.random() < SPREAD} if rng.random() < q else set()
        for proposal in range(1, 6):
            if proposal > 1 and rng.random() < REPAIR:
                broken = set()
            if proposal in BUDGETS:
                successes[proposal] += sum(i not in broken for i in range(passable))
    return select_budget(successes, dict.fromkeys(BUDGETS, True), replicates * repos)


def main():
    rng = random.Random(20260924)
    rows = []
    # (repositories, of which can pass, replicates); the last two were added at 0.17.0: section 16 may give only 3.
    cases = [(4, passable, replicates) for replicates in (2, 3, 5) for passable in (4, 3)] + [(3, 3, 2), (3, 3, 5)]
    for repos, passable, replicates in cases:
        for q in (0.1, 0.25, 0.5, 0.75):
            more = sum(sweep(rng, q, replicates, repos, passable) > 1 for _ in range(SWEEPS)) / SWEEPS
            rows.append({"repositories": repos, "replicates": replicates, "max_calls": 5 * replicates,
                         "tolerance": tolerance(repos * replicates), "repositories_that_can_pass": passable,
                         "p_first_rule_incomplete": q, "p_selects_more_than_one_proposal": round(more, 2)})
    out = {"note": "Simulation with assumed inputs (see power.py). Not a measurement.", "sweeps_per_row": SWEEPS, "rows": rows,
           "smallest_one_sided_sign_test_p": {str(n): 0.5 ** n for n in (2, 3, 5)}}
    (HERE / "power.json").write_text(json.dumps(out, indent=2) + "\n")
    for r in rows:
        print(*r.values())


if __name__ == "__main__":
    main()
