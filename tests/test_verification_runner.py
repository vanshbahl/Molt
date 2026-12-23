"""Verifier behaviour with a fake backend: every intentional harness failure.

The repository, dependency versions and command outputs are synthetic; git
checkouts and patch application are real.
"""

import dataclasses
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from molt.verification import cli
from molt.verification import runner as runner_module
from molt.verification.environment import BackendError, ExecResult, FakeBackend, InstallOutcome
from molt.verification.manifest import parse_manifest
from molt.verification.policy import FilePatch
from molt.verification.runner import (
    JUNIT_PATH, SYNTAX_SCRIPT, VERSION_SCRIPT, GitSource, SourceError, Verifier, apply_patch, differing_fields, reproduce,
)
from test_verification_manifest import MANIFEST

FILES = {
    "app/__init__.py": "",
    "app/auth.py": "import jwt\nERROR = jwt.ExpiredSignature\n",
    "app/legacy.py": "print 'python 2 sample'\n",
    "tests/test_auth.py": "def test_ok():\n    assert True\n",
    ".gitattributes": "tests export-ignore\n",
}
GOOD_PATCH = (
    "--- a/app/auth.py\n+++ b/app/auth.py\n@@ -1,2 +1,2 @@\n import jwt\n"
    "-ERROR = jwt.ExpiredSignature\n+ERROR = jwt.ExpiredSignatureError\n"
)
BROKEN_PATCH = GOOD_PATCH.replace("+ERROR = jwt.ExpiredSignatureError", "+ERROR = = jwt")
STAGE_NAMES = ["policy", "install", "version_check", "syntax", "tests", "probe"]


def git(*args, cwd):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    for who in ("AUTHOR", "COMMITTER"):
        env.update({f"GIT_{who}_NAME": "synthetic", f"GIT_{who}_EMAIL": "synthetic@example.invalid"})
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(scope="module")
def repo_root(tmp_path_factory):
    root = tmp_path_factory.mktemp("sources")
    repo = root / "synthetic-app"
    for rel, text in FILES.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    git("init", "--quiet", cwd=repo)
    git("add", "-A", cwd=repo)
    git("commit", "--quiet", "-m", "synthetic", cwd=repo)
    return root


@pytest.fixture
def manifest(repo_root):
    return {**MANIFEST, "commit_sha": git("rev-parse", "HEAD", cwd=repo_root / "synthetic-app")}


def ok(stdout="", code=0, stderr=""):
    return ExecResult(("x",), code, stdout, stderr, 0.01)


TIMED_OUT = ExecResult(("x",), None, "partial", "", 1.0, True)


class Container:
    """Scripted container: resolves commands from the tree that was really transferred."""

    def __init__(self, versions=None, tests=None, probe=None, setup=None, **overrides):
        self.versions, self.tests, self.probe, self.setup, self.overrides = versions, tests, probe, setup, overrides

    def __call__(self, argv, session, stdin):
        joined = " ".join(argv)
        if argv[-1] == VERSION_SCRIPT:
            return self.overrides.get("version_script") or ok(json.dumps({
                "python": self.overrides.get("python", "3.8.20"), "machine": "aarch64", "duplicates": {},
                "installed": self.versions or self._pins(session), "shadowed": self.overrides.get("shadowed", [])}))
        if argv[-1] == SYNTAX_SCRIPT:
            return self.overrides.get("syntax_script") or self._syntax(session)
        if "freeze" in argv:
            return ok("PyJWT==2.10.1\npytest==8.3.4\n")
        if "pytest" in argv:
            return self.tests if self.tests is not None else self._default_tests(session)
        if "probe" in joined:
            return self.probe or ok("probe ok")
        return self.setup or ok()

    @staticmethod
    def _pins(session):
        pins = (r.split("==") for r in session.backend.specs[-1].requirements)
        return {"PyJWT" if name.lower().startswith("pyjwt") else name: version for name, version in pins}

    @staticmethod
    def tree(session):
        with tarfile.open(fileobj=io.BytesIO(session.files["/work"])) as tar:
            return {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isreg()}

    def _syntax(self, session):
        errors = []
        for name, data in self.tree(session).items():
            if name.endswith(".py"):
                try:
                    compile(data, name, "exec")
                except SyntaxError as exc:
                    errors.append({"file": name, "line": exc.lineno, "error": str(exc)})
        return ok(json.dumps({"checked": 4, "errors": errors}))

    def _default_tests(self, session):
        """Old API fails on the new version, the way an import-time removal does."""
        old = self._pins(session).get("PyJWT") == "1.7.1"
        migrated = b"ExpiredSignatureError" in self.tree(session)["app/auth.py"]
        if old != migrated:
            return ok("...\n3 passed in 0.01s\n")
        return ok("collected 0 items / 1 error\n=== 1 error in 0.05s ===\n", 2)


