"""Synthetic builders (not tests) shared by the benchmark, baseline and reporting tests.

Everything here is invented. Repository names start with ``synthetic-`` and
run records carry ``provenance.synthetic = true``.
"""

import json
from pathlib import Path

from molt.baselines.base import ArmResult, make_patch
from molt.benchmark.records import RUN_RECORD_SCHEMA, append_jsonl, sha256_text

MIGRATION = "synthetic-lib-1-to-2"
SHA = "a" * 40
STAGES = ("policy", "install", "version_check", "syntax", "tests", "probe")
SOURCE = "import lib\n\n\ndef f():\n    return lib.old()\n"
FIXED = SOURCE.replace("old", "new")


def manifest(repo_id="synthetic-r1", family_id=None, partition="development", migration_id=MIGRATION, **changes):
    out = {
        "schema": "molt.repo_manifest.v1", "repo_id": repo_id, "migration_id": migration_id,
        "family_id": family_id or f"fam-{repo_id}", "partition": partition, "url": f"https://example.test/{migration_id}/{repo_id}",
        "commit_sha": SHA, "license": "MIT", "python": "3.9", "platform": "linux/arm64", "image": "python:3.9-slim-bookworm",
        "image_digest": None, "dependency": {"name": "Synthetic_Lib", "old_version": "1.0", "new_version": "2.0"},
        "requirements_old": ["synthetic-lib==1.0"], "requirements_new": ["synthetic-lib==2.0"], "setup_commands": [],
        "test_command": ["python", "-m", "pytest"], "probe_command": None, "expected_tests": None,
        "timeouts": {"install_s": 60, "test_s": 60}, "edit_allowlist": ["app/**/*.py"], "edit_denylist": [], "notes": "synthetic",
    }
    out.update(changes)
    return out


def verification(repo_id="synthetic-r1", status="success", environment="target", stages=None, **changes):
    results = {"policy": "pass", "install": "pass", "version_check": "pass", "syntax": "pass", "tests": "pass", "probe": "not_applicable"}
    failing = {"test_failure": "tests", "syntax_error": "syntax", "policy_violation": "policy", "install_failure": "install",
               "probe_failure": "probe", "collection_changed": "tests"}.get(status)
    if status == "timeout":
        results["tests"] = "timeout"
    if failing:
        results[failing] = "fail"
        for later in STAGES[STAGES.index(failing) + 1:]:
            results[later] = "not_run"
    results.update(stages or {})
    tests = {"baseline": "absent" if environment == "old" else "compared", "counts": {"collected": 1, "passed": 1}}
    out = {
        "schema": "molt.verification.v1", "repo_id": repo_id, "commit_sha": SHA, "environment": environment, "patch_sha256": None,
        "status": status, "installed": {"synthetic-lib": "1.0" if environment == "old" else "2.0"}, "image": "synthetic",
        "platform": "linux/arm64", "started_at": "2000-01-01T00:00:00+00:00", "duration_s": 1.0,
        "stages": [{"name": n, "status": s, "exit_code": None, "duration_s": None, "stdout_tail": "", "stderr_tail": "",
                    "detail": tests if n == "tests" and s != "not_run" else {}}
                   for n, s in results.items()],
    }
    out.update(changes)
    return out


def admission(repo_id, family_id=None, migration_id=MIGRATION, **changes):
    m = manifest(repo_id, family_id, None, migration_id)
    out = {
        "schema": "molt.admission.v1", "migration_id": migration_id, "repo_id": repo_id, "family_id": m["family_id"], "manifest": m,
        "evidence": {
            "old_baseline": [verification(repo_id, environment="old") for _ in range(3)],
            "target_failure": verification(repo_id, "test_failure"),
            "site_classes_present": ["rename"], "site_class_oracles": {"rename": ["tests/test_app.py"]},
            "failing_site_classes": ["rename"], "requires_secrets": False, "requires_services": False,
            "relevant_files": {"app/mod.py": sha256_text(repo_id)}, "derived_from": [],
        },
    }
    out.update(changes)
    return out


def write_dataset(directory, migrations=1, families=9, minutes=5, edit=lambda record: record):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    for k in range(migrations):
        mid = MIGRATION if migrations == 1 else f"{MIGRATION}-{k}"
        for i in range(1, families + 1):
            repo = f"synthetic-r{i}"
            append_jsonl(directory / "candidates.jsonl", {
                "schema": "molt.candidate.v1", "migration_id": mid, "repo_id": repo, "url": f"https://example.test/{mid}/{repo}",
                "discovery_query": "synthetic", "screened_on": "2000-01-01", "screening_order": i, "screening_minutes": minutes})
            append_jsonl(directory / "repositories.jsonl", edit(admission(repo, migration_id=mid)))
    return directory


