"""End-to-end engine behaviour: PASS / FAIL / ABSTAIN / UNVERIFIED with evidence."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import venv
from pathlib import Path

import pytest

from molt import cli, engine
from molt.engine import apply_rule, diff_bytes, transform_source
from molt.models import RESULT_SCHEMA_VERSION, Site, Verification
from molt.parser import parse_source
from molt.schema import load_rule
from molt.verifier import sanitized_env

REPO_ROOT = Path(__file__).resolve().parent.parent
RULE_PATH = REPO_ROOT / "migrations" / "pyjwt-1-to-2" / "rule.json"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "pyjwt_repo"
PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"]


def _pyjwt2_available():
    try:
        import jwt
    except ImportError:
        return False
    return int(jwt.__version__.split(".")[0]) >= 2


needs_pyjwt2 = pytest.mark.skipif(not _pyjwt2_available(), reason="PyJWT 2.x (pip install -e '.[dev]') required")


@pytest.fixture
def repo(tmp_path):
    dst = tmp_path / "pyjwt_repo"
    shutil.copytree(FIXTURE, dst)
    return dst


def tree_hash(root: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        h.update(path.relative_to(root).as_posix().encode())
        h.update(path.read_bytes())
    return h.hexdigest()


def make_repo(root: Path, files: dict) -> Path:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return root


# ---------------------------------------------------------------------------
# PASS
# ---------------------------------------------------------------------------


@needs_pyjwt2
def test_fixture_fails_under_pyjwt2_before_migration(repo):
    """Sanity: the fixture really is broken by the upgrade (old-pass is in experiments/probes)."""
    proc = subprocess.run(PYTEST, cwd=repo, capture_output=True, text=True)
    assert proc.returncode != 0


@needs_pyjwt2
def test_pass_changes_all_sites_and_verifies_in_a_copy(repo):
    before = tree_hash(repo)
    result = apply_rule(RULE_PATH, repo, verify_command=PYTEST)
    assert result.status == "PASS", (result.reason, result.verification)
    assert result.summary == {"matched": 5, "changed": 5, "abstained": 0}
    assert result.repo["files_changed"] == 2
    assert result.verification.status == "pass" and "4 passed" in result.verification.stdout_tail
    assert tree_hash(repo) == before, "dry run must not modify the repository"
    assert not result.written


@needs_pyjwt2
def test_write_publishes_only_on_pass_and_result_is_idempotent(repo):
    result = apply_rule(RULE_PATH, repo, verify_command=PYTEST, write=True)
    assert result.status == "PASS" and result.written
    assert subprocess.run(PYTEST, cwd=repo, capture_output=True).returncode == 0
    again = apply_rule(RULE_PATH, repo, verify_command=PYTEST)
    assert again.status == "ABSTAIN" and again.reason.startswith("no_applicable_sites")
    assert again.diff == "" and again.summary["matched"] == 0


@needs_pyjwt2
def test_diff_applies_cleanly_and_matches_written_result(repo, tmp_path):
    result = apply_rule(RULE_PATH, repo, verify_command=PYTEST)
    patched = tmp_path / "patched"
    shutil.copytree(FIXTURE, patched)
    patch_file = tmp_path / "change.diff"
    patch_file.write_text(result.diff, encoding="utf-8")
    subprocess.run(["git", "apply", str(patch_file)], cwd=patched, check=True,
                   capture_output=True)
    apply_rule(RULE_PATH, repo, verify_command=PYTEST, write=True)
    assert tree_hash(patched) == tree_hash(repo)
    assert result.diff.count("+++ b/") == 2 and "+++ b/app/codec.py" not in result.diff


def test_repeated_runs_produce_identical_results(repo):
    a = apply_rule(RULE_PATH, repo).to_dict()
    b = apply_rule(RULE_PATH, repo).to_dict()
    for d in (a, b):
        d["verification"]["duration_s"] = None
    assert a == b


# ---------------------------------------------------------------------------
# FAIL
# ---------------------------------------------------------------------------


@needs_pyjwt2
def test_incomplete_rule_fails_real_verification(repo, tmp_path):
    data = json.loads(RULE_PATH.read_text())
    data["operations"] = [op for op in data["operations"] if op["op"] != "replace_call"]
    result = apply_rule(data, repo, verify_command=PYTEST, write=True)
    assert result.status == "FAIL" and result.reason.startswith("verification_fail")
    assert "test_expired_token_still_decodes_when_expiry_disabled" in result.verification.stdout_tail
    assert not result.written
    assert tree_hash(repo) == tree_hash(FIXTURE), "FAIL must never write"


def test_failing_command_gives_fail(repo):
    result = apply_rule(RULE_PATH, repo, verify_command=[sys.executable, "-c", "import sys; sys.exit(3)"])
    assert result.status == "FAIL" and result.verification.exit_code == 3


def test_verification_timeout_gives_fail(repo):
    result = apply_rule(RULE_PATH, repo, verify_command=[sys.executable, "-c", "import time; time.sleep(5)"], timeout_s=0.5)
    assert result.status == "FAIL" and result.verification.status == "timeout"


def test_missing_verifier_executable_gives_fail(repo):
    result = apply_rule(RULE_PATH, repo, verify_command=["/nonexistent/molt-verifier"])
    assert result.status == "FAIL" and result.verification.status == "error"


def test_invalid_rule_fails_before_touching_anything(repo):
    data = json.loads(RULE_PATH.read_text())
    data["operations"][3]["argument_edits"][0]["dict_key"] = "import os"
    before = tree_hash(repo)
    result = apply_rule(data, repo, verify_command=PYTEST, write=True)
    assert result.status == "FAIL" and result.reason.startswith("rule_invalid")
    assert result.rule_errors and result.sites == [] and result.diff == ""
    assert tree_hash(repo) == before


def test_verification_environment_excludes_credentials(repo, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key-for-test")
    monkeypatch.setenv("SOME_SERVICE_TOKEN", "fake")
    probe = "import os, sys; sys.exit(1 if {'GEMINI_API_KEY', 'SOME_SERVICE_TOKEN'} & set(os.environ) else 0)"
    result = apply_rule(RULE_PATH, repo, verify_command=[sys.executable, "-c", probe])
    assert result.verification.status == "pass"


def test_repository_path_must_be_a_directory(tmp_path):
    result = apply_rule(RULE_PATH, tmp_path / "missing", verify_command=[sys.executable, "-c", "pass"])
    assert result.status == "FAIL" and result.reason.startswith("repo_invalid")
    assert result.to_dict()["rule"]["bundle_id"] == "pyjwt-1-to-2-bounded"


def test_undecodable_verifier_output_is_kept_readable(repo):
    code = "import sys; sys.stdout.buffer.write(b'caf\\xe9 done'); sys.exit(1)"
    result = apply_rule(RULE_PATH, repo, verify_command=[sys.executable, "-c", code])
    assert result.status == "FAIL" and result.verification.stdout_tail == "caf\ufffd done"


@pytest.mark.skipif(os.name != "posix", reason="process groups")
def test_timeout_kills_grandchildren_that_hold_the_output_pipe(repo):
    child = "import time; print('up', flush=True); time.sleep(30)"
    parent = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])"
    start = time.monotonic()
    result = apply_rule(RULE_PATH, repo, verify_command=[sys.executable, "-c", parent], timeout_s=1)
    assert result.verification.status == "timeout" and time.monotonic() - start < 8
    assert "up" in result.verification.stdout_tail and "timed out after 1s" in result.verification.stderr_tail


def test_verifier_environment_drops_every_key_like_variable(monkeypatch):
    for name in ("AWS_ACCESS_KEY_ID", "SSH_PRIVATE_KEY", "DB_PASSWD", "GH_TOKEN"):
        monkeypatch.setenv(name, "fake")
    env = sanitized_env()
    assert not {"AWS_ACCESS_KEY_ID", "SSH_PRIVATE_KEY", "DB_PASSWD", "GH_TOKEN"} & set(env) and "PATH" in env


# ---------------------------------------------------------------------------
# Which tree did the command test?
# ---------------------------------------------------------------------------


@pytest.fixture
def broken_by_the_edit(tmp_path):
    """A src-layout repository whose installed library has only the old name,
    so the rename is wrong and any honest run of the copy must fail."""
    lib = make_repo(tmp_path / "lib", {"jwt.py": "Old = 1\n"})
    return make_repo(tmp_path / "repo", {"src/svc/__init__.py": "import jwt\nX = jwt.Old\n"}), lib


def test_editable_install_is_redirected_to_the_copy(broken_by_the_edit, tmp_path):
    root, lib = broken_by_the_edit
    home = root / "my-env"  # inside the repository; its own files are not "the original's code"
    venv.create(home, with_pip=False, symlinks=True)
    site = Path(subprocess.run([home / "bin" / "python", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                               capture_output=True, text=True, check=True).stdout.strip())
    (site / "__editable__.svc.pth").write_text(f"{root / 'src'}\n{lib}\n")
    (site / "helper.py").write_text("")
    command = [str(home / "bin" / "python"), "-c", "import helper, svc"]
    result = apply_rule(RENAME, root, verify_command=command, write=True)
    assert result.reason.startswith("verification_fail:") and not result.written
    assert "no attribute 'New'" in result.verification.stderr_tail
    (lib / "jwt.py").write_text("New = 1\n")
    assert apply_rule(RENAME, root, verify_command=command).status == "PASS"


def test_inherited_pythonpath_is_redirected_to_the_copy(broken_by_the_edit, monkeypatch):
    root, lib = broken_by_the_edit
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(root / "src"), str(lib)]))
    result = apply_rule(RENAME, root, verify_command=[sys.executable, "-c", "import svc"])
    assert result.reason.startswith("verification_fail:") and "no attribute 'New'" in result.verification.stderr_tail


@pytest.mark.parametrize("code", [
    "import sys; sys.path[:0] = [{src!r}, {lib!r}]; import svc",
    "import os, subprocess, sys; subprocess.run([sys.executable, {src!r} + '/svc/__init__.py'], check=True,"
    " env=dict(os.environ, PYTHONPATH=os.environ['PYTHONPATH'] + os.pathsep + {lib!r}))",
], ids=["path-set-at-run-time", "script-in-a-child-process"])
def test_running_the_original_tree_is_an_error_not_a_pass(code, broken_by_the_edit):
    root, lib = broken_by_the_edit
    code = code.format(src=str(root / "src"), lib=str(lib))
    result = apply_rule(RENAME, root, verify_command=[sys.executable, "-c", code], write=True)
    assert result.verification.exit_code == 0 and result.verification.status == "error"
    assert result.status == "FAIL" and result.reason.startswith("verification_error:") and not result.written
    assert "src/svc/__init__.py" in result.verification.stderr_tail


def test_the_environments_own_sitecustomize_still_runs(tmp_path, monkeypatch):
    root = make_repo(tmp_path / "repo", {"a.py": "import jwt\njwt.Old\n"})
    own = make_repo(tmp_path / "own", {"sitecustomize.py": "import sys\nsys.own_hook_ran = True\n"})
    monkeypatch.setenv("PYTHONPATH", str(own))
    result = apply_rule(RENAME, root, verify_command=[sys.executable, "-c", "import sys; assert sys.own_hook_ran"])
    assert result.status == "PASS", result.verification


def test_copy_keeps_first_party_directories_with_generated_names(tmp_path):
    files = {f"{d}/a.py": "import jwt\njwt.Old\n" for d in ("app/build", "app/env")}
    root = make_repo(tmp_path / "repo", {**files, "venv/pyvenv.cfg": "", "my-env/pyvenv.cfg": "", ".env": "SECRET=1"})
    code = "import os; assert sorted(os.listdir('app')) == ['build', 'env'] and os.listdir('.') == ['app']"
    result = apply_rule(RENAME, root, verify_command=[sys.executable, "-c", code])
    assert result.status == "PASS" and [s.file for s in result.sites] == sorted(files), result.verification


def test_skipped_directory_that_mentions_the_library_rules_out_pass(tmp_path):
    root = make_repo(tmp_path / "repo", {"a.py": "import jwt\njwt.Old\n", "build/tests/test_x.py": "import jwt\n"})
    assert apply_rule(RENAME, root, verify_command=OK).status == "PASS"  # only a test, which is never edited
    make_repo(root, {"build/gen.py": "import jwt\njwt.Old\n"})
    result = apply_rule(RENAME, root, verify_command=OK, write=True)
    assert result.status == "ABSTAIN" and result.reason.startswith("partial") and not result.written
    [issue] = result.to_dict()["file_issues"]
    assert (issue["file"], issue["kind"], issue["blocks_pass"]) == ("build", "skipped_directory", True)
    assert "build/gen.py" in issue["detail"]


# ---------------------------------------------------------------------------
# Diffs and writing
# ---------------------------------------------------------------------------

RENAME = {
    "schema_version": "molt.rule.v2", "bundle_id": "r", "bundle_version": "0.1.0",
    "applies_to": {"library": "jwt", "old_version_range": "<2", "new_version_range": ">=2"},
    "operations": [{"op": "rename_symbol", "id": "r", "qualified_old_name": "jwt.Old", "qualified_new_name": "jwt.New"}],
}
OK = [sys.executable, "-c", "pass"]


def git_apply(root: Path, diff: str) -> None:
    subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=root, input=diff_bytes(diff), check=True, capture_output=True)


@pytest.mark.parametrize("name", ["plain.py", "with space.py", "caf\u00e9.py", 'quo"te.py', "tab\tname.py", "back\\slash.py"])
def test_diff_applies_whatever_the_file_is_called(name, tmp_path):
    (tmp_path / name).write_bytes(b"import jwt\njwt.Old")
    result = apply_rule(RENAME, tmp_path)
    git_apply(tmp_path, result.diff)
    assert (tmp_path / name).read_bytes() == b"import jwt\njwt.New"


def test_diff_of_non_utf8_source_survives_json_and_applies(tmp_path):
    before = b"# coding: latin-1\r\nimport jwt\r\nx = '\xe9'\r\njwt.Old"
    (tmp_path / "a.py").write_bytes(before)
    data = json.loads(json.dumps(apply_rule(RENAME, tmp_path).to_dict()))
    assert data["diff"].count("\\ No newline at end of file\n") == 2
    git_apply(tmp_path, data["diff"])
    assert (tmp_path / "a.py").read_bytes() == before.replace(b"Old", b"New")


def test_write_preserves_file_modes_and_leaves_no_temporary_files(tmp_path):
    for name, mode in (("run.py", 0o755), ("private.py", 0o600), ("readonly.py", 0o444)):
        (tmp_path / name).write_text("import jwt\njwt.Old\n")
        (tmp_path / name).chmod(mode)
    result = apply_rule(RENAME, tmp_path, verify_command=OK, write=True)
    assert result.status == "PASS" and result.written
    assert {p.name: p.stat().st_mode & 0o777 for p in tmp_path.iterdir()} == {
        "run.py": 0o755, "private.py": 0o600, "readonly.py": 0o444}
    assert (tmp_path / "readonly.py").read_text() == "import jwt\njwt.New\n"


def test_symlinked_files_and_directories_are_never_written_through(tmp_path):
    outside = make_repo(tmp_path / "outside", {"o.py": "import jwt\njwt.Old\n"})
    root = make_repo(tmp_path / "repo", {"a.py": "import jwt\njwt.Old\n"})
    (root / "linked_dir").symlink_to(outside)
    (root / "linked.py").symlink_to(outside / "o.py")
    result = apply_rule(RENAME, root, verify_command=OK, write=True)
    assert result.written and result.repo["files_scanned"] == 1
    assert (outside / "o.py").read_text() == "import jwt\njwt.Old\n"
    assert (root / "linked.py").is_symlink()


@pytest.mark.parametrize("sabotage, why", [
    (lambda root: (root / "pkg/a.py").write_text("import jwt\njwt.Old  # edited meanwhile\n"), "changed since"),
    (lambda root: ((root / "pkg").rename(root / "real"), (root / "pkg").symlink_to(root / "real")), "symlink"),
    (lambda root: (root / "pkg/a.py").unlink(), "No such file"),
])
def test_write_is_refused_if_the_repository_changed_during_verification(sabotage, why, tmp_path, monkeypatch):
    root = make_repo(tmp_path / "repo", {"a.py": "import jwt\njwt.Old\n", "pkg/a.py": "import jwt\njwt.Old\n"})

    def verify_and_sabotage(command, workdir, timeout_s, original):
        sabotage(root)
        return Verification(list(command), "pass", 0)

    monkeypatch.setattr(engine, "run_verification", verify_and_sabotage)
    result = apply_rule(RENAME, root, verify_command=OK, write=True)
    assert result.status == "FAIL" and result.reason.startswith("write_refused") and why in result.reason
    assert not result.written and (root / "a.py").read_text() == "import jwt\njwt.Old\n"


def test_failed_replacement_rolls_back_files_already_written(tmp_path, monkeypatch):
    root = make_repo(tmp_path / "repo", {"a.py": "import jwt\njwt.Old\n", "b.py": "import jwt\njwt.Old\n"})
    real_replace = os.replace

    def flaky(src, dst):
        if Path(dst) == root.resolve() / "b.py":
            raise OSError("disk full")
        real_replace(src, dst)

    monkeypatch.setattr(engine.os, "replace", flaky)
    result = apply_rule(RENAME, root, verify_command=OK, write=True)
    assert result.reason.startswith("write_refused") and not result.written
    assert {p.name: p.read_text() for p in root.iterdir()} == dict.fromkeys(["a.py", "b.py"], "import jwt\njwt.Old\n")


def test_outputs_cpython_rejects_are_discarded(tmp_path, monkeypatch):
    """LibCST parses `f(x=1, x=1)`; the engine must not publish it."""
    root = make_repo(tmp_path / "repo", {"a.py": "import jwt\njwt.Old\n"})
    monkeypatch.setattr(engine, "transform_module", lambda *a: (
        parse_source(b"f(x=1, x=1)\n"), [Site("r", "rename_symbol", "a.py", 1, 1, "changed", "", "a", "b")]))
    result = apply_rule(RENAME, root, verify_command=OK)
    assert result.diff == "" and [(i.kind, i.blocks_pass) for i in result.file_issues] == [("invalid_output", False)]
    assert result.summary == {"matched": 1, "changed": 0, "abstained": 1}


# ---------------------------------------------------------------------------
# The bounded Pydantic task (synthetic fixture; the library is a stub)
# ---------------------------------------------------------------------------

PYDANTIC = REPO_ROOT / "migrations" / "pydantic-1-to-2"
IMPORT_ALL = [sys.executable, "-c", (
    "import sys; sys.path.insert(0, 'stubs')\n"
    "from shop import models, settings, worker\n"
    "assert settings.AppSettings().region and worker.load().queue == 'default'")]


@pytest.fixture
def pydantic_repo(tmp_path):
    root = tmp_path / "shop_repo"
    shutil.copytree(PYDANTIC / "fixture" / "before", root)
    shutil.copytree(PYDANTIC / "fixture" / "stubs", root / "stubs")
    return root


def test_pydantic_rule_produces_the_expected_tree_and_passes(pydantic_repo):
    before = subprocess.run(IMPORT_ALL, cwd=pydantic_repo, capture_output=True, text=True)
    assert before.returncode != 0 and "PydanticImportError" in before.stderr
    result = apply_rule(PYDANTIC / "rule.json", pydantic_repo, verify_command=IMPORT_ALL, write=True)
    assert result.status == "PASS" and result.written, (result.reason, result.verification)
    assert [(s.file, s.decision) for s in result.sites] == [("shop/settings.py", "changed"), ("shop/worker.py", "changed")]
    expected = PYDANTIC / "fixture" / "after"
    for path in sorted(expected.rglob("*.py")):
        assert (pydantic_repo / path.relative_to(expected)).read_bytes() == path.read_bytes(), path
    again = apply_rule(PYDANTIC / "rule.json", pydantic_repo, verify_command=IMPORT_ALL)
    assert again.diff == "" and again.reason.startswith("no_applicable_sites")


def test_pydantic_rule_abstains_on_attribute_use_and_never_passes_it(pydantic_repo):
    (pydantic_repo / "shop" / "legacy.py").write_text("import pydantic\n\n\ndef make():\n    return pydantic.BaseSettings()\n")
    result = apply_rule(PYDANTIC / "rule.json", pydantic_repo, verify_command=IMPORT_ALL, write=True)
    assert result.verification.status == "pass"  # nothing imports legacy.py, so tests alone would miss it
    assert result.status == "ABSTAIN" and result.reason.startswith("partial") and not result.written


# ---------------------------------------------------------------------------
# ABSTAIN / UNVERIFIED
# ---------------------------------------------------------------------------


def test_no_safe_transformation_gives_abstain(tmp_path):
    root = make_repo(tmp_path / "r", {
        "svc/tokens.py": (
            "import jwt\n\n\n"
            "def read(token, key, **opts):\n"
            "    return jwt.decode(token, key, verify_expiration=False, **opts)\n\n\n"
            "def legacy(token, key):\n"
            "    return jwt.decode(token, key)\n"
        ),
    })
    before = tree_hash(root)
    result = apply_rule(RULE_PATH, root, verify_command=[sys.executable, "-c", "pass"], write=True)
    assert result.status == "ABSTAIN" and result.reason.startswith("no_safe_transformation")
    assert result.summary == {"matched": 3, "changed": 0, "abstained": 3}
    assert {s.op_id for s in result.sites} == {"decode-verify-expiration-into-options", "decode-missing-algorithms"}
    assert result.verification.status == "not_run"
    assert tree_hash(root) == before and result.diff == ""


def test_partial_migration_with_abstentions_is_not_pass(tmp_path):
    root = make_repo(tmp_path / "r", {
        "svc/errors.py": "import jwt\n\nEXPIRED = jwt.ExpiredSignature\n",
        "svc/read.py": "import jwt\n\n\ndef read(t, k):\n    return jwt.decode(t, k)\n",
    })
    result = apply_rule(RULE_PATH, root, verify_command=[sys.executable, "-c", "pass"], write=True)
    assert result.status == "ABSTAIN" and result.reason.startswith("partial")
    assert (result.summary["changed"], result.summary["abstained"]) == (1, 1)
    assert not result.written


def test_repository_without_the_library_abstains(tmp_path):
    root = make_repo(tmp_path / "r", {"pkg/a.py": "import json\nprint(json.dumps({}))\n"})
    result = apply_rule(RULE_PATH, root, verify_command=[sys.executable, "-c", "pass"])
    assert result.status == "ABSTAIN" and result.reason.startswith("no_applicable_sites")
    assert result.repo["files_with_candidates"] == 0


def test_no_verification_command_is_unverified_not_pass(repo):
    result = apply_rule(RULE_PATH, repo, write=True)
    assert result.status == "UNVERIFIED" and result.verification.status == "not_run"
    assert not result.written and result.summary["changed"] == 5


def test_parse_errors_are_reported_and_other_files_still_processed(tmp_path):
    root = make_repo(tmp_path / "r", {
        "a.py": "print 'py2'\n",
        "b.py": "import jwt\nX = jwt.InvalidIssuer\n",
    })
    result = apply_rule(RULE_PATH, root, verify_command=[sys.executable, "-c", "pass"])
    assert [(i.file, i.kind) for i in result.file_issues] == [("a.py", "parse_error")]
    assert result.status == "PASS" and result.summary["changed"] == 1


def test_test_files_are_never_transformed_by_default(repo):
    result = apply_rule(RULE_PATH, repo)
    assert all(not s.file.startswith("tests/") for s in result.sites)


# ---------------------------------------------------------------------------
# Result format (console integration boundary)
# ---------------------------------------------------------------------------


def test_result_dict_matches_documented_format(repo):
    data = apply_rule(RULE_PATH, repo, verify_command=[sys.executable, "-c", "pass"]).to_dict()
    json.dumps(data)  # must be JSON-serialisable
    assert list(data) == ["schema", "engine_version", "status", "reason", "rule", "repo", "summary", "verification",
                          "sites", "file_issues", "rule_errors", "diff", "dry_run", "written"]
    assert data["schema"] == RESULT_SCHEMA_VERSION
    assert set(data["sites"][0]) == {"op_id", "op", "file", "line", "column", "decision", "reason", "before", "after"}
    assert data["rule"]["sha256"] == load_rule(RULE_PATH).sha256
    (repo / "bad.py").write_text("import jwt\nprint 'x'\n")
    [issue] = apply_rule(RULE_PATH, repo).to_dict()["file_issues"]
    assert list(issue) == ["file", "kind", "detail", "blocks_pass"] and issue["blocks_pass"] is True


def test_committed_console_sample_is_current():
    """experiments/engine_runs/pyjwt_fixture_result.json is regenerated by
    experiments/engine_runs/generate.py; it must match current engine output."""
    sample_path = REPO_ROOT / "experiments" / "engine_runs" / "pyjwt_fixture_result.json"
    sample = json.loads(sample_path.read_text(encoding="utf-8"))
    fresh = apply_rule(RULE_PATH, FIXTURE, repo_label="tests/fixtures/pyjwt_repo").to_dict()
    for key in ("status", "summary", "sites", "diff", "rule"):
        if key == "rule":
            assert sample[key]["sha256"] == fresh[key]["sha256"]
        elif key != "status":
            assert sample[key] == fresh[key], key


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


@needs_pyjwt2
def test_cli_apply_dry_run_output(repo, capsys, tmp_path):
    out_json = tmp_path / "result.json"
    code = cli.main(["apply", str(RULE_PATH), str(repo), "--verify", " ".join(PYTEST), "--json", str(out_json)])
    out = capsys.readouterr().out
    assert code == 0
    for line in ("Matched: 5", "Changed: 5", "Abstained: 0", "Verification:", "Result: PASS", "no (dry run)"):
        assert line in out
    assert json.loads(out_json.read_text())["status"] == "PASS"
    assert tree_hash(repo) == tree_hash(FIXTURE)


def test_cli_exit_codes(tmp_path, capsys):
    root = make_repo(tmp_path / "r", {"a.py": "import jwt\njwt.decode(t, k)\n"})
    assert cli.main(["apply", str(RULE_PATH), str(root), "--verify", f"{sys.executable} -c pass"]) == 3
    assert cli.main(["validate", str(RULE_PATH)]) == 0
    bad = tmp_path / "bad.json"
    bad.write_text('{"schema_version": "molt.rule.v2"}', encoding="utf-8")
    assert cli.main(["validate", str(bad)]) == 1
    assert "INVALID" in capsys.readouterr().out


def test_transform_source_helper_matches_engine(repo):
    src = (repo / "app" / "auth.py").read_text()
    out, _ = transform_source(src, load_rule(RULE_PATH))
    result = apply_rule(RULE_PATH, repo)
    assert "+    return jwt.decode(token, SECRET, algorithms=[\"HS256\"], options={\"verify_exp\": False})" in result.diff
    assert 'options={"verify_exp": False}' in out
