import json
import subprocess
import sys
from pathlib import Path

import pytest
from benchmark_support import FIXED, SOURCE, manifest, write_tree

from molt.baselines.expert import ExpertArm, ExpertConfigError, ExpertToolError, load_expert_config
from molt.baselines.molt_arm import MoltArm, RuleSlot
from molt.baselines.base import patch_files

ROOT = Path(__file__).parents[1]
MIG = "synthetic-lib-1-to-2"
TOOL = """import sys, pathlib
if sys.argv[1] == "--version":
    print("synthetic-tool 1.2.3"); raise SystemExit
for f in sys.argv[2:]:
    p = pathlib.Path(f); p.write_text(p.read_text().replace("old", "new"))
raise SystemExit(int(sys.argv[1]))
"""


def expert(tmp_path, code="0", **changes):
    tool = tmp_path / "tool.py"
    tool.write_text(TOOL)
    config = {"schema": "molt.expert_config.v1", "migration_id": MIG, "available": True, "tool": "synthetic-tool", "version": "1.2.3",
              "version_command": [sys.executable, str(tool), "--version"], "command": [sys.executable, str(tool), code, "{files}"],
              "provenance": "synthetic"}
    return ExpertArm({MIG: {**config, **changes}})


@pytest.fixture
def repo(tmp_path):
    dest = tmp_path / "repo"
    write_tree(None, dest)
    return dest


def run(arm, repo, mig=MIG, replicate=1):
    return arm.run(manifest(migration_id=mig), repo, replicate=replicate, run_tests=None)


def test_pinned_tool_runs_on_in_scope_files_only(tmp_path, repo):
    result = run(expert(tmp_path), repo)
    assert result.terminal_status is None and patch_files(result.patch) == ["app/mod.py"]
    assert (repo / "app/mod.py").read_text() == FIXED and result.provenance["exit_code"] == 0


def test_wrong_version_is_never_run(tmp_path, repo):
    for version in ("1.2", "1.2.4"):
        with pytest.raises(ExpertToolError, match="is pinned"):
            run(expert(tmp_path, version=version), repo)
    assert (repo / "app/mod.py").read_text() == SOURCE


def test_tool_failure_is_a_method_failure(tmp_path, repo):
    result = run(expert(tmp_path, "2"), repo)
    assert result.terminal_status == "verification_failed" and result.provenance["exit_code"] == 2
    assert run(expert(tmp_path, "2", ok_exit_codes=[0, 2]), repo).terminal_status is None


def test_edits_outside_the_scope_stay_visible(tmp_path, repo):
    arm = expert(tmp_path)
    arm.configs[MIG]["command"] = [sys.executable, "-c", "open('setup.cfg','w').write('x')"]
    assert patch_files(run(arm, repo).patch) == ["setup.cfg"]


def test_timeout(tmp_path, repo):
    def slow(argv, cwd, timeout):
        if "--version" in argv:
            return subprocess.CompletedProcess(argv, 0, "synthetic-tool 1.2.3", "")
        raise subprocess.TimeoutExpired(argv, timeout)

    arm = expert(tmp_path)
    arm._run = slow
    assert run(arm, repo).terminal_status == "timeout"


def test_unavailable_comparators(tmp_path, repo):
    config = {"schema": "molt.expert_config.v1", "migration_id": MIG, "available": False, "reason": "none exists", "evidence": "search"}
    result = run(ExpertArm({MIG: config}), repo)
    assert result.terminal_status == "not_available" and result.provenance["evidence"] == "search"
    assert run(ExpertArm({}), repo).terminal_status == "not_available"
    for bad in ({**config, "evidence": ""}, {**config, "available": None}, {**config, "available": True}):
        with pytest.raises(ExpertConfigError):
            load_expert_config(bad)


# -- arms C and D ----------------------------------------------------------

PYJWT = "pyjwt-1-to-2"
RULE = ROOT / "migrations" / PYJWT / "rule.json"
FIXTURE = ROOT / "tests" / "fixtures" / "pyjwt_repo"


def test_rule_application_has_no_model_calls():
    arm = MoltArm("D", {(PYJWT, 1): RuleSlot(RULE)})
    first, second = (run(arm, FIXTURE, PYJWT) for _ in range(2))
    assert first.patch == second.patch and patch_files(first.patch) == ["app/auth.py", "app/errors.py"]
    assert first.usage["calls"] == 0 and first.cost_usd == 0.0 and first.sites["changed"] == 5
    assert first.rule_sha256 and not hasattr(arm, "client") and arm.uses_model is False


def test_failed_generation_stays_a_failure(tmp_path):
    bad = tmp_path / "rule.json"
    bad.write_text(json.dumps({"schema_version": "molt.rule.v2"}))
    arm = MoltArm("C", {(PYJWT, 1): RuleSlot(bad), (PYJWT, 2): RuleSlot(reason="reply was truncated")})
    invalid = run(arm, FIXTURE, PYJWT)
    assert invalid.terminal_status == "invalid_rule" and invalid.provenance["rule_errors"]
    assert run(arm, FIXTURE, PYJWT, 2).provenance["reason"] == "reply was truncated"
    with pytest.raises(KeyError, match="no rule slot"):
        run(arm, FIXTURE, PYJWT, 3)
    with pytest.raises(ValueError, match="needs a reason"):
        MoltArm("C", {(PYJWT, 1): RuleSlot()})


def test_no_match_gives_an_empty_patch(repo):
    result = run(MoltArm("C", {(MIG, 1): RuleSlot(RULE)}), repo)
    assert result.patch == "" and result.sites == {"matched": 0, "changed": 0, "abstained": 0}


def test_fingerprint_follows_the_rule_file(tmp_path):
    copy = tmp_path / "rule.json"
    copy.write_bytes(RULE.read_bytes())
    arm = MoltArm("C", {(PYJWT, 1): RuleSlot(copy)})
    before = arm.fingerprint()
    copy.write_bytes(copy.read_bytes() + b"\n")
    assert arm.fingerprint() != before
