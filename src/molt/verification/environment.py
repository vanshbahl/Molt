"""Disposable execution environments for the verification runner.

``DockerBackend`` shells out to the ``docker`` CLI. Dependencies are
installed only while building a cached image, the one step with network
access. Repository code runs afterwards in a fresh container with no
network, no host mounts, no capabilities and no credentials. Sources enter as
a tar stream over ``docker exec``, never as a bind mount.

``FakeBackend`` has the same surface and runs nothing. It exists so runner
behaviour can be tested without Docker and must never produce study data.

Containers reduce exposure to hostile code; they are not a security proof.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import signal
import subprocess
import tarfile
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Optional, Protocol, Sequence

WORKDIR = "/work"
HOME = "/home/molt"
CONTAINER_USER = "10001:10001"
LABEL = "org.molt.verification=1"
MAX_OUTPUT_BYTES = 8 * 1024 * 1024
CONTROL_TIMEOUT_S = 60.0
PULL_TIMEOUT_S = 900.0
DEFAULT_RECIPE_DIR = Path(__file__).resolve().parents[3] / "containers"
RECIPE_FILES = ("Dockerfile", "run_setup.py")

# The docker CLI sees only these host variables; nothing else is inherited.
_CLI_ENV = ("PATH", "HOME", "TMPDIR", "LANG", "XDG_RUNTIME_DIR", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG",
            "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY")
_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "FTP_PROXY", "ALL_PROXY")


class BackendError(RuntimeError):
    """The harness itself failed; says nothing about the repository or the patch."""

    def __init__(self, message: str, *, category: str = "backend", stderr: str = "") -> None:
        super().__init__(message)
        self.category = category
        self.stderr = stderr


@dataclass(frozen=True)
class ExecResult:
    """Outcome of one command. ``exit_code`` is None when it timed out."""

    argv: tuple
    exit_code: Optional[int]
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool = False
    truncated: bool = False


@dataclass(frozen=True)
class Limits:
    """Resource limits applied identically to every run."""

    memory: str = "2g"
    cpus: str = "2"
    pids: int = 512
    work_size: str = "1g"
    tmp_size: str = "512m"

    def to_dict(self) -> dict:
        return {"memory": self.memory, "cpus": self.cpus, "pids": self.pids,
                "work_size": self.work_size, "tmp_size": self.tmp_size}


@dataclass(frozen=True)
class EnvironmentSpec:
    """Everything that determines the installed environment."""

    image: str
    image_digest: Optional[str]
    platform: str
    requirements: tuple
    setup_commands: tuple = ()


@dataclass(frozen=True)
class PreparedImage:
    """An environment image that exists locally, addressed by content id."""

    image_id: str
    base_ref: str  # name:tag@sha256:...
    base_digest: str
    platform: str
    key: str
    cached: bool

    def to_dict(self) -> dict:
        return {"image_id": self.image_id, "base_ref": self.base_ref, "base_digest": self.base_digest,
                "platform": self.platform, "cache_key": self.key, "cache": "warm" if self.cached else "cold"}


@dataclass(frozen=True)
class InstallOutcome:
    """Result of preparing an image; ``image`` is None when the install did not succeed."""

    image: Optional[PreparedImage]
    result: ExecResult


@dataclass(frozen=True)
class CleanupReport:
    container: Optional[str]
    removed: bool
    verified: bool
    detail: str = ""

    def to_dict(self) -> dict:
        return {"container": self.container, "removed": self.removed, "verified": self.verified, "detail": self.detail}


class Session(Protocol):
    """One live container."""

    def put_archive(self, archive: bytes, dest: str) -> None: ...

    def exec(self, argv: Sequence[str], *, timeout_s: float, cwd: str = WORKDIR,
             env: Optional[Mapping[str, str]] = None, stdin: Optional[bytes] = None) -> ExecResult: ...

    def read_file(self, path: str) -> Optional[bytes]: ...

    def close(self) -> CleanupReport: ...


class Backend(Protocol):
    def prepare(self, spec: EnvironmentSpec, timeout_s: float) -> InstallOutcome: ...

    def open(self, image: PreparedImage, limits: Limits, lifetime_s: float) -> Session: ...


def cache_key(base_digest: str, spec: EnvironmentSpec, recipe: bytes = b"") -> str:
    """Identity of an environment image.

    Besides base digest, requirements and setup commands this covers the
    platform and the recipe itself, since a change to either changes the image.
    """
    payload = json.dumps({
        "base_digest": base_digest, "platform": spec.platform, "requirements": sorted(spec.requirements),
        "setup_commands": [list(c) for c in spec.setup_commands], "recipe_sha256": hashlib.sha256(recipe).hexdigest(),
    }, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def tar_files(files: Mapping[str, bytes]) -> bytes:
    """Deterministic tar of in-memory files."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name in sorted(files):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(files[name]), 0o644
            tar.addfile(info, io.BytesIO(files[name]))
    return buffer.getvalue()


