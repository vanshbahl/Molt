"""Arm F: a pinned official or expert codemod, or an explicit "not available".

The configuration is data. An unavailable comparator is recorded with the
evidence of the search and gets no score, invented or otherwise. An available
tool must report exactly the pinned version before it may run.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Callable, Mapping, Union

from ..benchmark.records import sha256_json
from ..verifier import sanitized_env
from .base import ArmResult, make_patch, source_scope

EXPERT_SCHEMA = "molt.expert_config.v1"
TAIL = 2000


class ExpertConfigError(ValueError):
    pass


class ExpertToolError(RuntimeError):
    """The pinned tool could not be started or is not the pinned version."""


def load_expert_config(source: Union[str, Path, dict]) -> dict:
    data = source if isinstance(source, dict) else json.loads(Path(source).read_text(encoding="utf-8"))
    if data.get("schema") != EXPERT_SCHEMA or not data.get("migration_id"):
        raise ExpertConfigError(f"not a {EXPERT_SCHEMA} file with a migration_id")
    if data.get("available") is False:
        if not data.get("reason") or not data.get("evidence"):
            raise ExpertConfigError("an unavailable comparator needs a reason and the search evidence")
    elif data.get("available") is True:
        missing = [k for k in ("tool", "version", "version_command", "command", "provenance") if not data.get(k)]
        if missing:
            raise ExpertConfigError(f"an available comparator needs {missing}")
        for key in ("version_command", "command"):
            if not isinstance(data[key], list) or not all(isinstance(a, str) for a in data[key]):
                raise ExpertConfigError(f"{key} must be an argv list; no shell is used")
    else:
        raise ExpertConfigError("available must be true or false")
    return data


def _run(argv, cwd, timeout_s):
    return subprocess.run(argv, cwd=cwd, env=sanitized_env(), capture_output=True, text=True, timeout=timeout_s)


def _snapshot(repo: Path) -> dict:
    """Every regular file except VCS metadata: a tool edit anywhere stays visible
    in the patch, so the shared policy check can reject it."""
    out = {}
    for path in sorted(Path(repo).rglob("*")):
        rel = path.relative_to(repo)
        if ".git" in rel.parts or "__pycache__" in rel.parts or path.is_symlink() or not path.is_file():
            continue
        out[rel.as_posix()] = path.read_bytes()
    return out


class ExpertArm:
    uses_model = False

    def __init__(self, config_by_migration: Mapping[str, Union[str, Path, dict]], *, timeout_s: float = 600,
                 runner: Callable = _run):
        self.configs = {m: load_expert_config(c) for m, c in config_by_migration.items()}
        for mid, data in self.configs.items():
            if data["migration_id"] != mid:
                raise ExpertConfigError(f"configuration for {data['migration_id']!r} was given for {mid!r}")
        self.timeout_s = timeout_s
        self._run = runner

    def fingerprint(self) -> dict:
        return {"arm": "F", "timeout_s": self.timeout_s,
                "configs": {m: sha256_json(c) for m, c in sorted(self.configs.items())}}

    def _check_version(self, config, repo) -> str:
        try:
            proc = self._run(config["version_command"], repo, self.timeout_s)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ExpertToolError(f"{config['tool']} could not report its version: {exc}") from exc
        reported = (proc.stdout + proc.stderr).strip()
        if proc.returncode != 0 or config["version"] not in reported.split():
            raise ExpertToolError(f"{config['tool']} {config['version']} is pinned, but the tool reported {reported[:200]!r}")
        return reported[:200]

    def run(self, manifest, repo, *, replicate, run_tests) -> ArmResult:
        config = self.configs.get(manifest["migration_id"])
        if config is None:
            return ArmResult(terminal_status="not_available",
                             provenance={"reason": "no expert configuration exists for this migration"})
        if not config["available"]:
            return ArmResult(terminal_status="not_available", provenance={
                "reason": config["reason"], "evidence": config["evidence"], "config_sha256": sha256_json(config)})
        provenance = {"tool": config["tool"], "version": config["version"], "config_sha256": sha256_json(config),
                      "version_output": self._check_version(config, repo)}
        files = source_scope(repo)
        argv = []
        for arg in config["command"]:
            argv += files if arg == "{files}" else [arg.replace("{repo}", str(repo))]
        before = _snapshot(repo)
        start = time.perf_counter()
        try:
            proc = self._run(argv, repo, self.timeout_s)
        except subprocess.TimeoutExpired:
            return ArmResult(terminal_status="timeout", application_s=round(time.perf_counter() - start, 6),
                             provenance={**provenance, "failure": f"the tool exceeded {self.timeout_s}s"})
        except OSError as exc:
            raise ExpertToolError(f"{config['tool']} could not be started: {exc}") from exc
        elapsed = round(time.perf_counter() - start, 6)
        provenance.update(exit_code=proc.returncode, stdout_tail=proc.stdout[-TAIL:], stderr_tail=proc.stderr[-TAIL:])
        patch = make_patch(before, _snapshot(repo))
        if proc.returncode not in config.get("ok_exit_codes", [0]):
            # The tool failed on this repository: a method failure, not infrastructure.
            return ArmResult(patch=patch, terminal_status="verification_failed", application_s=elapsed,
                             provenance={**provenance, "failure": "the tool exited with an unexpected status"})
        return ArmResult(patch=patch, application_s=elapsed, provenance=provenance)