class CopySource:
    """GitSource with its first checkout reused by copy, to keep this file fast."""

    cache = {}

    def __init__(self, root):
        self.git = GitSource(root)

    def checkout(self, manifest, dest):
        key = (str(self.git.root), manifest.commit_sha)
        if key not in self.cache:
            self.cache[key] = Path(self.git.root) / f"checkout-{manifest.commit_sha}"
            try:
                self.git.checkout(manifest, self.cache[key])
            except Exception:
                del self.cache[key]
                raise
        shutil.copytree(self.cache[key], dest, symlinks=True)


def harness(repo_root, container=None, **kwargs):
    options = {k: kwargs.pop(k) for k in ("baselines", "probe_dir", "artifact_dir") if k in kwargs}
    backend = FakeBackend(container or Container(), **kwargs)
    return backend, Verifier(backend, CopySource(repo_root), **options)


def statuses(record):
    return {s["name"]: s["status"] for s in record["stages"]}


def detail(record, name):
    return next(s["detail"] for s in record["stages"] if s["name"] == name)


def assert_cleaned(backend, record):
    """Every opened container was closed and the record says so."""
    assert all(s.closed == 1 for s in backend.sessions)
    if backend.sessions:
        assert detail(record, "install")["cleanup"]["verified"] is True


# --- success and record shape ---


def test_successful_record_has_the_contract_shape(repo_root, manifest):
    backend, verifier = harness(repo_root)
    record = verifier(manifest, GOOD_PATCH)
    assert sorted(record) == sorted([
        "schema", "repo_id", "commit_sha", "environment", "patch_sha256", "status", "stages", "installed", "image",
        "platform", "started_at", "duration_s"])
    assert [s["name"] for s in record["stages"]] == STAGE_NAMES
    for s in record["stages"]:
        assert sorted(s) == sorted(["name", "status", "exit_code", "duration_s", "stdout_tail", "stderr_tail", "detail"])
    assert record["status"] == "success" and statuses(record)["probe"] == "not_applicable"
    assert record["image"].startswith("python:3.8-slim-bookworm@sha256:") and record["installed"]["pytest"] == "8.3.4"
    assert detail(record, "version_check")["pip_freeze"] == ["PyJWT==2.10.1", "pytest==8.3.4"]
    assert json.loads(json.dumps(record)) == record
    assert_cleaned(backend, record)


def test_checkout_is_clean_complete_and_patched_only_in_the_container(repo_root, manifest):
    backend = FakeBackend(Container())
    verifier = Verifier(backend, GitSource(repo_root))
    (repo_root / "synthetic-app" / "untracked.py").write_text("x = 1\n")
    try:
        verifier(manifest, GOOD_PATCH)
        verifier(manifest, "")
    finally:
        (repo_root / "synthetic-app" / "untracked.py").unlink()
    patched, clean = (Container.tree(s) for s in backend.sessions)
    assert set(clean) == set(FILES)  # export-ignore did not drop the tests, untracked files did not leak in
    assert b"ExpiredSignatureError" in patched["app/auth.py"] and clean["app/auth.py"].decode() == FILES["app/auth.py"]
    assert (repo_root / "synthetic-app" / "app" / "auth.py").read_text() == FILES["app/auth.py"]


def test_git_source_downloads_only_when_asked(repo_root, manifest, tmp_path):
    local = dataclasses.replace(parse_manifest(manifest), url=str(repo_root / "synthetic-app"))  # stands in for https
    with pytest.raises(SourceError, match="not available"):
        GitSource(tmp_path).checkout(local, tmp_path / "a")
    GitSource(tmp_path, fetch=True).checkout(local, tmp_path / "b")
    GitSource(tmp_path).checkout(local, tmp_path / "c")  # now served from the local copy
    assert (tmp_path / "c" / "tests" / "test_auth.py").read_text() == FILES["tests/test_auth.py"]
    with pytest.raises(SourceError, match="fetch failed"):
        GitSource(tmp_path, fetch=True).checkout(dataclasses.replace(local, commit_sha="0" * 40), tmp_path / "d")


