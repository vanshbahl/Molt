"""Run a verification command against a transformed copy of a repository.

The command runs without a shell, in the copy's root, with a timeout and an
environment stripped of credential-like variables. This is the M1 local
verifier, not the Phase 4 container harness.

An editable install or a path setting can make Python import the original,
untransformed tree instead. Search paths that lead there are redirected to
the copy, and a run that still executes code from it is an ``error``, never a
pass (``_GUARD``; its limits are listed in DOCS/ENGINE.md).
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional

from .models import Verification
from .parser import ALWAYS_EXCLUDED, is_environment

SECRET_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSW|CREDENTIAL)", re.IGNORECASE)
TAIL_CHARS = 4000


def sanitized_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not SECRET_NAME.search(k)}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["MOLT_NO_NETWORK"] = "1"
    return env


def resolve_command(command, cwd: Path) -> list:
    """Make a relative executable path absolute w.r.t. the caller's cwd, since
    the command itself runs inside the temporary copy."""
    argv = list(command)
    if argv and os.sep in argv[0] and not os.path.isabs(argv[0]):
        argv[0] = os.path.abspath(os.path.join(cwd, argv[0]))  # not resolve(): keep venv symlinks
    return argv


def copy_repo(src: Path, dst: Path) -> None:
    """Copy everything a build or test may need: all but version control,
    caches, installed packages and environments. ``build/`` and ``env/``
    directories that are not environments are part of the repository."""

    def ignored(directory: str, names: list) -> list:
        return [n for n in names if n in ALWAYS_EXCLUDED or is_environment(Path(directory) / n)]

    shutil.copytree(src, dst, symlinks=True, ignore=ignored)


# Installed as ``sitecustomize`` for every Python process of the command. It
# runs once ``.pth`` files (editable installs) have extended sys.path. Written
# for any Python 3, because the command may use another interpreter.
_GUARD = """\
import os, sys

ORIGINAL, COPY, REPORT = {original!r}, {copy!r}, {report!r}
HERE = os.path.dirname(os.path.abspath(__file__))


def in_copy(path):
    # The copy's counterpart of a path in the original tree, if it has one.
    # Paths without one (an environment inside the repository) are not source.
    path = os.path.realpath(path)
    if path != ORIGINAL and not path.startswith(ORIGINAL + os.sep):
        return None
    counterpart = COPY + path[len(ORIGINAL):]
    return counterpart if os.path.exists(counterpart) else None


def check(path, reported=set()):
    if isinstance(path, str) and os.path.isabs(path) and path not in reported and in_copy(path):
        reported.add(path)
        with open(REPORT, "a") as handle:
            handle.write(ascii(path) + "\\n")


def audit(event, args):
    if event == "exec":
        check(getattr(args[0], "co_filename", None))
    elif event == "import":  # carries a file name for extension modules only
        check(args[1])


def at_exit():
    for module in list(sys.modules.values()):
        check(getattr(module, "__file__", None))


sys.path[:] = [in_copy(p) or p if os.path.isabs(p) else p for p in sys.path if os.path.abspath(p or os.curdir) != HERE]
if hasattr(sys, "addaudithook"):
    sys.addaudithook(audit)
else:
    import atexit
    atexit.register(at_exit)

from importlib.machinery import PathFinder
spec = PathFinder.find_spec("sitecustomize", sys.path)  # the environment's own, which this one hides
if spec is not None and spec.loader is not None:
    from importlib.util import module_from_spec
    spec.loader.exec_module(module_from_spec(spec))
"""


def _guard_environment(env: dict, original: Path, workdir: Path, guard_dir: Path) -> Path:
    """Set up ``env`` so that Python uses the copy; returns the file that will
    list the original's files that were executed regardless."""
    original, workdir, guard_dir = (os.path.realpath(p) for p in (original, workdir, guard_dir))
    report = os.path.join(guard_dir, "report.txt")
    source = _GUARD.format(original=original, copy=workdir, report=report)
    Path(guard_dir, "sitecustomize.py").write_text(source, encoding="utf-8")
    inherited = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]  # the guard redirects these too
    env["PYTHONPATH"] = os.pathsep.join([guard_dir, *inherited])
    return Path(report)


def _original_was_used(result: Verification, report: Path) -> Verification:
    try:
        files = sorted(set(report.read_text(encoding="utf-8").splitlines()))
    except OSError:
        return result
    note = (f"molt: the command executed {len(files)} file(s) of the original repository instead of the transformed copy, so it did not "
            f"test the change: {', '.join(files[:5])}. Look for an editable install or an absolute path to the repository.")
    stderr = "\n".join(filter(None, [result.stderr_tail[-max(1, TAIL_CHARS - len(note) - 1):], note]))
    return Verification(result.command, "error", result.exit_code, result.duration_s, result.stdout_tail, stderr)


def _tail(output) -> str:
    """The end of captured output; undecodable bytes become U+FFFD."""
    text = (output or b"").decode("utf-8", "replace").replace("\r\n", "\n")
    return text if len(text) <= TAIL_CHARS else "…" + text[-TAIL_CHARS:]


def _kill_group(proc: subprocess.Popen) -> None:
    """Kill the command and everything it started. A surviving grandchild
    would keep the output pipes open and block past the timeout."""
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:  # pragma: no cover - Windows
            proc.kill()
    except (ProcessLookupError, PermissionError):
        proc.kill()


def run_verification(command, workdir: Path, timeout_s: float = 300, original: Optional[Path] = None) -> Verification:
    """Run ``command`` in ``workdir``. If ``original`` names the repository that
    ``workdir`` was copied from, a run that executed the original's code is an
    ``error``."""
    env = sanitized_env()
    if original is None:
        return _run(command, workdir, timeout_s, env)
    with tempfile.TemporaryDirectory(prefix="molt-guard-") as tmp:
        report = _guard_environment(env, original, workdir, Path(tmp))
        return _original_was_used(_run(command, workdir, timeout_s, env), report)


def _run(command, workdir: Path, timeout_s: float, env: dict) -> Verification:
    argv = list(command)
    start = time.perf_counter()

    def elapsed() -> float:
        return round(time.perf_counter() - start, 3)

    try:
        proc = subprocess.Popen(
            argv, cwd=workdir, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )
    except (OSError, ValueError) as exc:
        return Verification(argv, "error", None, elapsed(), "", str(exc))
    with proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            stdout, stderr = proc.communicate()
            note = f"timed out after {timeout_s}s"
            return Verification(argv, "timeout", None, elapsed(), _tail(stdout), "\n".join(filter(None, [_tail(stderr), note])))
        except BaseException:
            _kill_group(proc)
            raise
    return Verification(
        argv, "pass" if proc.returncode == 0 else "fail", proc.returncode, elapsed(), _tail(stdout), _tail(stderr)
    )
