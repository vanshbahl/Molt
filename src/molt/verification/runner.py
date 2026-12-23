"""Assemble ``molt.verification.v1`` records: checkout, policy, stages, cleanup.

``Verifier.verify(manifest, patch, environment)`` is the callable shared by
the repair loop, the baselines and the benchmark runner. Each call starts
from a clean checkout of the pinned commit and a fresh container (a second one
for the probe), and always removes them.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional, Protocol

from . import diagnostics as diag
from .environment import (
    HOME, WORKDIR, Backend, BackendError, EnvironmentSpec, ExecResult, Limits, run_process, tar_directory,
)
from .manifest import ENVIRONMENTS, PROBE_MOUNT, Manifest, normalize_name, parse_manifest, parse_pin
from .policy import (
    GITLINK_MODE, REGULAR_MODE, SYMLINK_MODE, Violation, evaluate_policy, patch_bytes, patch_digest,
)

RECORD_SCHEMA_ID = "molt.verification.v1"
JUNIT_PATH = "/tmp/molt-junit.xml"
CHECK_TIMEOUT_S = 120.0
GIT_TIMEOUT_S = 300.0
NO_FILE_MODE = "000000"  # git's raw diff: the file is absent on that side

BASE_ENV = {"HOME": HOME, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1", "MOLT_NO_NETWORK": "1"}
# pytest reads this in addition to the unchanged registered command.
TEST_ENV = {**BASE_ENV, "PYTEST_ADDOPTS": f"--junitxml={JUNIT_PATH}"}

# In-container scripts: standard library only, valid on every supported
# Python, and run from / so the checkout cannot shadow what they import.
VERSION_SCRIPT = r"""
import importlib.util, json, platform, sys
from importlib import metadata
request = json.load(sys.stdin)
names, root = request["new_top_level"], request["root"]
# Search only outside the checkout: a new module that also resolves there would hide an installed one.
sys.path = [p for p in sys.path if p and p != root and not p.startswith(root + "/")]
installed, duplicates = {}, {}
for dist in metadata.distributions():
    name = dist.metadata["Name"]
    if not name:
        continue
    if name in installed:
        duplicates.setdefault(name, []).append(dist.version)
    else:
        installed[name] = dist.version
shadowed = []
for name in names:
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        shadowed.append(name)
        continue
    if spec is not None:
        places = [spec.origin or ""] + list(spec.submodule_search_locations or [])
        if not any(p.startswith(root + "/") for p in places):
            shadowed.append(name)
print(json.dumps({"python": platform.python_version(), "machine": platform.machine(),
                  "installed": installed, "duplicates": duplicates, "shadowed": shadowed}))
"""

SYNTAX_SCRIPT = r"""
import json, os, sys, warnings
warnings.simplefilter("ignore")
root = json.load(sys.stdin)["root"]
checked, errors = 0, []
for base, dirs, files in os.walk(root):
    dirs[:] = sorted(d for d in dirs if d != ".git")
    for name in sorted(files):
        path = os.path.join(base, name)
        if not name.endswith(".py") or os.path.islink(path):
            continue
        checked += 1
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        try:
            with open(path, "rb") as handle:
                compile(handle.read(), rel, "exec", 0, True)
        except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
            errors.append({"file": rel, "line": getattr(exc, "lineno", None), "error": "%s: %s" % (type(exc).__name__, exc)})