def test_git_source_never_fetches_into_an_enclosing_repository(repo_root, manifest, tmp_path):
    git("init", "--quiet", cwd=tmp_path)
    (tmp_path / "cache" / "synthetic-app").mkdir(parents=True)
    local = dataclasses.replace(parse_manifest(manifest), url=str(repo_root / "synthetic-app"))
    with pytest.raises(SourceError):
        GitSource(tmp_path / "cache", fetch=True).checkout(local, tmp_path / "out")
    assert git("for-each-ref", cwd=tmp_path) == ""


def crlf_repository(root):
    """CRLF blobs under a later ``text`` attribute: an ordinary checkout of this commit is already modified."""
    repo = root / "synthetic-app"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "auth.py").write_bytes(FILES["app/auth.py"].replace("\n", "\r\n").encode())
    git("init", "--quiet", cwd=repo)
    git("add", "-A", cwd=repo)
    git("commit", "--quiet", "-m", "crlf", cwd=repo)
    (repo / ".gitattributes").write_text("*.py text\n")
    git("add", ".gitattributes", cwd=repo)
    git("commit", "--quiet", "-m", "attributes", cwd=repo)
    return {**MANIFEST, "commit_sha": git("rev-parse", "HEAD", cwd=repo)}


def test_repository_attributes_do_not_make_correct_patches_inapplicable(tmp_path):
    crlf = crlf_repository(tmp_path)
    patch = "".join(line + ("\n" if line.startswith(("---", "+++", "@@")) else "\r\n") for line in GOOD_PATCH.splitlines())
    backend = FakeBackend(Container())
    record = Verifier(backend, GitSource(tmp_path))(crlf, patch)
    assert record["status"] == "success", detail(record, "policy")
    assert Container.tree(backend.sessions[0])["app/auth.py"] == b"import jwt\r\nERROR = jwt.ExpiredSignatureError\r\n"


def test_a_checkout_that_differs_from_the_commit_is_infrastructure(repo_root, manifest, monkeypatch):
    real = runner_module.run_git

    def tampering(args, **kwargs):
        result = real(args, **kwargs)
        if args[0] == "checkout":
            (Path(kwargs["cwd"]) / "app" / "auth.py").write_text("x = 1\n")
        return result

    monkeypatch.setattr(runner_module, "run_git", tampering)
    record = Verifier(FakeBackend(Container()), GitSource(repo_root))(manifest, GOOD_PATCH)
    assert record["status"] == "infrastructure_error" and detail(record, "policy")["category"] == "source_unavailable"


def test_modes_are_checked_again_after_git_applied_the_patch(repo_root, manifest, tmp_path):
    """Independent of the parser: here it is told that both files are harmless."""
    CopySource(repo_root).checkout(parse_manifest(manifest), tmp_path / "tree")
    patch = ("diff --git a/app/link.py b/app/link.py\nnew file mode 120000\n--- /dev/null\n+++ b/app/link.py\n@@ -0,0 +1 @@\n"
             "+/etc/passwd\n\\ No newline at end of file\n"
             "diff --git a/app/auth.py b/app/auth.py\nold mode 100644\nnew mode 100755\n")
    files = (FilePatch(None, "app/link.py", "add"), FilePatch("app/auth.py", "app/auth.py"))
    assert [(v.code, v.path) for v in apply_patch(patch, files, tmp_path / "tree")] == [
        ("mode_change", "app/auth.py"), ("symlink", "app/link.py")]


def test_environment_selects_requirements(repo_root, manifest):
    backend, verifier = harness(repo_root)
    assert verifier.verify(manifest, "", "old")["installed"]["PyJWT"] == "1.7.1"
    assert verifier.verify(manifest, "", "target")["installed"]["PyJWT"] == "2.10.1"
    assert backend.specs[0].requirements == tuple(manifest["requirements_old"])
    with pytest.raises(ValueError):
        verifier.verify(manifest, "", "new")


def test_test_command_is_unchanged_and_junit_is_requested_by_environment(repo_root, manifest):
    backend, verifier = harness(repo_root, artifacts={JUNIT_PATH: b"<testsuites><testcase classname='t' name='a'/></testsuites>"})
    record = verifier.verify(manifest, "", "old")
    call = next(c for c in backend.sessions[0].commands if "pytest" in c["argv"])
    assert call["argv"] == tuple(manifest["test_command"]) and JUNIT_PATH in call["env"]["PYTEST_ADDOPTS"]
    assert call["timeout_s"] == 60 and call["cwd"] == "/work"
    assert detail(record, "tests")["outcomes"] == {"t::a": "passed"}


