"""Offline replay of the one real recorded model response, unedited, through validation and the engine.

The response is real (gemini-3.7-flash, 2026-09-23). Everything after it runs
here: classification, rule compilation, application to a copy of the synthetic
PyJWT fixture, and that fixture's own tests under the installed PyJWT 2.x.
"""

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from molt.engine import apply_rule
from molt.inference.client import ReplayClient
from molt.inference.evidence import load_markdown_packet
from molt.inference.generate import propose
from molt.inference.prompts import SYSTEM_PROMPT, initial_turns
from molt.inference.usage import UsageLedger
from molt.repair.controller import DevelopmentRepo, RepairConfig, RepairController, SafetyFixture, tree_sha256
from molt.verifier import run_verification

jwt = pytest.importorskip("jwt")
if int(jwt.__version__.split(".")[0]) < 2:
    pytest.skip("PyJWT 2.x required", allow_module_level=True)

REPO_ROOT = Path(__file__).resolve().parent.parent
EXPERIMENTS = REPO_ROOT / "experiments"
RECORDING = EXPERIMENTS / "measured_runs" / "pyjwt_pilot_20260923T185440Z-b6681d.json"
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "pyjwt_repo"
PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"]
RECORDED = json.loads(RECORDING.read_text())["replicates"][0]


@pytest.fixture
def packet():
    return load_markdown_packet(EXPERIMENTS / "pilot_evidence_packet.md", EXPERIMENTS / "rule_schema.json",
                                migration_id="pyjwt-1-to-2")


@pytest.fixture
def repo(tmp_path):
    dst = tmp_path / "pyjwt_repo"
    shutil.copytree(FIXTURE, dst, ignore=shutil.ignore_patterns("__pycache__"))
    return dst


def test_real_response_validates_and_migrates_the_fixture(packet, repo, tmp_path):
    ledger = UsageLedger(tmp_path / "usage.jsonl")
    # check_prompt is on: today's packet, schema and system prompt are the ones the model answered.
    client = ReplayClient.from_measured_run(RECORDING, replicates=[1])
    p = propose(client, SYSTEM_PROMPT, initial_turns(packet), purpose="replay", ledger=ledger, raw_dir=tmp_path / "raw")

    assert p.outcome == "valid" and not p.fence_stripped
    assert p.response_text == RECORDED["response_text"]
    assert p.rule == json.loads(RECORDED["response_text"]) == RECORDED["validation"]["parsed_rule_bundle"]
    assert p.usage["prompt_tokens"] == 4712 and p.usage["output_tokens"] == 525 and p.usage["thinking_tokens"] is None

    assert run_verification(PYTEST, repo).status == "fail"  # unmodified fixture breaks on PyJWT 2.x
    before = tree_sha256(repo)
    result = apply_rule(p.rule, repo, verify_command=PYTEST)
    assert result.status == "PASS", result.reason
    assert result.summary == {"matched": 5, "changed": 5, "abstained": 0}
    assert tree_sha256(repo) == before

    [entry] = ledger.entries()
    assert entry["source"] == "replay:measured_run" and entry["requests_sent"] == 0 and entry["cost_usd"] is None


def local_verify(manifest, patch, environment="target"):
    """Host verifier for this test: git apply on a fresh copy, then the fixture's own tests.

    Only PyJWT 2.x is installed here, so the old-version baseline is scripted, not run.
    """
    import tempfile

    record = {"schema": "molt.verification.v1", "repo_id": manifest["repo_id"], "commit_sha": manifest["commit_sha"],
              "environment": environment, "patch_sha256": hashlib.sha256(patch.encode()).hexdigest() if patch else None,
              "installed": {"PyJWT": jwt.__version__}, "image": None, "platform": None, "started_at": "",
              "duration_s": None}
    if environment == "old":
        return {**record, "installed": {}, "status": "success", "stages": []}
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "repo"
        shutil.copytree(FIXTURE, work, ignore=shutil.ignore_patterns("__pycache__"))
        if patch:
            subprocess.run(["git", "apply", "-"], cwd=work, input=patch.encode(), check=True, capture_output=True)
        v = run_verification(PYTEST, work)
    stage = {"name": "tests", "status": v.status, "exit_code": v.exit_code, "duration_s": v.duration_s,
             "stdout_tail": v.stdout_tail, "stderr_tail": v.stderr_tail,
             "detail": {"baseline": "compared"}}  # against the scripted baseline
    return {**record, "status": "success" if v.status == "pass" else "test_failure", "stages": [stage]}


def test_real_response_as_a_one_proposal_trajectory(packet, repo, tmp_path):
    manifest = {"schema": "molt.repo_manifest.v1", "repo_id": "synthetic/pyjwt_repo", "migration_id": "pyjwt-1-to-2",
                "family_id": "synthetic-fixture", "partition": "development", "commit_sha": "0" * 40,
                "notes": "synthetic fixture, not an admitted repository"}
    lookalike = SafetyFixture("unrelated-decode", (FIXTURE / "app" / "codec.py").read_text(), partition="development")
    record = RepairController(
        client=ReplayClient.from_measured_run(RECORDING, replicates=[1]), packet=packet,
        repos=[DevelopmentRepo(manifest, repo)], fixtures=[lookalike], verify=local_verify,
        verifier_label="host pytest on the synthetic fixture", config=RepairConfig(max_proposals=1),
        out_dir=tmp_path / "out").run()
    assert record["terminal_status"] == "rule_selected" and record["stop_reason"] == "budget_reached"
    assert record["prefixes"]["1"]["verified_successes"] == 1
    assert record["selected"]["rule"] == record["initial_proposal"]["rule"] == json.loads(RECORDED["response_text"])
    assert record["response_sources"] == ["replay:measured_run"]
    assert record["generation"]["model_requested"] == "gemini-3.7-flash" and record["generation"]["generation_config"]
