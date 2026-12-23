#!/usr/bin/env python3
"""Apply one unchanged manual rule to the pinned development repositories (M2).

--scope bounded (default) is the registered PyJWT task; --scope wide is rule_wide.json (protocol §22).

Static evidence only: each repository is cloned at its pinned commit, parsed and
rewritten in memory. No repository code, test suite or setup script is executed,
and the checkouts are never modified. Engine decisions are compared with the
hand labels in benchmarks/pyjwt-1-to-2/site_labels.json, and a separate
plain-text inventory guards against sites that both the labels and the engine
missed.

    .venv/bin/python experiments/reuse/run_reuse.py --cache DIR          # write results.json (wide: results_wide.json)
    .venv/bin/python experiments/reuse/run_reuse.py --cache DIR --check  # fail if results drift

--cache holds the clones and must be outside this repository.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from molt.engine import apply_rule  # noqa: E402
from molt.parser import discover_python_files  # noqa: E402

BENCH = ROOT / "benchmarks" / "pyjwt-1-to-2"
RULES = ROOT / "migrations" / "pyjwt-1-to-2"
HERE = Path(__file__).resolve().parent
SCOPES = {  # rule, labels, results
    "bounded": (RULES / "rule.json", BENCH / "site_labels.json", HERE / "results.json"),
    "wide": (RULES / "rule_wide.json", BENCH / "site_labels_wide.json", HERE / "results_wide.json"),
}
OLD_API = re.compile(r"\b(?:ExpiredSignature|InvalidAudience|InvalidIssuer)\b|\bverify_expiration\s*=")


PYJWT_CALL = re.compile(r"\bjwt\.(?:decode|encode)\(|\bjwt_decode\(")  # the wide rule: every call must be accounted for


def git(*args, cwd=None) -> str:
    cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "advice.detachedHead=false", *args]
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True, timeout=120).stdout.strip()


def checkout(manifest: dict, cache: Path) -> Path:
    """Shallow-fetch exactly the pinned commit; reuse a cached checkout."""
    dest = cache / manifest["repo_id"]
    sha = manifest["commit_sha"]
    if not dest.exists():
        git("init", "-q", str(dest))
        git("fetch", "-q", "--depth", "1", manifest["url"], sha, cwd=dest)
        git("checkout", "-q", "FETCH_HEAD", cwd=dest)
    if git("rev-parse", "HEAD", cwd=dest) != sha or git("status", "--porcelain", cwd=dest):
        raise SystemExit(f"{dest} is not a clean checkout of {sha}; remove it and re-run")
    return dest


def text_inventory(repo: Path) -> dict:
    """{file: count} of old-API spellings in the files the engine may edit."""
    counts = {}
    for rel in discover_python_files(repo):
        n = len(OLD_API.findall((repo / rel).read_text(encoding="utf-8", errors="replace")))
        if n:
            counts[rel] = n
    return counts


def unlabelled_calls(repo: Path, labels: dict) -> list:
    """Non-test lines that call PyJWT and have neither a label nor a reason to be left alone."""
    known = {(s["file"], s["line"]) for key in ("in_scope", "human_decision", "unaffected_calls") for s in labels.get(key, ())}
    return [f"{rel}:{n}" for rel in discover_python_files(repo) if not rel.startswith("tests/") and "/tests/" not in rel
            for n, line in enumerate((repo / rel).read_text(encoding="utf-8", errors="replace").splitlines(), 1)
            if PYJWT_CALL.search(line) and not line.lstrip().startswith("def ") and (rel, n) not in known]


def evaluate(manifest: dict, labels: dict, cache: Path, rule: Path) -> dict:
    repo = checkout(manifest, cache)
    first = apply_rule(rule, repo, repo_label=manifest["repo_id"]).to_dict()
    again = apply_rule(rule, repo, repo_label=manifest["repo_id"]).to_dict()
    with tempfile.TemporaryDirectory(prefix="molt-reuse-") as tmp:
        copy = Path(tmp) / "repo"
        shutil.copytree(repo, copy, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        if first["diff"]:
            subprocess.run(["git", "apply", "-"], cwd=copy, input=first["diff"].encode("utf-8", "surrogateescape"), check=True)
        second = apply_rule(rule, copy, repo_label=manifest["repo_id"]).to_dict()
        left_over = text_inventory(copy)

    expected = {(s["file"], s["line"]): s["expected"] for s in labels["in_scope"] + labels["human_decision"]}
    actual = {(s["file"], s["line"]): s["decision"] for s in first["sites"]}
    required = [(s["file"], s["line"]) for s in labels["in_scope"]]
    extra = {"unlabelled_calls": unlabelled_calls(repo, labels)} if "unaffected_calls" in labels else {}
    return {
        **extra,
        "repo_id": manifest["repo_id"], "family_id": manifest["family_id"], "url": manifest["url"],
        "commit_sha": manifest["commit_sha"], "rule_sha256": first["rule"]["sha256"],
        "engine_status": first["status"], "engine_reason": first["reason"], "summary": first["summary"],
        "files_scanned": first["repo"]["files_scanned"], "file_issues": first["file_issues"],
        "required_sites": len(required),
        "required_sites_changed": sum(actual.get(k) == "changed" for k in required),
        "declared_abstentions": sum(d == "abstained" for d in actual.values()),
        "label_mismatches": [f"{f}:{n} expected {expected.get((f, n))}, engine {actual.get((f, n))}"
                             for f, n in sorted(set(expected) | set(actual)) if expected.get((f, n)) != actual.get((f, n))],
        "old_api_text_before": text_inventory(repo), "old_api_text_after": left_over,
        "deterministic": first == again,
        "second_pass_changed": second["summary"]["changed"],
        "out_of_scope_breaks": len(labels["out_of_scope_breaks"]),
        "test_suite": "not_run",
        "sites": [{k: s[k] for k in ("op_id", "file", "line", "decision")} for s in first["sites"]],
        "diff": first["diff"],
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cache", required=True, type=Path)
    ap.add_argument("--check", action="store_true", help="compare with the committed results.json instead of writing it")
    ap.add_argument("--scope", choices=sorted(SCOPES), default="bounded")
    args = ap.parse_args(argv)
    rule, label_file, results = SCOPES[args.scope]
    cache = args.cache.resolve()
    if cache.is_relative_to(ROOT):
        ap.error("--cache must be outside this repository")
    cache.mkdir(parents=True, exist_ok=True)
    labels = json.loads(label_file.read_text(encoding="utf-8"))["repositories"]
    manifests = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((BENCH / "manifests").glob("*.json"))]
    manifests = [m for m in manifests if m["repo_id"] in labels]  # pyapns2 belongs to the wide task only
    with ThreadPoolExecutor(2) as pool:
        repos = list(pool.map(lambda m: evaluate(m, labels[m["repo_id"]], cache, rule), manifests))
    out = {
        "schema": "molt.reuse_result.v1",
        "evidence": "static application only; no repository test suite was executed, so this does not show that any repository works on PyJWT 2.x",
        "totals": {"repositories": len(repos), "required_sites": sum(r["required_sites"] for r in repos),
                   "required_sites_changed": sum(r["required_sites_changed"] for r in repos),
                   "declared_abstentions": sum(r["declared_abstentions"] for r in repos),
                   "label_mismatches": sum(len(r["label_mismatches"]) for r in repos)},
        "repositories": repos,
    }
    text = json.dumps(out, indent=2, sort_keys=True) + "\n"
    for r in repos:
        print(f"{r['repo_id']}: required {r['required_sites_changed']}/{r['required_sites']} changed, {r['declared_abstentions']} abstained, "
              f"mismatches {len(r['label_mismatches'])}, old names left {sum(r['old_api_text_after'].values())}, "
              f"second pass changed {r['second_pass_changed']}, deterministic {r['deterministic']}")
    if args.check:
        same = results.read_text(encoding="utf-8") == text
        print(f"{results.name} is {'current' if same else 'STALE'}")
        return 0 if same else 1
    results.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