print(json.dumps({"checked": checked, "errors": errors}))
"""


class SourceError(RuntimeError):
    """The pinned source could not be produced; an infrastructure problem, not a repository result."""


class Source(Protocol):
    def checkout(self, manifest: Manifest, dest: Path) -> None:
        """Create a clean git checkout of ``manifest.commit_sha`` at ``dest``."""


def run_git(args, *, cwd: Optional[Path] = None, stdin: Optional[bytes] = None,
            timeout_s: float = GIT_TIMEOUT_S) -> ExecResult:
    """Run git ignoring user/system configuration, hooks, credential helpers and prompts."""
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR") if k in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    if cwd is not None:
        # A directory that is not a repository itself must not resolve to one that encloses it.
        env["GIT_CEILING_DIRECTORIES"] = str(Path(cwd).resolve().parent)
    argv = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.autocrlf=false", "-c", "credential.helper=",
            "-c", "protocol.ext.allow=never", *(["-C", str(cwd)] if cwd is not None else []), *args]
    try:
        return run_process(argv, timeout_s=timeout_s, stdin=stdin, env=env)[0]
    except OSError as exc:
        raise SourceError(f"cannot run git: {exc}") from exc


def _git_ok(args, **kwargs) -> ExecResult:
    result = run_git(args, **kwargs)
    if result.timed_out or result.exit_code != 0:
        raise SourceError(f"git {args[0]} failed: {'timed out' if result.timed_out else result.stderr.strip()[-500:]}")
    return result


@dataclass
class GitSource:
    """Clean checkouts from local git repositories at ``root/<repo_id>``.

    With ``fetch=True`` a missing repository or commit is fetched from the
    manifest's https URL into that directory; by default nothing is downloaded.
    """

    root: Path
    fetch: bool = False

    def _ensure(self, manifest: Manifest) -> Path:
        repo, sha = Path(self.root) / manifest.repo_id, manifest.commit_sha
        if repo.is_dir() and run_git(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo).exit_code == 0:
            return repo
        if not self.fetch:
            raise SourceError(f"commit {sha} of {manifest.repo_id} is not available at {repo}")
        if not repo.is_dir():
            _git_ok(["init", "--quiet", "--bare", str(repo)])
        _git_ok(["fetch", "--quiet", "--depth", "1", "--no-tags", manifest.url,
                 f"+{sha}:refs/molt/{sha}"], cwd=repo)
        return repo

    def checkout(self, manifest: Manifest, dest: Path) -> None:
        repo = self._ensure(manifest)
        # A checkout, not "git archive": export-ignore attributes would silently drop test files.
        _git_ok(["init", "--quiet", str(dest)])
        # Worktree files must equal the blobs: a "text" attribute on CRLF blobs would leave the fresh
        # checkout modified, and git would then refuse every patch to those files.
        info = Path(dest) / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("* -text !eol !ident !filter !working-tree-encoding\n", encoding="ascii")
        _git_ok(["fetch", "--quiet", "--depth", "1", "--no-tags", str(repo.resolve()), manifest.commit_sha], cwd=dest)
        _git_ok(["checkout", "--quiet", "--detach", manifest.commit_sha], cwd=dest)
        head = _git_ok(["rev-parse", "HEAD"], cwd=dest).stdout.strip()
        if head != manifest.commit_sha:
            raise SourceError(f"checkout is at {head}, expected {manifest.commit_sha}")
        dirty = _git_ok(["status", "--porcelain"], cwd=dest).stdout.strip()
        if dirty:
            raise SourceError(f"fresh checkout differs from the pinned commit: {dirty[:300]}")


def new_top_level_names(files, tree: Path) -> list:
    """Import names created by the patch at the root or under ``src/`` that did not exist before."""
    names = set()
    for fp in files:
        if fp.kind != "add":
            continue
        parts = fp.new_path.split("/")
        for base in ([], ["src"]):
            if len(parts) > len(base) and parts[: len(base)] == base:
                first = parts[len(base)]
                stem = first[:-3] if first.endswith(".py") and len(parts) == len(base) + 1 else first
                home = tree.joinpath(*base)
                if not (home / stem).exists() and not (home / f"{stem}.py").exists() and stem.isidentifier():
                    names.add(stem)
    return sorted(names)


def apply_patch(patch: str, files, tree: Path) -> list:
    """Apply a policy-checked patch with git; returns violations when git disagrees with the policy's reading."""
    run_git(["update-index", "-q", "--refresh"], cwd=tree)  # "apply --index" refuses entries with stale stat data
    result = run_git(["apply", "--index", "--whitespace=nowarn", "-"], cwd=tree, stdin=patch_bytes(patch))
    if result.timed_out:
        raise SourceError("git apply timed out")
    if result.exit_code != 0:
        return [Violation("patch_not_applicable", None, result.stderr.strip()[-1000:])]
    listing = _git_ok(["diff", "--cached", "--raw", "--no-renames", "-z", "HEAD"], cwd=tree).stdout.split("\0")
    expected = {p for fp in files for p in fp.paths}
    found = []
    for entry, path in zip(listing[::2], listing[1::2]):  # ":<old mode> <new mode> <old id> <new id> <status>", path
        old_mode, new_mode = entry[1:].split(" ")[:2]
        if path not in expected:
            found.append(Violation("applied_set_mismatch", path, "git changed a file the policy did not see"))
        if SYMLINK_MODE in (old_mode, new_mode):
            found.append(Violation("symlink", path, "git created, edited or removed a symlink"))
        elif GITLINK_MODE in (old_mode, new_mode):
            found.append(Violation("submodule", path, "git changed a submodule pointer"))
        elif new_mode not in (NO_FILE_MODE, REGULAR_MODE if old_mode == NO_FILE_MODE else old_mode):
            found.append(Violation("mode_change", path, f"git changed the mode {old_mode} -> {new_mode}"))
    return sorted(found, key=lambda v: (v.path, v.code))


