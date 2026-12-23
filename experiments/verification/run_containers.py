#!/usr/bin/env python3
"""Run the development repositories' own tests in containers (M4 evidence).

Each repository goes through `reproduce` with these patches:

- rule:      what the unchanged manual rule produced (the `diff` in ../reuse/results.json; not for pyapns2);
- wide:      what the unchanged wide rule produced (../reuse/results_wide.json);
- reference: benchmarks/pyjwt-1-to-2/reference_patches/, the rule's patch completed by hand,
             or upstream's own change for pyapns2.

Repository code runs only inside the harness's containers. Needs Docker and a
directory with one clone per repo_id:

    .venv/bin/python experiments/verification/run_containers.py --source-root DIR --artifact-dir DIR
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from molt.verification import DockerBackend, GitSource, Verifier  # noqa: E402
from molt.verification.runner import reproduce  # noqa: E402

BENCH = ROOT / "benchmarks" / "pyjwt-1-to-2"
REUSE = ROOT / "experiments" / "reuse"
RESULTS = Path(__file__).resolve().parent / "results.json"
STAGES = ("old_baseline", "unmodified_target", "patched_target")
ERROR_LINE = re.compile(r"^E\s+([\w.]+(?:Error|Exception|Signature)\w*: .*)$")


def rule_patches(results: str) -> dict:
    return {r["repo_id"]: r["diff"] for r in json.loads((REUSE / results).read_text())["repositories"]}


def error_lines(record: dict) -> dict:
    """Exception lines from the full pytest log, most frequent first."""
    found: Counter = Counter()
    for stage in record["stages"]:
        for artifact in stage["detail"].get("artifacts") or []:
            if stage["name"] == "tests" and artifact["path"].endswith("tests.stdout.txt"):
                for line in Path(artifact["path"]).read_text(errors="replace").splitlines():
                    if match := ERROR_LINE.match(line):
                        found[match.group(1)[:160]] += 1
    return dict(found.most_common(4))


def summarize(record: dict) -> dict:
    tests = next(s["detail"] for s in record["stages"] if s["name"] == "tests")
    counts = tests.get("counts") or {}
    return {
        "status": record["status"],
        "patch_sha256": record["patch_sha256"],
        "image": record["image"],
        "collected": counts.get("collected"),
        "passed": counts.get("passed"),
        "failed": (counts.get("failed") or 0) + (counts.get("errors") or 0),
        "failed_tests": sorted(tests.get("failed_tests") or []),
        "error_lines": error_lines(record),
    }


def run(job) -> dict:
    repo_id, kind, patch, args = job
    manifest = json.loads((BENCH / "manifests" / f"{repo_id}.json").read_text())
    verifier = Verifier(DockerBackend(), GitSource(args.source_root), artifact_dir=args.artifact_dir / f"{repo_id}-{kind}")
    result = reproduce(verifier, manifest, patch, repeats=2)
    first = result["rounds"][0]
    return {
        "repo_id": repo_id, "commit_sha": manifest["commit_sha"], "patch": kind,
        "dependency": manifest["dependency"], "python": manifest["python"], "rounds": result["repeats"],
        "reproduced": result["reproduced"], "checks": result["checks"],
        "stages": {name: summarize(first[name]) for name in STAGES if first.get(name)},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--artifact-dir", type=Path, required=True, help="full logs go here; keep it outside the repository")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--repo", action="append", help="run only this repo_id and keep the other recorded runs")
    args = parser.parse_args()
    if args.artifact_dir.resolve().is_relative_to(ROOT):
        parser.error("--artifact-dir must be outside this repository")
    jobs = []
    bounded, wide = rule_patches("results.json"), rule_patches("results_wide.json")
    if unknown := set(args.repo or ()) - set(wide):
        parser.error(f"unknown --repo {sorted(unknown)}")
    chosen = args.repo or sorted(wide)
    for repo_id in chosen:
        reference = (BENCH / "reference_patches" / f"{repo_id}.patch").read_bytes().decode()
        jobs += [(repo_id, "rule", bounded[repo_id], args)] if repo_id in bounded else []
        jobs += [(repo_id, "wide", wide[repo_id], args), (repo_id, "reference", reference, args)]
    with ThreadPoolExecutor(args.workers) as pool:
        runs = list(pool.map(run, jobs))
    kept = [r for r in json.loads(RESULTS.read_text())["runs"] if r["repo_id"] not in chosen] if args.repo else []
    runs = sorted(kept + runs, key=lambda r: r["repo_id"])
    RESULTS.write_text(json.dumps({"schema": "molt.container_evidence.v1", "migration_id": "pyjwt-1-to-2", "runs": runs}, indent=2) + "\n")
    for r in runs:
        print(r["repo_id"], r["patch"], "reproduced" if r["reproduced"] else "NOT reproduced",
              *(f"{k}={v['passed']}/{v['collected']}" for k, v in r["stages"].items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