def tar_directory(root: Path, exclude: Sequence[str] = (".git",)) -> bytes:
    """Tar a directory tree, keeping symlinks as links and dropping ownership and top-level ``exclude`` names."""

    def clean(info: tarfile.TarInfo) -> Optional[tarfile.TarInfo]:
        if not (info.isreg() or info.isdir() or info.issym() or info.islnk()):
            return None
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        info.mtime = 0  # equal content gives an equal archive hash
        return info

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for entry in sorted(os.listdir(root)):
            if entry not in exclude:
                tar.add(str(Path(root) / entry), arcname=entry, filter=clean)
    return buffer.getvalue()


class _Tail:
    """Keeps the last ``limit`` bytes of a stream so runaway output cannot exhaust host memory."""

    def __init__(self, limit: int) -> None:
        self.limit, self.size, self.dropped, self.chunks = limit, 0, False, deque()

    def feed(self, stream) -> None:
        for chunk in iter(lambda: stream.read1(65536), b""):
            self.chunks.append(chunk)
            self.size += len(chunk)
            while self.size - len(self.chunks[0]) >= self.limit:
                self.size -= len(self.chunks.popleft())
                self.dropped = True

    def value(self) -> bytes:
        data = b"".join(self.chunks)
        if len(data) > self.limit:
            self.dropped = True
            data = data[-self.limit:]
        return data


def run_process(argv: Sequence[str], *, timeout_s: float, stdin: Optional[bytes] = None,
                env: Optional[Mapping[str, str]] = None, max_output: int = MAX_OUTPUT_BYTES) -> tuple:
    """Run a host command with bounded output. Returns ``(ExecResult, raw_stdout)``.

    On timeout the client process is killed; removing the container it was
    talking to is the caller's responsibility.
    """
    start = time.perf_counter()
    proc = subprocess.Popen(list(argv), stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=None if env is None else dict(env),
                            start_new_session=True)  # so a timeout also kills CLI plugin children
    out, err = _Tail(max_output), _Tail(max_output)

    def write_stdin() -> None:
        try:
            proc.stdin.write(stdin)
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass  # the command exited without reading everything; its exit code tells the story

    threads = [threading.Thread(target=out.feed, args=(proc.stdout,), daemon=True),
               threading.Thread(target=err.feed, args=(proc.stderr,), daemon=True)]
    if stdin is not None:
        threads.append(threading.Thread(target=write_stdin, daemon=True))
    for thread in threads:
        thread.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
    for thread in threads:
        thread.join(timeout=5)
    raw = out.value()
    result = ExecResult(tuple(argv), None if timed_out else proc.returncode, raw.decode("utf-8", "replace"),
                        err.value().decode("utf-8", "replace"), round(time.perf_counter() - start, 3),
                        timed_out, out.dropped or err.dropped)
    return result, raw


def cli_environment() -> dict:
    env = {k: os.environ[k] for k in _CLI_ENV if k in os.environ}
    env["DOCKER_BUILDKIT"] = "1"
    env["BUILDX_NO_DEFAULT_ATTESTATIONS"] = "1"
    return env


Run = Callable[..., tuple]