def run_record(repo="synthetic-r1", arm="A", status="success", replicate=1, family=None, partition="held_out",
               migration=MIGRATION, cost=0.5, basis="synthetic price", synthetic=True, **changes):
    verified = {"success": "success", "verification_failed": "test_failure", "forbidden_edit": "policy_violation",
                "timeout": "timeout"}.get(status)
    out = {
        "schema": RUN_RECORD_SCHEMA, "run_id": f"{migration}--{repo}--{arm}--r{replicate}", "migration_id": migration, "repo_id": repo,
        "family_id": family or f"fam-{repo}", "partition": partition, "arm": arm, "replicate": replicate, "terminal_status": status,
        "patch_sha256": "0" * 64 if verified else None, "patch_path": f"patches/{repo}-{arm}-{replicate}.patch" if verified else None,
        "verification": verification(repo, verified) if verified else None, "sites": None,
        "usage": {"calls": 2, "prompt_tokens": 100, "cached_prompt_tokens": 0, "output_tokens": 10, "thinking_tokens": 5},
        "cost_usd": cost, "cost_basis": basis, "runtime_s": {"generation": 1.0, "application": None, "verification": 2.0 if verified else None},
        "rule_sha256": None, "infrastructure_retries": 0, "provenance": {"synthetic": True} if synthetic else {},
    }
    out.update(changes)
    return out


def write_tree(manifest, dest):
    """A checkout provider for a one-file synthetic repository."""
    (dest / "app").mkdir(parents=True)
    (dest / "tests").mkdir()
    (dest / "app" / "mod.py").write_text(SOURCE)
    (dest / "tests" / "test_app.py").write_text("def test_f():\n    assert True\n")


GOOD_PATCH = make_patch({"app/mod.py": SOURCE.encode()}, {"app/mod.py": FIXED.encode()})


def fake_verify(manifest, patch, environment="target"):
    """The old version always passes. The new one passes exactly when the patch makes the synthetic migration edit."""
    if environment == "old":
        return verification(manifest["repo_id"], environment="old", stages={"probe": "pass"} if manifest["probe_command"] else {})
    ok = "+    return lib.new()" in patch
    status = "success" if ok else "test_failure"
    stages = {"probe": "pass" if ok else "not_run"} if manifest["probe_command"] else {}
    return verification(manifest["repo_id"], status, environment, stages)


def after_baseline(verify):
    """Use ``verify`` for the new version only; the old-version baseline succeeds."""
    return lambda m, patch, environment: (fake_verify if environment == "old" else verify)(m, patch, environment)


def write_recipe(root):
    """Stand-ins for the container recipe that a method freeze must cover."""
    (root / "containers").mkdir()
    for name in ("Dockerfile", "run_setup.py"):
        (root / "containers" / name).write_text("synthetic\n")


class FakeArm:
    """An arm returning prepared results in order; exceptions are raised."""

    def __init__(self, *results, uses_model=False, name="fake"):
        self.results, self.uses_model, self.name = list(results) or [ArmResult(patch=GOOD_PATCH)], uses_model, name
        self.calls = []

    def fingerprint(self):
        return {"fake": self.name}

    def run(self, manifest, repo, *, replicate, run_tests):
        self.calls.append({"manifest": manifest, "files": sorted(p.name for p in Path(repo).rglob("*.py")), "run_tests": run_tests})
        result = self.results[min(len(self.calls), len(self.results)) - 1]
        if isinstance(result, BaseException):
            raise result
        return result


class ScriptedClient:
    """A model client that replays prepared replies and records every request."""

    def __init__(self, *replies, usage=(100, 0, 10, 0)):
        self.replies, self.usage, self.requests = list(replies), usage, []

    def generate(self, system, turns, *, purpose):
        self.requests.append({"system": system, "turns": [dict(t) for t in turns], "purpose": purpose})
        reply = self.replies[len(self.requests) - 1]
        if isinstance(reply, BaseException):
            raise reply
        base = {"text": "", "finish_reason": "STOP", "truncated": False, "blocked": False, "attempts": [], "latency_ms": 1.0,
                "model_version": "synthetic-model", "error": None,
                "usage": dict(zip(("prompt_tokens", "cached_prompt_tokens", "output_tokens", "thinking_tokens"), self.usage))}
        if isinstance(reply, str):
            return {**base, "text": reply}
        if "tool" in reply or "actions" in reply:
            return {**base, "text": json.dumps(reply)}
        return {**base, **reply}