# --- intentional failures ---


def test_install_failure(repo_root, manifest):
    failed = InstallOutcome(None, ok("ERROR: No matching distribution found for PyJWT==1.7.1", 1))
    backend, verifier = harness(repo_root, install=failed)
    record = verifier(manifest, "")
    assert record["status"] == "install_failure" and detail(record, "install")["category"] == "missing_artifact"
    assert statuses(record) == {"policy": "not_applicable", "install": "fail", "version_check": "not_run",
                                "syntax": "not_run", "tests": "not_run", "probe": "not_run"}
    assert backend.sessions == []


def test_install_network_failure_is_infrastructure(repo_root, manifest):
    failed = InstallOutcome(None, ok("", 1, "Temporary failure in name resolution"))
    record = harness(repo_root, install=failed)[1](manifest, "")
    assert record["status"] == "infrastructure_error" and statuses(record)["install"] == "error"


def test_install_timeout(repo_root, manifest):
    record = harness(repo_root, install=InstallOutcome(None, TIMED_OUT))[1](manifest, "")
    assert record["status"] == "timeout" and statuses(record)["install"] == "timeout"


def test_repository_setup_runs_in_the_container_and_can_fail(repo_root, manifest):
    manifest = {**manifest, "setup_commands": [["apt-get", "install", "x"], ["pip", "install", "--no-deps", "-e", "."]]}
    backend, verifier = harness(repo_root)
    assert verifier(manifest, GOOD_PATCH)["status"] == "success"
    assert backend.specs[0].setup_commands == (("apt-get", "install", "x"),)
    assert backend.sessions[0].commands[0]["argv"] == ("pip", "install", "--no-deps", "-e", ".")
    for outcome, status in ((ok("", 1, "setup.py broke"), "install_failure"), (TIMED_OUT, "timeout")):
        backend, verifier = harness(repo_root, Container(setup=outcome))
        record = verifier(manifest, GOOD_PATCH)
        assert record["status"] == status and statuses(record)["tests"] == "not_run"
        assert_cleaned(backend, record)


def test_wrong_dependency_version(repo_root, manifest):
    for versions in ({"PyJWT": "1.7.1", "pytest": "8.3.4"}, {"pytest": "8.3.4"}, {"PyJWT": "2.10.1", "pytest": "7.0.0"}):
        backend, verifier = harness(repo_root, Container(versions=versions))
        record = verifier(manifest, GOOD_PATCH)
        assert record["status"] == "wrong_dependency_version" and detail(record, "version_check")["mismatches"]
        assert statuses(record)["syntax"] == "not_run"
        assert_cleaned(backend, record)


def test_patch_shadowing_an_installed_package(repo_root, manifest):
    manifest = {**manifest, "edit_allowlist": ["**/*.py"]}
    patch = "diff --git a/jwt.py b/jwt.py\nnew file mode 100644\n--- /dev/null\n+++ b/jwt.py\n@@ -0,0 +1 @@\n+x = 1\n"
    backend, verifier = harness(repo_root, Container(shadowed=["jwt"]))
    record = verifier(manifest, patch)
    assert record["status"] == "wrong_dependency_version"
    assert detail(record, "version_check")["category"] == "dependency_shadowed_by_patch"
    assert json.loads(backend.sessions[0].commands[0]["stdin"])["new_top_level"] == ["jwt"]


def test_wrong_python_is_infrastructure(repo_root, manifest):
    record = harness(repo_root, Container(python="3.9.1"))[1](manifest, "")
    assert record["status"] == "infrastructure_error" and detail(record, "version_check")["category"] == "wrong_python"


def test_invalid_syntax(repo_root, manifest):
    backend, verifier = harness(repo_root)
    record = verifier(manifest, BROKEN_PATCH)
    assert record["status"] == "syntax_error" and statuses(record)["tests"] == "not_run"
    assert [e["file"] for e in detail(record, "syntax")["errors"]] == ["app/auth.py"]
    assert_cleaned(backend, record)


def test_preexisting_unparsable_files_are_recorded_not_blamed(repo_root, manifest):
    record = harness(repo_root)[1](manifest, GOOD_PATCH)
    assert record["status"] == "success"
    assert [e["file"] for e in detail(record, "syntax")["untouched_file_errors"]] == ["app/legacy.py"]


