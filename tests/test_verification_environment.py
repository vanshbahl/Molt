"""DockerBackend against a scripted docker CLI. No Docker is contacted."""

import io
import json
import os
import sys
import tarfile

import pytest

from molt.verification import environment as env
from molt.verification.environment import (
    BackendError, DockerBackend, EnvironmentSpec, ExecResult, Limits, PreparedImage, cache_key, run_process, tar_directory,
)

DIGEST = "sha256:" + "a" * 64
SPEC = EnvironmentSpec("python:3.8-slim-bookworm", None, "linux/arm64", ("PyJWT==1.7.1", "pytest==8.3.4"))
IMAGE = PreparedImage("sha256:" + "b" * 64, f"python:3.8-slim-bookworm@{DIGEST}", DIGEST, "linux/arm64", "k", False)


class ScriptedDocker:
    """Stands in for run_process: answers docker commands from in-memory state."""

    def __init__(self, **options):
        self.calls, self.stdins, self.envs = [], [], []
        self.images = {"python:3.8-slim-bookworm": self.base()} if options.pop("base", True) else {}
        self.containers = set()
        self.build = options.pop("build", (0, "built", ""))
        self.exec = options.pop("exec", (0, "", ""))
        self.run_exit = options.pop("run_exit", 0)
        self.sticky = options.pop("sticky", False)
        self.dead = options.pop("dead", False)
        self.daemon = options.pop("daemon", True)
        assert not options

    @staticmethod
    def base(arch="arm64"):
        return {"Id": "sha256:base", "Os": "linux", "Architecture": arch, "RepoDigests": [f"python@{DIGEST}"]}

    def __call__(self, argv, *, timeout_s, stdin=None, env=None, **_):
        args = list(argv[1:])
        self.calls.append(args)
        self.stdins.append(stdin)
        self.envs.append(env)
        code, out, err = self.answer(args)
        if isinstance(out, str):
            out = out.encode()
        return ExecResult(tuple(argv), code, out.decode("utf-8", "replace"), err, 0.01, code is None), out

    def answer(self, args):
        if not self.daemon:
            return 1, "", "Cannot connect to the Docker daemon"
        verb = args[0]
        if verb == "version":
            return 0, "29.0.0\n", ""
        if args[:2] == ["image", "inspect"]:
            info = self.images.get(args[2])
            return (0, json.dumps([info]), "") if info else (1, "[]", "No such image")
        if verb == "pull":
            self.images[args[-1]] = self.base()
            return 0, "", ""
        if verb == "build":
            if self.build[0] == 0:
                self.images[args[args.index("--tag") + 1]] = {"Id": "sha256:env"}
            return self.build
        if verb == "run":
            self.containers.add(args[args.index("--name") + 1])
            return self.run_exit, "id", "" if self.run_exit == 0 else "cannot start"
        if verb == "rm":
            if not self.sticky:
                self.containers.discard(args[-1])
            return 0, "", ""
        if verb == "ps":
            name = args[-1].split("^/")[1].rstrip("$")
            return 0, "abc\n" if name in self.containers else "", ""
        if args[:2] == ["container", "inspect"]:
            return (0, "true\n", "") if args[-1] in self.containers and not self.dead else (1, "", "gone")
        if verb == "exec":
            return self.exec
        raise AssertionError(args)

    def verbs(self):
        return [c[0] for c in self.calls]


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(env.time, "sleep", lambda _s: None)


def test_run_policy_is_locked_down():
    docker = ScriptedDocker()
    DockerBackend(run=docker).open(IMAGE, Limits(memory="1g", cpus="1", pids=64), 100)
    args = docker.calls[0]
    joined = " ".join(args)
    for flag in ("--cap-drop ALL", "--security-opt no-new-privileges", "--network none", "--user 10001:10001",
                 "--memory 1g", "--memory-swap 1g", "--cpus 1", "--pids-limit 64", "--read-only", "--init", "--rm",
                 "--pull never"):
        assert flag in joined, flag
    for banned in ("--volume", "-v", "--mount", "--privileged", "docker.sock", "--env-file", "--cap-add", "host"):
        assert banned not in args and "docker.sock" not in joined
    assert args[-3:] == [IMAGE.image_id, "sleep", "101"]
    values = [args[i + 1] for i, a in enumerate(args) if a == "--env"]
    assert "HTTP_PROXY=" in values and "https_proxy=" in values and all(v.endswith("=") for v in values)