class DockerBackend:
    """Runs verification in local Docker containers through the ``docker`` CLI."""

    def __init__(self, *, recipe_dir: Path = DEFAULT_RECIPE_DIR, docker: str = "docker",
                 pull_timeout_s: float = PULL_TIMEOUT_S, run: Run = run_process) -> None:
        self.recipe_dir = Path(recipe_dir)
        self.docker = docker
        self.pull_timeout_s = pull_timeout_s
        self._run = run

    # -- plumbing --

    def _cli(self, args: Sequence[str], *, timeout_s: float = CONTROL_TIMEOUT_S, stdin: Optional[bytes] = None) -> tuple:
        try:
            return self._run([self.docker, *args], timeout_s=timeout_s, stdin=stdin, env=cli_environment())
        except OSError as exc:
            raise BackendError(f"cannot run {self.docker!r}: {exc}", category="docker_unavailable") from exc

    def _must(self, args: Sequence[str], *, timeout_s: float = CONTROL_TIMEOUT_S, category: str = "docker") -> ExecResult:
        result, _ = self._cli(args, timeout_s=timeout_s)
        if result.timed_out or result.exit_code != 0:
            why = f"timed out after {timeout_s}s" if result.timed_out else f"exit {result.exit_code}"
            raise BackendError(f"docker {args[0]} failed ({why}): {result.stderr.strip()[-500:]}",
                               category=category, stderr=result.stderr)
        return result

    def server_version(self) -> str:
        """Version of the reachable daemon; raises :class:`BackendError` when there is none."""
        version = self._must(["version", "--format", "{{.Server.Version}}"], category="docker_unavailable").stdout.strip()
        if not version or version == "<no value>":
            raise BackendError("docker daemon did not report a version", category="docker_unavailable")
        return version

    def _inspect_image(self, ref: str) -> Optional[dict]:
        result, _ = self._cli(["image", "inspect", ref])
        if result.timed_out:
            raise BackendError("docker image inspect timed out", category="docker")
        if result.exit_code != 0:
            return None
        try:
            return json.loads(result.stdout)[0]
        except (ValueError, IndexError) as exc:
            raise BackendError(f"unreadable docker image inspect output for {ref}", category="docker") from exc

    def _recipe(self) -> dict:
        try:
            return {name: (self.recipe_dir / name).read_bytes() for name in RECIPE_FILES}
        except OSError as exc:
            raise BackendError(f"container recipe is missing: {exc}", category="missing_artifact") from exc

    # -- images --

    def resolve_base(self, spec: EnvironmentSpec) -> tuple:
        """Return ``(pinned reference, digest)`` for the base image, pulling it when absent."""
        ref = f"{spec.image}@{spec.image_digest}" if spec.image_digest else spec.image
        info = self._inspect_image(ref)
        if info is None or f"{info.get('Os')}/{info.get('Architecture')}" != spec.platform:
            self._must(["pull", "--quiet", "--platform", spec.platform, ref], timeout_s=self.pull_timeout_s,
                       category="image_unavailable")
            info = self._inspect_image(ref)
        if info is None:
            raise BackendError(f"base image {ref} is not available after pull", category="image_unavailable")
        actual = f"{info.get('Os')}/{info.get('Architecture')}"
        if actual != spec.platform:
            raise BackendError(f"base image {ref} is {actual}, manifest requires {spec.platform}",
                               category="image_unavailable")
        digest = spec.image_digest
        if digest is None:
            repo = spec.image.split(":", 1)[0]
            digests = [d.rsplit("@", 1)[1] for d in info.get("RepoDigests") or []
                       if d.rsplit("@", 1)[0] in (repo, f"docker.io/library/{repo}")]
            if not digests:
                raise BackendError(f"base image {ref} has no registry digest to record", category="image_unavailable")
            digest = digests[0]
        return f"{spec.image}@{digest}", digest

    def prepare(self, spec: EnvironmentSpec, timeout_s: float) -> InstallOutcome:
        """Reuse or build the environment image. Only this step has network access."""
        start = time.perf_counter()
        self.server_version()
        recipe = self._recipe()
        base_ref, digest = self.resolve_base(spec)
        key = cache_key(digest, spec, b"\0".join(recipe[n] for n in RECIPE_FILES))
        tag = f"molt-env:{key[:40]}"
        existing = self._inspect_image(tag)
        if existing is not None:
            image = PreparedImage(existing["Id"], base_ref, digest, spec.platform, key, True)
            return InstallOutcome(image, ExecResult(("docker", "build", tag), 0, f"reused cached image {tag}\n", "",
                                                    round(time.perf_counter() - start, 3)))
        context = tar_files({
            **recipe,
            "requirements.txt": ("\n".join(sorted(spec.requirements)) + "\n").encode("utf-8"),
            "setup_commands.json": json.dumps([list(c) for c in spec.setup_commands]).encode("utf-8"),
        })
        # Plain progress: the build log is the install evidence kept in the record.
        result, _ = self._cli(
            ["build", "--platform", spec.platform, "--progress", "plain", "--label", LABEL,
             "--build-arg", f"BASE_IMAGE={base_ref}", "--tag", tag, "-"],
            timeout_s=timeout_s, stdin=context)
        if result.timed_out or result.exit_code != 0:
            return InstallOutcome(None, result)
        built = self._inspect_image(tag)
        if built is None:
            raise BackendError(f"image {tag} is missing after a successful build", category="docker")
        return InstallOutcome(PreparedImage(built["Id"], base_ref, digest, spec.platform, key, False), result)

    # -- containers --

    def run_args(self, name: str, image: PreparedImage, limits: Limits, lifetime_s: float) -> list:
        """The complete ``docker run`` policy for a verification container."""
        uid, gid = CONTAINER_USER.split(":")
        owner = f"uid={uid},gid={gid},mode=0755"
        args = [
            "run", "--detach", "--rm", "--name", name, "--label", LABEL, "--platform", image.platform,
            "--pull", "never", "--init", "--user", CONTAINER_USER, "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--network", "none",
            "--memory", limits.memory, "--memory-swap", limits.memory, "--cpus", limits.cpus,
            "--pids-limit", str(limits.pids), "--read-only",
            "--tmpfs", f"{WORKDIR}:rw,exec,nosuid,nodev,size={limits.work_size},{owner}",
            "--tmpfs", f"/probe:rw,exec,nosuid,nodev,size=64m,{owner}",
            "--tmpfs", f"{HOME}:rw,exec,nosuid,nodev,size={limits.tmp_size},{owner}",
            "--tmpfs", f"/tmp:rw,exec,nosuid,nodev,size={limits.tmp_size},mode=1777",
            "--workdir", WORKDIR,
        ]
        # The docker CLI copies proxy settings (which may hold credentials) from
        # ~/.docker/config.json into containers unless they are set explicitly.
        for var in _PROXY_VARS:
            args += ["--env", f"{var}=", "--env", f"{var.lower()}="]
        # The main process only waits, and exits by itself if the host dies before cleanup.
        return [*args, image.image_id, "sleep", str(int(lifetime_s) + 1)]

    def open(self, image: PreparedImage, limits: Limits, lifetime_s: float) -> "DockerSession":
        name = f"molt-verify-{uuid.uuid4().hex}"
        try:
            self._must(self.run_args(name, image, limits, lifetime_s), category="container_start")
        except BaseException as exc:
            # "docker run" can fail or time out after the container was created.
            report = self.remove(name)
            if isinstance(exc, BackendError) and not report.verified:
                raise BackendError(f"{exc}; cleanup of {name} is unverified: {report.detail}",
                                   category=exc.category, stderr=exc.stderr) from exc
            raise
        return DockerSession(self, name)

    def running(self, name: str) -> bool:
        result, _ = self._cli(["container", "inspect", "--format", "{{.State.Running}}", name])
        return result.exit_code == 0 and result.stdout.strip() == "true"

    def remove(self, name: str, attempts: int = 5) -> CleanupReport:
        """Kill and remove a container, then confirm the daemon no longer lists it."""
        detail = ""
        for attempt in range(attempts):
            try:
                removal, _ = self._cli(["rm", "--force", "--volumes", name])
                listing, _ = self._cli(["ps", "--all", "--quiet", "--filter", f"name=^/{name}$"])
            except BackendError as exc:
                return CleanupReport(name, False, False, str(exc))
            if listing.exit_code == 0 and not listing.stdout.strip():
                return CleanupReport(name, True, True)
            detail = (removal.stderr or listing.stderr).strip()[-300:] or "container is still listed"
            if attempt + 1 < attempts:
                time.sleep(0.2 * (attempt + 1))  # the daemon may still be finishing an earlier removal
        return CleanupReport(name, False, False, detail)