def test_test_failure(repo_root, manifest):
    backend, verifier = harness(repo_root)
    record = verifier(manifest, "")
    assert record["status"] == "test_failure" and detail(record, "tests")["category"] == "collection_error"
    assert_cleaned(backend, record)


def test_test_timeout_stops_the_run_and_removes_the_container(repo_root, manifest):
    manifest = {**manifest, "probe_command": ["python", "-c", "probe"]}
    backend, verifier = harness(repo_root, Container(tests=TIMED_OUT))
    record = verifier(manifest, GOOD_PATCH)
    assert record["status"] == "timeout"
    assert statuses(record)["tests"] == "timeout" and statuses(record)["probe"] == "not_run"
    assert_cleaned(backend, record)


@pytest.mark.parametrize("script,name", [("version_script", "version_check"), ("syntax_script", "syntax")])
def test_check_timeouts_and_missing_reports(repo_root, manifest, script, name):
    backend, verifier = harness(repo_root, Container(**{script: TIMED_OUT}))
    record = verifier(manifest, "")
    assert record["status"] == "timeout" and statuses(record)[name] == "timeout"
    assert_cleaned(backend, record)
    backend, verifier = harness(repo_root, Container(**{script: ok("", 1, "crash")}))
    record = verifier(manifest, "")
    assert record["status"] == "infrastructure_error" and statuses(record)[name] == "error"
    assert detail(record, name)["category"] == "missing_artifact"
    assert_cleaned(backend, record)


def test_changed_collection_against_the_automatic_baseline(repo_root, manifest):
    manifest = {**manifest, "expected_tests": None}
    container = Container()
    backend, verifier = harness(repo_root, container)
    assert verifier.verify(manifest, "", "old")["status"] == "success"
    for summary in ("2 passed in 0.1s", "2 passed, 1 skipped in 0.1s", "2 passed, 1 xfailed in 0.1s"):
        container.tests = ok(summary)
        record = verifier(manifest, GOOD_PATCH)
        assert record["status"] == "collection_changed", summary
        assert statuses(record)["tests"] == "fail" and detail(record, "tests")["baseline"] == "compared"
    assert_cleaned(backend, record)


def test_target_without_a_baseline_says_so(repo_root, manifest):
    record = harness(repo_root)[1](manifest, GOOD_PATCH)
    assert record["status"] == "success" and detail(record, "tests")["baseline"] == "absent"


def test_patched_run_needs_a_baseline_or_a_minimum(repo_root, manifest):
    manifest = {**manifest, "expected_tests": None, "probe_command": ["python", "-c", "probe"]}
    backend, verifier = harness(repo_root)
    record = verifier(manifest, GOOD_PATCH)
    assert record["status"] == "infrastructure_error" and detail(record, "tests")["code"] == "baseline_missing"
    assert statuses(record)["tests"] == "error" and statuses(record)["probe"] == "not_run"
    assert_cleaned(backend, record)
    assert verifier.verify(manifest, "", "old")["status"] == "success"
    record = verifier(manifest, GOOD_PATCH)
    assert record["status"] == "success" and detail(record, "tests")["baseline"] == "compared"


def test_baselines_of_two_setups_at_one_commit_are_kept_apart(repo_root, manifest):
    first = {**manifest, "expected_tests": None}
    second = {**first, "migration_id": "other-1-to-2", "test_command": [*first["test_command"], "-x"]}
    container = Container()
    verifier = harness(repo_root, container)[1]
    assert verifier.verify(first, "", "old")["status"] == "success"
    assert detail(verifier(second, GOOD_PATCH), "tests")["code"] == "baseline_missing"
    container.tests = ok("2 passed in 0.1s")
    assert verifier.verify(second, "", "old")["status"] == "success"
    assert verifier(second, GOOD_PATCH)["status"] == "success"
    assert verifier(first, GOOD_PATCH)["status"] == "collection_changed"


def test_old_run_without_counts_is_not_a_baseline(repo_root, manifest):
    manifest = {**manifest, "expected_tests": None}
    container = Container(tests=ok("all good"))
    verifier = harness(repo_root, container)[1]
    assert verifier.verify(manifest, "", "old")["status"] == "collection_changed"
    container.tests = None
    old = verifier.verify(manifest, "", "old")
    next(s for s in old["stages"] if s["name"] == "tests")["detail"]["counts"] = None
    with pytest.raises(ValueError, match="test counts"):
        verifier.add_baseline(old)