def test_docker_cli_does_not_inherit_secrets(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-secret")
    monkeypatch.setenv("SOME_VARIABLE", "x")
    docker = ScriptedDocker()
    DockerBackend(run=docker).server_version()
    assert "GEMINI_API_KEY" not in docker.envs[0] and "SOME_VARIABLE" not in docker.envs[0] and "PATH" in docker.envs[0]


def test_cold_build_then_warm_reuse():
    docker = ScriptedDocker()
    backend = DockerBackend(run=docker)
    first = backend.prepare(SPEC, 60)
    assert first.image.cached is False and first.image.base_digest == DIGEST
    assert first.image.base_ref == f"python:3.8-slim-bookworm@{DIGEST}"
    build = next(i for i, c in enumerate(docker.calls) if c[0] == "build")
    assert f"BASE_IMAGE=python:3.8-slim-bookworm@{DIGEST}" in docker.calls[build]
    with tarfile.open(fileobj=io.BytesIO(docker.stdins[build])) as tar:
        assert sorted(tar.getnames()) == ["Dockerfile", "requirements.txt", "run_setup.py", "setup_commands.json"]
        assert tar.extractfile("requirements.txt").read() == b"PyJWT==1.7.1\npytest==8.3.4\n"
    second = backend.prepare(SPEC, 60)
    assert second.image.cached is True and second.image.key == first.image.key
    assert docker.verbs().count("build") == 1 and "pull" not in docker.verbs()


def test_cache_key_covers_every_input():
    base = cache_key(DIGEST, SPEC)
    assert base == cache_key(DIGEST, EnvironmentSpec(SPEC.image, None, SPEC.platform, tuple(reversed(SPEC.requirements))))
    others = [
        cache_key("sha256:" + "c" * 64, SPEC),
        cache_key(DIGEST, EnvironmentSpec(SPEC.image, None, "linux/amd64", SPEC.requirements)),
        cache_key(DIGEST, EnvironmentSpec(SPEC.image, None, SPEC.platform, ("PyJWT==2.10.1", "pytest==8.3.4"))),
        cache_key(DIGEST, EnvironmentSpec(SPEC.image, None, SPEC.platform, SPEC.requirements, (("true",),))),
        cache_key(DIGEST, SPEC, b"changed recipe"),
    ]
    assert len({base, *others}) == 6


def test_missing_or_wrong_platform_base_is_pulled_by_digest():
    docker = ScriptedDocker(base=False)
    outcome = DockerBackend(run=docker).prepare(EnvironmentSpec(SPEC.image, DIGEST, SPEC.platform, SPEC.requirements), 60)
    pull = next(c for c in docker.calls if c[0] == "pull")
    assert pull[-1] == f"{SPEC.image}@{DIGEST}" and "linux/arm64" in pull and outcome.image.base_digest == DIGEST
    amd = ScriptedDocker()
    amd.images[SPEC.image] = ScriptedDocker.base("amd64")
    DockerBackend(run=amd).prepare(SPEC, 60)
    assert "pull" in amd.verbs()


def test_failed_or_timed_out_build_returns_no_image():
    for build in ((1, "", "ERROR: No matching distribution found for PyJWT==1.7.1"), (None, "", "")):
        outcome = DockerBackend(run=ScriptedDocker(build=build)).prepare(SPEC, 60)
        assert outcome.image is None and outcome.result.exit_code is build[0]


def test_harness_problems_are_backend_errors(tmp_path):
    with pytest.raises(BackendError) as info:
        DockerBackend(run=ScriptedDocker(daemon=False)).prepare(SPEC, 60)
    assert info.value.category == "docker_unavailable"
    with pytest.raises(BackendError) as info:
        DockerBackend(run=ScriptedDocker(), recipe_dir=tmp_path).prepare(SPEC, 60)
    assert info.value.category == "missing_artifact"
    with pytest.raises(BackendError):
        DockerBackend(docker=str(tmp_path / "no-such-docker")).server_version()


def test_failed_start_still_removes_the_container():
    docker = ScriptedDocker(run_exit=125)
    with pytest.raises(BackendError) as info:
        DockerBackend(run=docker).open(IMAGE, Limits(), 10)
    assert info.value.category == "container_start" and docker.containers == set() and "rm" in docker.verbs()


def test_close_removes_verifies_and_is_idempotent():
    docker = ScriptedDocker()
    session = DockerBackend(run=docker).open(IMAGE, Limits(), 10)
    report = session.close()
    assert report.removed and report.verified and docker.containers == set()
    assert session.close() is report and docker.verbs().count("rm") == 1
    with pytest.raises(BackendError):
        session.exec(["true"], timeout_s=1)


def test_unverified_cleanup_is_reported():
    docker = ScriptedDocker(sticky=True)
    report = DockerBackend(run=docker).open(IMAGE, Limits(), 10).close()
    assert not report.verified and docker.verbs().count("rm") == 5


def test_exec_passes_argv_without_a_shell_and_detects_a_dead_container():
    docker = ScriptedDocker(exec=(3, "out", "err"))
    session = DockerBackend(run=docker).open(IMAGE, Limits(), 10)
    result = session.exec(["python", "-c", "print('$HOME; x')"], timeout_s=5, env={"A": "b"}, stdin=b"in")
    assert (result.exit_code, result.stdout, result.argv[0]) == (3, "out", "python")
    call = next(c for c in docker.calls if c[0] == "exec")
    assert call == ["exec", "--interactive", "--workdir", "/work", "--env", "A=b", session.name, "python", "-c", "print('$HOME; x')"]
    docker.dead = True
    with pytest.raises(BackendError) as info:
        session.exec(["true"], timeout_s=5)
    assert info.value.category == "container_lost"


def test_put_archive_failure_and_read_file():
    bad = DockerBackend(run=ScriptedDocker(exec=(2, "", "tar: broken"))).open(IMAGE, Limits(), 10)
    with pytest.raises(BackendError) as info:
        bad.put_archive(b"", "/work")
    assert info.value.category == "copy_failed" and bad.read_file("/x") is None
    good = DockerBackend(run=ScriptedDocker(exec=(0, b"\xff\x00raw", ""))).open(IMAGE, Limits(), 10)
    assert good.read_file("/x") == b"\xff\x00raw"


def test_run_process_captures_bounds_and_kills():
    result, raw = run_process([sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read()*2)"], timeout_s=10, stdin=b"ab")
    assert (result.exit_code, result.stdout, raw) == (0, "abab", b"abab")
    big, raw = run_process([sys.executable, "-c", "print('x'*300000 + 'END')"], timeout_s=10, max_output=1000)
    assert big.truncated and len(raw) == 1000 and big.stdout.endswith("END\n")
    slow, _ = run_process([sys.executable, "-c", "import time; print('hi', flush=True); time.sleep(60)"], timeout_s=0.5)
    assert slow.timed_out and slow.exit_code is None and slow.duration_s < 10


def test_tar_directory_keeps_links_and_drops_git(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("secret")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "a.py").write_text("x = 1\n")
    (tmp_path / "link").symlink_to("/etc/passwd")
    os.mkfifo(tmp_path / "pipe")
    with tarfile.open(fileobj=io.BytesIO(tar_directory(tmp_path))) as tar:
        assert sorted(tar.getnames()) == ["app", "app/a.py", "link"]
        assert tar.getmember("link").issym() and tar.getmember("app/a.py").uid == 0


def test_recipe_is_static_and_unprivileged():
    text = (env.DEFAULT_RECIPE_DIR / "Dockerfile").read_text()
    assert "USER 10001:10001" in text and "ARG BASE_IMAGE" in text and "{{" not in text
    assert not any(line.startswith("ADD ") for line in text.splitlines())


def test_archive_hash_depends_on_content_not_timestamps(tmp_path):
    import os

    from molt.verification.environment import tar_directory

    archives = []
    for name, stamp in (("a", 1_000_000_000), ("b", 1_600_000_000)):
        root = tmp_path / name
        root.mkdir()
        (root / "probe.py").write_text("print(1)\n")
        os.utime(root / "probe.py", (stamp, stamp))
        archives.append(tar_directory(root))
    assert archives[0] == archives[1]