class DockerSession:
    def __init__(self, backend: DockerBackend, name: str) -> None:
        self.backend = backend
        self.name = name
        self._report: Optional[CleanupReport] = None

    def _exec(self, argv, *, timeout_s, cwd, env=None, stdin=None) -> tuple:
        if self._report is not None:
            raise BackendError("container was already removed", category="container_lost")
        flags = ["exec", *(["--interactive"] if stdin is not None else []), "--workdir", cwd]
        for key, value in sorted((env or {}).items()):
            flags += ["--env", f"{key}={value}"]
        result, raw = self.backend._cli([*flags, self.name, *argv], timeout_s=timeout_s, stdin=stdin)
        if not result.timed_out and result.exit_code != 0 and not self.backend.running(self.name):
            raise BackendError(f"container stopped while running {argv[0]!r} (exit {result.exit_code})",
                               category="container_lost", stderr=result.stderr)
        return ExecResult(tuple(argv), result.exit_code, result.stdout, result.stderr, result.duration_s,
                          result.timed_out, result.truncated), raw

    def exec(self, argv, *, timeout_s, cwd=WORKDIR, env=None, stdin=None) -> ExecResult:
        return self._exec(argv, timeout_s=timeout_s, cwd=cwd, env=env, stdin=stdin)[0]

    def put_archive(self, archive: bytes, dest: str) -> None:
        result = self.exec(["tar", "--extract", "--file", "-", "--no-same-owner", "--directory", dest],
                           timeout_s=CONTROL_TIMEOUT_S * 5, cwd="/", stdin=archive)
        if result.timed_out or result.exit_code != 0:
            raise BackendError(f"copying files to {dest} failed: {result.stderr.strip()[-500:] or 'timed out'}",
                               category="copy_failed", stderr=result.stderr)

    def read_file(self, path: str) -> Optional[bytes]:
        result, raw = self._exec(["cat", path], timeout_s=CONTROL_TIMEOUT_S, cwd="/")
        return raw if result.exit_code == 0 and not result.truncated else None

    def close(self) -> CleanupReport:
        if self._report is None or not self._report.verified:
            self._report = self.backend.remove(self.name)
        return self._report