def test_minimum_collection_from_the_manifest(repo_root, manifest):
    record = harness(repo_root, Container(tests=ok("2 passed in 0.1s")))[1](manifest, GOOD_PATCH)
    assert record["status"] == "collection_changed"


def test_baseline_records_are_checked(repo_root, manifest):
    verifier = harness(repo_root)[1]
    old = verifier.verify(manifest, "", "old")
    assert harness(repo_root, baselines={"x": old})[1](manifest, GOOD_PATCH)["status"] == "success"
    for wrong in (verifier(manifest, ""), verifier(manifest, GOOD_PATCH), {**old, "status": "test_failure"}):
        with pytest.raises(ValueError):
            verifier.add_baseline(wrong)


@pytest.mark.parametrize("patch,code", [
    (GOOD_PATCH.replace("app/auth.py", "tests/test_auth.py"), "test_file"),
    (GOOD_PATCH.replace("app/auth.py", "requirements.txt"), "dependency_pins"),
    (GOOD_PATCH.replace("app/auth.py", "../auth.py"), "path_traversal"),
    (GOOD_PATCH.replace("SignatureError", "SignatureError  # noqa"), "suppression_noqa"),
    ("not a patch", "malformed_patch"),
    (GOOD_PATCH.replace("SignatureError", "SignatureError\ud83d"), "malformed_patch"),
    (GOOD_PATCH.replace("app/auth.py", "app/" + "a" * 300 + ".py"), "malformed_patch"),
    (GOOD_PATCH.replace("import jwt", "import other"), "patch_not_applicable"),
    (GOOD_PATCH.replace("app/auth.py", "app/absent.py"), "patch_not_applicable"),
])
def test_forbidden_or_inapplicable_patch(repo_root, manifest, patch, code):
    backend, verifier = harness(repo_root)
    record = verifier(manifest, patch)
    assert record["status"] == "policy_violation" and record["patch_sha256"]
    assert code in {v["code"] for v in detail(record, "policy")["violations"]}
    assert statuses(record)["install"] == "not_run" and backend.specs == [] and backend.sessions == []


def test_probe_failure_and_probe_after_failed_tests(repo_root, manifest):
    manifest = {**manifest, "probe_command": ["python", "-c", "probe"]}
    record = harness(repo_root, Container(probe=ok("", 1, "AttributeError")))[1](manifest, GOOD_PATCH)
    assert record["status"] == "probe_failure" and statuses(record)["tests"] == "pass"
    record = harness(repo_root, Container(probe=ok("", 1)))[1](manifest, "")
    assert record["status"] == "test_failure" and statuses(record)["probe"] == "fail"
    record = harness(repo_root, Container(probe=TIMED_OUT))[1](manifest, GOOD_PATCH)
    assert record["status"] == "timeout" and statuses(record)["probe"] == "timeout"


def test_probe_runs_in_its_own_fresh_container(repo_root, manifest, tmp_path):
    manifest = {**manifest, "probe_command": ["python", "/probe/check.py"],
                "setup_commands": [["pip", "install", "--no-deps", "-e", "."]]}
    (tmp_path / "check.py").write_text("pass\n")
    backend, verifier = harness(repo_root, probe_dir=tmp_path)
    record = verifier(manifest, GOOD_PATCH)
    assert record["status"] == "success" and detail(record, "probe")["cleanup"]["verified"] is True
    tests, probe = backend.sessions
    assert tests.files["/work"] == probe.files["/work"] and "/probe" not in tests.files
    assert [c["argv"] for c in probe.commands] == [("pip", "install", "--no-deps", "-e", "."), ("python", "/probe/check.py")]
    assert_cleaned(backend, record)


def test_problems_with_the_probe_container_are_infrastructure(repo_root, manifest):
    manifest = {**manifest, "probe_command": ["python", "-c", "probe"], "setup_commands": [["pip", "install", "-e", "."]]}

    def second_container_fails(argv, session, stdin):
        if session.name == "fake-1" and argv[0] == "pip":
            return ok("", 1, "disk full")
        return Container()(argv, session, stdin)

    backend, verifier = harness(repo_root, second_container_fails)
    record = verifier(manifest, GOOD_PATCH)
    assert record["status"] == "infrastructure_error" and statuses(record)["probe"] == "error"
    assert detail(record, "probe")["category"] == "repository_setup_failed" and detail(record, "probe")["cleanup"]["verified"]
    assert_cleaned(backend, record)