def _stage_detail(record: Mapping, name: str) -> dict:
    return next((s.get("detail") or {} for s in record.get("stages") or [] if s.get("name") == name), {})


class _Stages:
    """Ordered stage dicts; every stage starts as ``not_run``."""

    def __init__(self) -> None:
        self.items = {name: diag.stage(name, "not_run") for name in diag.STAGES}

    def put(self, name: str, status: str, result: Optional[ExecResult] = None, detail: Optional[dict] = None) -> None:
        self.items[name] = diag.stage(name, status, result, detail)

    def to_list(self) -> list:
        return [self.items[name] for name in diag.STAGES]


@dataclass
class _Run:
    manifest: Manifest
    patch: str
    environment: str
    stages: _Stages = field(default_factory=_Stages)
    files: tuple = ()
    new_names: list = field(default_factory=list)
    installed: dict = field(default_factory=dict)
    image: str = ""
    current: str = "policy"  # the stage a BackendError or SourceError is charged to
    artifacts: Optional[Path] = None


class Verifier:
    """Runs manifests against a backend. Instances are callable as ``verify``."""

    def __init__(self, backend: Backend, source: Source, *, limits: Limits = Limits(),
                 baselines: Optional[Mapping[str, dict]] = None, probe_dir: Optional[Path] = None,
                 artifact_dir: Optional[Path] = None) -> None:
        self.backend = backend
        self.source = source
        self.limits = limits
        self.probe_dir = None if probe_dir is None else Path(probe_dir)
        self.artifact_dir = None if artifact_dir is None else Path(artifact_dir)
        self._baselines: dict = {}
        for record in (baselines or {}).values():
            self.add_baseline(record)

    def add_baseline(self, record: Mapping) -> None:
        """Register a successful unmodified old-version record for later collection comparison."""
        self._check_baseline(record)
        self._baselines[(record["repo_id"], record["commit_sha"])] = record

    @staticmethod
    def _check_baseline(record: Mapping) -> None:
        if record.get("schema") != RECORD_SCHEMA_ID or record.get("environment") != "old" \
                or record.get("patch_sha256") is not None or record.get("status") != diag.SUCCESS:
            raise ValueError("a baseline must be a successful old-environment record of the unmodified tree")
        if not (_stage_detail(record, "tests").get("counts") or {}).get("collected"):
            raise ValueError("a baseline must contain test counts to compare with")

    @staticmethod
    def _baseline_key(m) -> tuple:
        """Two migrations may share a commit but differ in pins or test command."""
        return m.repo_id, m.commit_sha, m.python, m.requirements_old, m.setup_commands, m.test_command

    def _baseline_for(self, m) -> Optional[Mapping]:
        """The baseline this verifier ran for the same setup, else one supplied from outside."""
        return self._baselines.get(self._baseline_key(m)) or self._baselines.get((m.repo_id, m.commit_sha))

    def __call__(self, manifest: dict, patch: str, environment: str = "target") -> dict:
        return self.verify(manifest, patch, environment)

    def verify(self, manifest: dict, patch: str, environment: str = "target") -> dict:
        """Return one ``molt.verification.v1`` record. Raises only for an invalid manifest or environment name."""
        typed = parse_manifest(manifest)
        if environment not in ENVIRONMENTS:
            raise ValueError(f"environment must be one of {ENVIRONMENTS}, got {environment!r}")
        started = dt.datetime.now(dt.timezone.utc)
        clock = time.perf_counter()
        run = _Run(typed, patch, environment, image=typed.image)
        if self.artifact_dir is not None:
            run.artifacts = self.artifact_dir / f"{typed.repo_id}-{environment}-{uuid.uuid4().hex[:12]}"
        try:
            status = self._execute(run)
        except (BackendError, SourceError) as exc:
            status = diag.INFRASTRUCTURE_ERROR
            category = exc.category if isinstance(exc, BackendError) else "source_unavailable"
            previous = run.stages.items[run.current]["detail"]
            run.stages.put(run.current, "error", None, {**previous, "category": category, "error": str(exc)})
        cleanups = [run.stages.items[name]["detail"].get("cleanup") for name in ("install", "probe")]
        if status == diag.SUCCESS and any(c and not c["verified"] for c in cleanups):
            status = diag.INFRASTRUCTURE_ERROR  # a leaked container means the run was not isolated as specified
        record = {
            "schema": RECORD_SCHEMA_ID, "repo_id": typed.repo_id, "commit_sha": typed.commit_sha,
            "environment": environment, "patch_sha256": patch_digest(patch), "status": status,
            "stages": run.stages.to_list(), "installed": run.installed, "image": run.image,
            "platform": typed.platform, "started_at": started.isoformat(timespec="seconds"),
            "duration_s": round(time.perf_counter() - clock, 3),
        }
        if status == diag.SUCCESS and environment == "old" and not patch:
            self._check_baseline(record)
            self._baselines[self._baseline_key(typed)] = record
        return record

    # -- stages --

    def _execute(self, run: _Run) -> str:
        if run.patch:
            verdict = evaluate_policy(run.patch, run.manifest)
            if not verdict.ok:
                run.stages.put("policy", "fail", None, verdict.to_detail())
                return diag.POLICY_VIOLATION
        else:
            run.stages.put("policy", "not_applicable", None, {"reason": "unmodified tree"})
            run.current = "install"
        with tempfile.TemporaryDirectory(prefix="molt-checkout-") as tmp:
            tree = Path(tmp) / "repo"
            self.source.checkout(run.manifest, tree)
            if run.patch and not self._policy(run, tree):
                return diag.POLICY_VIOLATION
            run.current = "install"
            probe_archive = self._probe_archive(run)
            archive = tar_directory(tree)
        return self._in_container(run, archive, probe_archive)

    def _policy(self, run: _Run, tree: Path) -> bool:
        """Repeat the policy against the checkout, then apply the patch to it."""
        verdict = evaluate_policy(run.patch, run.manifest, tree)
        run.files = verdict.files
        detail = verdict.to_detail()
        if verdict.ok:
            run.new_names = new_top_level_names(verdict.files, tree)
            detail["violations"] = [v.to_dict() for v in apply_patch(run.patch, verdict.files, tree)]
        ok = not detail["violations"]
        run.stages.put("policy", "pass" if ok else "fail", None, detail)
        return ok

    def _probe_archive(self, run: _Run) -> Optional[bytes]:
        """Archive the external probe files, checking that every ``/probe/...`` argument exists."""
        argv = run.manifest.probe_command or ()
        wanted = [a for a in argv if a.startswith(PROBE_MOUNT + "/")]
        if not any(PROBE_MOUNT + "/" in a for a in argv):
            return None
        if self.probe_dir is None:
            raise BackendError("probe_command refers to /probe but no probe directory was given", category="missing_artifact")
        for arg in wanted:
            relative = arg[len(PROBE_MOUNT) + 1:]
            if ".." in relative.split("/") or not (self.probe_dir / relative).exists():
                raise BackendError(f"probe file is missing: {arg}", category="missing_artifact")
        return tar_directory(self.probe_dir, exclude=(".git", "__pycache__"))

    def _in_container(self, run: _Run, archive: bytes, probe_archive: Optional[bytes]) -> str:
        m = run.manifest
        spec = EnvironmentSpec(m.image, m.image_digest, m.platform, m.requirements(run.environment), m.image_setup_commands)
        outcome = self.backend.prepare(spec, m.install_timeout_s)
        detail = {"requirements": list(spec.requirements), "limits": self.limits.to_dict(),
                  "network": "image build only", **self._save(run, "install", outcome.result)}
        if outcome.image is None:
            status, category = diag.classify_install_failure(outcome.result)
            stage_status = {diag.TIMEOUT: "timeout", diag.INFRASTRUCTURE_ERROR: "error"}.get(status, "fail")
            run.stages.put("install", stage_status, outcome.result, {**detail, "category": category})
            return status
        run.image = outcome.image.base_ref
        detail["image"] = outcome.image.to_dict()
        run.stages.put("install", "error", outcome.result, detail)  # upgraded to pass once the sources are in place
        lifetime = len(m.repo_setup_commands) * m.install_timeout_s + 3 * CHECK_TIMEOUT_S + m.test_timeout_s + 900
        session = self.backend.open(outcome.image, self.limits, lifetime)
        try:
            status = self._run_stages(run, session, archive, outcome.result, detail)
        finally:
            run.stages.items["install"]["detail"]["cleanup"] = session.close().to_dict()
        # The probe still runs after a test failure: it is separate evidence of what broke.
        if run.stages.items["tests"]["status"] not in ("pass", "fail"):
            return status
        run.current = "probe"
        probe = self._probe(run, outcome.image, archive, probe_archive, lifetime)
        return status or probe or diag.SUCCESS

    def _run_stages(self, run: _Run, session, archive: bytes, installed: ExecResult, detail: dict) -> Optional[str]:
        """Repository setup to tests; returns the failure status, or None when all of them passed."""
        session.put_archive(archive, WORKDIR)
        for argv in run.manifest.repo_setup_commands:
            result = session.exec(argv, timeout_s=run.manifest.install_timeout_s, env=BASE_ENV)
            if result.timed_out or result.exit_code != 0:
                category = "repository_setup_timeout" if result.timed_out else "repository_setup_failed"
                run.stages.put("install", "timeout" if result.timed_out else "fail", result,
                               {**detail, "category": category, "command": list(argv)})
                return diag.TIMEOUT if result.timed_out else diag.INSTALL_FAILURE
        run.stages.put("install", "pass", installed, detail)

        for name, step in (("version_check", self._version_check), ("syntax", self._syntax)):
            run.current = name
            status = step(run, session)
            if status is not None:
                return status
        run.current = "tests"
        return self._tests(run, session)

    def _script(self, session, script: str, payload: dict) -> ExecResult:
        return session.exec(["python", "-c", script], timeout_s=CHECK_TIMEOUT_S, cwd="/", env=BASE_ENV,
                            stdin=json.dumps(payload).encode("utf-8"))

    def _version_check(self, run: _Run, session) -> Optional[str]:
        result = self._script(session, VERSION_SCRIPT, {"new_top_level": run.new_names, "root": WORKDIR})
        if result.timed_out:
            run.stages.put("version_check", "timeout", result)
            return diag.TIMEOUT
        data = diag.parse_json_result(result) if result.exit_code == 0 else None
        if data is None or not isinstance(data.get("installed"), dict):
            raise BackendError("version check produced no report: " + result.stderr.strip()[-300:],
                               category="missing_artifact", stderr=result.stderr)
        freeze = session.exec(["python", "-m", "pip", "freeze", "--all"], timeout_s=CHECK_TIMEOUT_S, cwd="/", env=BASE_ENV)
        run.installed = dict(sorted(data["installed"].items()))
        expected = dict(parse_pin(r) for r in run.manifest.requirements(run.environment))
        dependency = normalize_name(run.manifest.dependency.name)
        mismatches = diag.version_mismatches(expected, run.installed)
        installed_names = {normalize_name(n) for n in run.installed}
        shadowed = data.get("shadowed") or []
        python_ok = str(data.get("python", "")).startswith(run.manifest.python + ".")
        detail = {
            "dependency": dependency, "expected_version": run.manifest.expected_version(run.environment),
            "mismatches": mismatches, "shadowed_modules": shadowed, "python": data.get("python"),
            "machine": data.get("machine"), "duplicates": data.get("duplicates") or {},
            "unpinned": sorted(installed_names - set(expected)),
            "pip_freeze": freeze.stdout.splitlines() if freeze.exit_code == 0 else None,
        }
        if not python_ok:
            run.stages.put("version_check", "error", result, {**detail, "category": "wrong_python"})
            return diag.INFRASTRUCTURE_ERROR
        ok = not mismatches and not shadowed
        if shadowed:
            detail["category"] = "dependency_shadowed_by_patch"
        run.stages.put("version_check", "pass" if ok else "fail", result, detail)
        return None if ok else diag.WRONG_VERSION

    def _syntax(self, run: _Run, session) -> Optional[str]:
        result = self._script(session, SYNTAX_SCRIPT, {"root": WORKDIR})
        if result.timed_out:
            run.stages.put("syntax", "timeout", result)
            return diag.TIMEOUT
        data = diag.parse_json_result(result) if result.exit_code == 0 else None
        if data is None or not isinstance(data.get("errors"), list):
            raise BackendError("syntax check produced no report: " + result.stderr.strip()[-300:],
                               category="missing_artifact", stderr=result.stderr)
        patched = {p for fp in run.files for p in fp.paths}
        # Files the patch did not touch (templates, Python 2 samples) are evidence, not a method failure.
        errors = [e for e in data["errors"] if e.get("file") in patched]
        others = [e for e in data["errors"] if e.get("file") not in patched]
        run.stages.put("syntax", "fail" if errors else "pass", result,
                       {"checked": data.get("checked"), "errors": errors, "untouched_file_errors": others})
        return diag.SYNTAX_ERROR if errors else None

    def _tests(self, run: _Run, session) -> Optional[str]:
        m = run.manifest
        result = session.exec(m.test_command, timeout_s=m.test_timeout_s, env=TEST_ENV)
        junit = None if result.timed_out else session.read_file(JUNIT_PATH)
        baseline = self._baseline_for(m)
        is_baseline_run = run.environment == "old" and not run.patch
        baseline_detail = None
        if baseline is not None and not is_baseline_run:
            baseline_detail = _stage_detail(baseline, "tests")
        analysis = diag.analyse_tests(result, junit, min_collected=m.min_collected, baseline=baseline_detail,
                                      keep_outcomes=is_baseline_run, patched=bool(run.patch))
        detail = {**analysis.detail, "command": list(m.test_command), **self._save(run, "tests", result, junit)}
        run.stages.put("tests", analysis.status, result, detail)
        return analysis.record_status

    def _probe(self, run: _Run, image, archive: bytes, probe_archive: Optional[bytes], lifetime: float) -> Optional[str]:
        """Run the external probe in its own container, so nothing the tests left behind can reach it."""
        argv = run.manifest.probe_command
        if argv is None:
            run.stages.put("probe", "not_applicable", None, {"reason": "manifest declares no probe"})
            return None
        session = self.backend.open(image, self.limits, lifetime)
        try:
            return self._probe_in(run, session, archive, probe_archive)
        finally:
            run.stages.items["probe"]["detail"]["cleanup"] = session.close().to_dict()

    def _probe_in(self, run: _Run, session, archive: bytes, probe_archive: Optional[bytes]) -> Optional[str]:
        argv = run.manifest.probe_command
        detail: dict = {"command": list(argv)}
        session.put_archive(archive, WORKDIR)
        for setup in run.manifest.repo_setup_commands:
            result = session.exec(setup, timeout_s=run.manifest.install_timeout_s, env=BASE_ENV)
            if result.timed_out or result.exit_code != 0:  # the same command worked in the test container
                raise BackendError(f"repository setup {list(setup)} did not repeat for the probe: "
                                   f"{result.stderr.strip()[-300:] or 'timed out'}", category="repository_setup_failed")
        if probe_archive is not None:
            detail["probe_archive_sha256"] = hashlib.sha256(probe_archive).hexdigest()
            session.put_archive(probe_archive, PROBE_MOUNT)
        result = session.exec(argv, timeout_s=run.manifest.test_timeout_s, env=BASE_ENV)
        detail.update(self._save(run, "probe", result))
        if result.timed_out:
            run.stages.put("probe", "timeout", result, {**detail, "category": "timeout"})
            return diag.TIMEOUT
        if diag.missing_tool(result):
            run.stages.put("probe", "error", result, {**detail, "category": "missing_artifact"})
            return diag.INFRASTRUCTURE_ERROR
        run.stages.put("probe", "pass" if result.exit_code == 0 else "fail", result, detail)
        return None if result.exit_code == 0 else diag.PROBE_FAILURE

    def _save(self, run: _Run, name: str, result: ExecResult, junit: Optional[bytes] = None) -> dict:
        """Write full stage output next to the record when an artifact directory is configured."""
        if run.artifacts is None:
            return {}
        run.artifacts.mkdir(parents=True, exist_ok=True)
        contents = {f"{name}.stdout.txt": result.stdout.encode("utf-8", "replace"),
                    f"{name}.stderr.txt": result.stderr.encode("utf-8", "replace")}
        if junit is not None:
            contents[f"{name}.junit.xml"] = junit
        saved = []
        for filename, data in contents.items():
            (run.artifacts / filename).write_bytes(data)
            saved.append({"path": str(run.artifacts / filename), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)})
        return {"artifacts": saved, "output_truncated": result.truncated}