# --- fake ------------------------------------------------------------------


@dataclass
class FakeSession:
    backend: "FakeBackend"
    name: str
    files: dict = field(default_factory=dict)  # dest -> archive bytes, in transfer order
    commands: list = field(default_factory=list)
    closed: int = 0

    def put_archive(self, archive: bytes, dest: str) -> None:
        self.backend._maybe_raise(f"put:{dest}")
        self.files[dest] = archive

    def exec(self, argv, *, timeout_s, cwd=WORKDIR, env=None, stdin=None) -> ExecResult:
        if self.closed:
            raise BackendError("container was already removed", category="container_lost")
        self.commands.append({"argv": tuple(argv), "cwd": cwd, "env": dict(env or {}), "timeout_s": timeout_s,
                              "stdin": stdin, "files": tuple(self.files)})
        outcome = self.backend.handler(tuple(argv), self, stdin)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def read_file(self, path: str) -> Optional[bytes]:
        return self.backend.artifacts.get(path)

    def close(self) -> CleanupReport:
        self.closed += 1
        return CleanupReport(self.name, self.backend.cleanup_ok, self.backend.cleanup_ok,
                             "" if self.backend.cleanup_ok else "synthetic: container still listed")


class FakeBackend:
    """Test double: ``handler(argv, session, stdin)`` returns the ExecResult (or exception) for each command."""

    def __init__(self, handler, *, install: Optional[InstallOutcome] = None, artifacts: Optional[dict] = None,
                 errors: Optional[dict] = None, cleanup_ok: bool = True) -> None:
        self.handler = handler
        self.install = install
        self.artifacts = artifacts or {}
        self.errors = errors or {}
        self.cleanup_ok = cleanup_ok
        self.specs: list = []
        self.sessions: list = []

    def _maybe_raise(self, point: str) -> None:
        if point in self.errors:
            raise self.errors[point]

    def prepare(self, spec: EnvironmentSpec, timeout_s: float) -> InstallOutcome:
        self.specs.append(spec)
        self._maybe_raise("prepare")
        if self.install is not None:
            return self.install
        digest = spec.image_digest or "sha256:" + "f" * 64
        image = PreparedImage("sha256:" + "e" * 64, f"{spec.image}@{digest}", digest, spec.platform,
                              cache_key(digest, spec), False)
        return InstallOutcome(image, ExecResult(("fake-build",), 0, "synthetic install log\n", "", 0.0))

    def open(self, image: PreparedImage, limits: Limits, lifetime_s: float) -> FakeSession:
        self._maybe_raise("open")
        session = FakeSession(self, f"fake-{len(self.sessions)}")
        self.sessions.append(session)
        return session