def test_probe_files_arrive_only_after_the_tests(repo_root, manifest, tmp_path):
    manifest = {**manifest, "probe_command": ["python", "/probe/check.py"]}
    (tmp_path / "check.py").write_text("pass\n")
    backend, verifier = harness(repo_root, probe_dir=tmp_path)
    record = verifier(manifest, GOOD_PATCH)
    assert record["status"] == "success" and detail(record, "probe")["probe_archive_sha256"]
    seen = {c["argv"][-1]: c["files"] for s in backend.sessions for c in s.commands}
    assert seen["-q"] == ("/work",) and seen["/probe/check.py"] == ("/work", "/probe")


def test_missing_artifacts_are_infrastructure_errors(repo_root, manifest, tmp_path):
    probing = {**manifest, "probe_command": ["python", "/probe/check.py"]}
    for options in ({}, {"probe_dir": tmp_path}):
        record = harness(repo_root, **options)[1](probing, GOOD_PATCH)
        assert record["status"] == "infrastructure_error" and detail(record, "install")["category"] == "missing_artifact"
    absent_commit = {**manifest, "commit_sha": "0" * 40}
    for patch, stage in (("", "install"), (GOOD_PATCH, "policy")):
        record = harness(repo_root)[1](absent_commit, patch)
        assert record["status"] == "infrastructure_error" and statuses(record)[stage] == "error"
        assert detail(record, stage)["category"] == "source_unavailable"
    backend, verifier = harness(repo_root, Container(tests=ok("", 1, "/usr/local/bin/python: No module named pytest\n")))
    record = verifier(manifest, "")
    assert record["status"] == "infrastructure_error" and detail(record, "tests")["category"] == "missing_artifact"
    assert_cleaned(backend, record)


# --- cleanup ---


@pytest.mark.parametrize("point,stage", [("prepare", "install"), ("open", "install"), ("put:/work", "install")])
def test_backend_errors_are_recorded_and_cleaned(repo_root, manifest, point, stage):
    backend, verifier = harness(repo_root, errors={point: BackendError("synthetic", category="docker_unavailable")})
    record = verifier(manifest, GOOD_PATCH)
    assert record["status"] == "infrastructure_error" and statuses(record)[stage] == "error"
    assert detail(record, stage)["category"] == "docker_unavailable" and statuses(record)["tests"] == "not_run"
    assert_cleaned(backend, record)


def test_container_lost_during_tests(repo_root, manifest):
    backend, verifier = harness(repo_root, Container(tests=BackendError("gone", category="container_lost")))
    record = verifier(manifest, GOOD_PATCH)
    assert record["status"] == "infrastructure_error" and statuses(record)["tests"] == "error"
    assert statuses(record)["syntax"] == "pass"
    assert_cleaned(backend, record)


def test_unexpected_exceptions_still_clean_up(repo_root, manifest):
    for exc in (KeyboardInterrupt(), RuntimeError("bug")):
        backend, verifier = harness(repo_root, Container(tests=exc))
        with pytest.raises(type(exc)):
            verifier(manifest, GOOD_PATCH)
        assert [s.closed for s in backend.sessions] == [1]


def test_leaked_container_is_never_a_success(repo_root, manifest):
    record = harness(repo_root, cleanup_ok=False)[1](manifest, GOOD_PATCH)
    assert record["status"] == "infrastructure_error" and detail(record, "install")["cleanup"]["verified"] is False
    failing = harness(repo_root, cleanup_ok=False)[1](manifest, "")
    assert failing["status"] == "test_failure"


def test_leaked_probe_container_is_never_a_success(repo_root, manifest):
    backend, verifier = harness(repo_root)
    real_open = backend.open

    def leak_the_second(*args):
        backend.cleanup_ok = not backend.sessions
        return real_open(*args)

    # Each session reports the flag at close time; the first is closed before the second is opened.
    backend.open = leak_the_second
    record = verifier({**manifest, "probe_command": ["python", "-c", "probe"]}, GOOD_PATCH)
    assert detail(record, "install")["cleanup"]["verified"] is True and detail(record, "probe")["cleanup"]["verified"] is False
    assert record["status"] == "infrastructure_error"


# --- artifacts, reproduction, scripts, CLI ---


def test_full_output_artifacts(repo_root, manifest, tmp_path):
    record = harness(repo_root, artifact_dir=tmp_path)[1](manifest, GOOD_PATCH)
    saved = detail(record, "tests")["artifacts"]
    assert Path(saved[0]["path"]).read_text() == "...\n3 passed in 0.01s\n" and len(saved[0]["sha256"]) == 64