# --- comparing records -----------------------------------------------------


def outcome_view(record: Mapping) -> dict:
    """The parts of a record that must repeat exactly; timings, logs and cache state are left out."""
    tests = _stage_detail(record, "tests")
    return {
        **{k: record[k] for k in ("repo_id", "commit_sha", "environment", "patch_sha256", "status", "image", "platform", "installed")},
        "stages": [(s["name"], s["status"], s["exit_code"]) for s in record["stages"] if s["name"] != "install"]
        + [("install", next(s["status"] for s in record["stages"] if s["name"] == "install"))],
        "counts": tests.get("counts"), "test_ids_sha256": tests.get("test_ids_sha256"),
        "failed_tests": tests.get("failed_tests"),
    }


def differing_fields(first: Mapping, second: Mapping) -> list:
    a, b = outcome_view(first), outcome_view(second)
    return sorted(k for k in a if a[k] != b[k])


def reproduce(verifier: Verifier, manifest: dict, patch: str, repeats: int = 2) -> dict:
    """The M4 check: old passes, unmodified target fails, patched target passes, identically every time.

    ``target_failure_is_attributable`` only says the unmodified target failed
    in the tests or the probe rather than in installation or infrastructure.
    Whether the migrated API caused it is for a reader of the logs to confirm.
    """
    if repeats < 2:
        raise ValueError("reproduction needs at least two fresh runs")
    if not patch:
        raise ValueError("reproduction needs a migration patch")
    rounds = [{"old_baseline": verifier.verify(manifest, "", "old"),
               "unmodified_target": verifier.verify(manifest, "", "target"),
               "patched_target": verifier.verify(manifest, patch, "target")} for _ in range(repeats)]
    differences = {name: sorted({f for r in rounds[1:] for f in differing_fields(rounds[0][name], r[name])})
                   for name in rounds[0]}
    checks = {
        "old_baseline_passes": all(r["old_baseline"]["status"] == diag.SUCCESS for r in rounds),
        "target_failure_is_attributable": all(
            r["unmodified_target"]["status"] in (diag.TEST_FAILURE, diag.PROBE_FAILURE) for r in rounds),
        "patched_target_passes": all(r["patched_target"]["status"] == diag.SUCCESS for r in rounds),
        "outcomes_identical": not any(differences.values()),
    }
    return {"schema": "molt.reproduction.v1", "repo_id": manifest["repo_id"], "repeats": repeats,
            "reproduced": all(checks.values()), "checks": checks, "differences": differences, "rounds": rounds}
