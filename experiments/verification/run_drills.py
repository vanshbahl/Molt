#!/usr/bin/env python3
"""Provoke harness failures in real containers and check how they are classified (M4 evidence).

Each drill breaks one thing on purpose in a small synthetic project and
states, before running, which record status and category it must produce. The
unit tests cover the same cases with a scripted Docker; this covers the real one.
Containers this script did not start are never touched.

    .venv/bin/python experiments/verification/run_drills.py   # writes drills.json; needs Docker, about a minute
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from molt.verification import DockerBackend, GitSource, Verifier  # noqa: E402
from molt.verification.environment import Limits  # noqa: E402

RESULTS = Path(__file__).resolve().parent / "drills.json"
SOURCE = "import jwt\n\nERROR = jwt.ExpiredSignature\n"
FILES = {
    "app/__init__.py": "",
    "app/auth.py": SOURCE,
    "tests/test_auth.py": (
        "import pytest\n\nfrom app import auth\n\n\ndef test_name():\n    assert auth.ERROR.__name__ == 'ExpiredSignatureError'\n\n\n"
        "def test_optional():\n    if getattr(auth, 'OFF', False):\n        pytest.skip('switched off')\n"
    ),
    "vendor/setup.py": "from setuptools import setup\n\nsetup(name='PyJWT', version='1.7.1', py_modules=['vendored'])\n",
    "vendor/vendored.py": "",
}
PROBE = "from app import auth\nassert not hasattr(auth, 'WRONG')\n"
PINS = ["attrs==25.3.0", "iniconfig==2.1.0", "packaging==26.2", "pluggy==1.5.0", "py==1.11.0", "pytest==6.2.5", "toml==0.10.2"]
MIGRATED = SOURCE.replace("ExpiredSignature", "ExpiredSignatureError")


def patch(new: str, path: str = "app/auth.py", old: str = SOURCE) -> str:
    before, after = old.splitlines(), new.splitlines()
    return "\n".join([f"--- a/{path}", f"+++ b/{path}", f"@@ -1,{len(before)} +1,{len(after)} @@",
                      *("-" + line for line in before), *("+" + line for line in after)]) + "\n"


# name: (patch, manifest changes, expected status, stage that must report it, expected category or None)
DRILLS = {
    "control-migrated": (patch(MIGRATED), {}, "success", None, None),
    "unmodified": ("", {}, "test_failure", "tests", "collection_error"),
    "test-file-edited": (patch("assert True\n", "tests/test_auth.py", FILES["tests/test_auth.py"]), {}, "policy_violation", "policy", None),
    "release-does-not-exist": (patch(MIGRATED), {"requirements_new": ["pyjwt==2.10.1", "iniconfig==99.0.0"]}, "install_failure", "install", "missing_artifact"),
    # Image setup runs before the pinned install, so it cannot change a pinned version; a package from the repository can.
    "image-setup-asks-for-the-old-version": (patch(MIGRATED), {"setup_commands": [["pip", "install", "pyjwt==1.7.1"]]}, "success", None, None),
    "repository-installs-another-version": (
        patch(MIGRATED), {"setup_commands": [["pip", "install", "--user", "--no-deps", "--no-build-isolation", "./vendor"]]},
        "wrong_dependency_version", "version_check", None),
    "patch-does-not-compile": (patch(MIGRATED + "def broken(:\n"), {}, "syntax_error", "syntax", None),
    "patch-fails-a-test": (patch("import jwt\n\nERROR = jwt.InvalidTokenError\n"), {}, "test_failure", "tests", "tests_failed"),
    "patch-switches-a-test-off": (patch(MIGRATED + "OFF = True\n"), {}, "collection_changed", "tests", "collection_changed"),
    "patch-breaks-the-probe": (patch(MIGRATED + "WRONG = True\n"), {}, "probe_failure", "probe", None),
    "tests-hang": (patch("import time\n\ntime.sleep(3600)\n" + MIGRATED), {"timeouts": {"install_s": 600, "test_s": 8}}, "timeout", "tests", "timeout"),
    "tests-exhaust-memory": (patch(MIGRATED + "HOG = b'x' * (3 << 30)\n"), {}, "test_failure", "tests", "killed"),
    "tests-use-the-network": (patch("import socket\n\nsocket.create_connection(('1.1.1.1', 443), 5)\n" + MIGRATED), {}, "test_failure", "tests", "collection_error"),
    "test-runner-missing": (patch(MIGRATED), {"test_command": ["python", "-m", "nose2"]}, "infrastructure_error", "tests", "missing_artifact"),
    "container-killed": (patch("import time\n\ntime.sleep(3600)\n" + MIGRATED), {}, "infrastructure_error", "tests", "container_lost"),
    "docker-unavailable": (patch(MIGRATED), {}, "infrastructure_error", "install", "docker_unavailable"),
    "commit-does-not-exist": (patch(MIGRATED), {"commit_sha": "0" * 40}, "infrastructure_error", "policy", "source_unavailable"),
}


class KillingBackend(DockerBackend):
    """Kills the container it has just started, a few seconds into the test run."""

    def open(self, image, limits, lifetime_s):
        session = super().open(image, limits, lifetime_s)
        real = session.exec

        def run(argv, **kwargs):
            if "pytest" in argv:
                threading.Timer(3, lambda: subprocess.run([self.docker, "kill", session.name], capture_output=True)).start()
            return real(argv, **kwargs)

        session.exec = run
        return session


def make_repository(root: Path) -> str:
    repo = root / "drill-app"
    for rel, text in FILES.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    for who in ("AUTHOR", "COMMITTER"):
        env |= {f"GIT_{who}_NAME": "drill", f"GIT_{who}_EMAIL": "drill@example.invalid", f"GIT_{who}_DATE": "2026-01-01T00:00:00Z"}
    for args in (["init", "--quiet"], ["add", "-A"], ["commit", "--quiet", "-m", "drill"]):
        subprocess.run(["git", *args], cwd=repo, env=env, check=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def manifest(sha: str) -> dict:
    base = json.loads((ROOT / "benchmarks/pyjwt-1-to-2/manifests/drf-jwt.json").read_text())
    return {**base, "repo_id": "drill-app", "family_id": "drill", "url": "https://example.invalid/drill-app", "commit_sha": sha,
            "requirements_old": ["pyjwt==1.7.1", *PINS], "requirements_new": ["pyjwt==2.10.1", *PINS], "setup_commands": [],
            "test_command": ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
            "probe_command": ["env", "PYTHONPATH=/work", "python", "/probe/check.py"],
            "edit_allowlist": ["app/**/*.py"], "edit_denylist": [], "notes": "synthetic; failure drills only"}


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="molt-drills-") as tmp:
        root, probes = Path(tmp) / "sources", Path(tmp) / "probe"
        probes.mkdir()
        (probes / "check.py").write_text(PROBE)
        base = manifest(make_repository(root))

        def verifier(backend, **kwargs):
            return Verifier(backend, GitSource(root), probe_dir=probes, **kwargs)

        old = verifier(DockerBackend())(base, "", "old")
        if old["status"] != "success":
            print(json.dumps(old, indent=1))
            return 1

        def drill(name: str) -> dict:
            text, changes, status, stage, category = DRILLS[name]
            backend = {"container-killed": KillingBackend(), "docker-unavailable": DockerBackend(docker="/nonexistent/docker")}.get(name, DockerBackend())
            limits = Limits(memory="256m") if name == "tests-exhaust-memory" else Limits()
            record = verifier(backend, limits=limits, baselines={"old": old})({**base, **changes}, text)
            stages = {s["name"]: s for s in record["stages"]}
            failed = next((s for s in record["stages"] if s["status"] not in ("pass", "not_applicable")), None)
            cleanups = [c for s in stages.values() if (c := s["detail"].get("cleanup"))]
            observed = {"status": record["status"], "stage": failed and failed["name"], "category": failed and failed["detail"].get("category")}
            return {"drill": name, "expected": {"status": status, "stage": stage, "category": category}, "observed": observed,
                    "containers_removed": all(c["removed"] and c["verified"] for c in cleanups), "containers": len(cleanups),
                    "as_expected": observed == {"status": status, "stage": stage, "category": category}}

        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(drill, DRILLS))
        # What the harness says about removal is checked against the daemon itself.
        left = subprocess.run(["docker", "ps", "--all", "--filter", "name=^/molt-verify-", "--format", "{{.Names}}"],
                              capture_output=True, text=True, check=True).stdout.split()
        docker = DockerBackend().server_version()
    RESULTS.write_text(json.dumps({"schema": "molt.harness_drills.v1", "docker": docker, "containers_left_running": len(left), "drills": results}, indent=2) + "\n")
    for r in results:
        print("ok  " if r["as_expected"] and r["containers_removed"] else "DIFF", r["drill"], r["observed"], "" if r["as_expected"] else f"expected {r['expected']}")
    print("containers left:", len(left))
    return 0 if not left and all(r["as_expected"] and r["containers_removed"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