def test_reproduce(repo_root, manifest):
    backend, verifier = harness(repo_root)
    report = reproduce(verifier, manifest, GOOD_PATCH)
    assert report["reproduced"] is True and all(report["checks"].values()) and len(backend.sessions) == 6
    unneeded = reproduce(harness(repo_root, Container(tests=ok("3 passed in 0.1s")))[1], manifest, GOOD_PATCH)
    assert unneeded["reproduced"] is False and unneeded["checks"]["target_failure_is_attributable"] is False
    with pytest.raises(ValueError):
        reproduce(verifier, manifest, GOOD_PATCH, repeats=1)
    with pytest.raises(ValueError):
        reproduce(verifier, manifest, "")


def test_differing_fields_ignores_timing_only(repo_root, manifest):
    verifier = harness(repo_root)[1]
    first, second = verifier(manifest, GOOD_PATCH), verifier(manifest, GOOD_PATCH)
    assert differing_fields(first, {**second, "duration_s": 999, "started_at": "later"}) == []
    assert "status" in differing_fields(first, verifier(manifest, ""))


def run_script(script, payload, cwd):
    out = subprocess.run([sys.executable, "-c", script], input=json.dumps(payload), cwd=cwd, capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def test_version_script_really_reads_the_environment(tmp_path):
    (tmp_path / "jwt").mkdir()
    (tmp_path / "jwt" / "__init__.py").write_text("")
    names = ["jwt", "json", "sys", "surely_not_installed"]
    data = run_script(VERSION_SCRIPT, {"new_top_level": names, "root": str(tmp_path)}, tmp_path)
    assert data["installed"]["PyJWT"] == "2.10.1" and data["shadowed"] == ["jwt", "json", "sys"]


def test_syntax_script_really_compiles_without_executing(tmp_path):
    (tmp_path / "good.py").write_text("raise SystemExit('must not run')\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "bad.py").write_text("def (:\n")
    (tmp_path / "nul.py").write_bytes(b"x = 1\x00\n")
    data = run_script(SYNTAX_SCRIPT, {"root": str(tmp_path)}, "/")
    assert data["checked"] == 3 and [e["file"] for e in data["errors"]] == ["nul.py", "sub/bad.py"]
    assert not list(tmp_path.rglob("*.pyc"))


def test_cli_validate_and_policy(tmp_path, capsys, manifest):
    path, patch = tmp_path / "m.json", tmp_path / "p.diff"
    path.write_text(json.dumps(manifest))
    assert cli.main(["validate", str(path)]) == 0 and "VALID synthetic-app" in capsys.readouterr().out
    patch.write_text(GOOD_PATCH)
    assert cli.main(["policy", str(path), str(patch)]) == 0 and json.loads(capsys.readouterr().out)["ok"] is True
    patch.write_text(GOOD_PATCH.replace("app/auth.py", "conftest.py"))
    assert cli.main(["policy", str(path), str(patch)]) == 1
    path.write_text("{}")
    assert cli.main(["validate", str(path)]) == 2 and "INVALID" in capsys.readouterr().err


def test_cli_verify_and_reproduce(tmp_path, capsys, monkeypatch, repo_root, manifest):
    monkeypatch.setattr(cli, "DockerBackend", lambda: FakeBackend(Container()))
    monkeypatch.setattr(cli, "GitSource", lambda root, fetch: CopySource(root))
    path, patch, out = tmp_path / "m.json", tmp_path / "p.diff", tmp_path / "out" / "r.json"
    path.write_text(json.dumps(manifest))
    patch.write_text(GOOD_PATCH)
    common = [str(path), "--source-root", str(repo_root), "--out", str(out)]
    assert cli.main(["verify", *common, "--environment", "old"]) == 0
    baseline = tmp_path / "old.json"
    baseline.write_text(out.read_text())
    assert cli.main(["verify", *common, "--patch", str(patch), "--baseline", str(baseline)]) == 0
    assert detail(json.loads(out.read_text()), "tests")["baseline"] == "compared"
    assert cli.main(["verify", *common]) == 1 and "test_failure" in capsys.readouterr().err
    assert cli.main(["reproduce", *common, "--patch", str(patch)]) == 0
    assert json.loads(out.read_text())["reproduced"] is True


def test_module_entry_point():
    out = subprocess.run([sys.executable, "-m", "molt.verification", "--help"], capture_output=True, text=True)
    assert out.returncode == 0 and "reproduce" in out.stdout
