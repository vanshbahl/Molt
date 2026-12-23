"""Method freeze: hashes of everything that may not change before held-out runs.

The manifest binds the engine source, container recipe, rules, prompts, evidence, baseline
patterns, exemplar, budgets, seeds and per-arm configuration to one dataset
freeze and one protocol version. ``method_freeze_issues`` re-verifies all of it
and runs before every held-out assignment.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Mapping, Optional, Sequence, Union

from ..verification.environment import RECIPE_FILES
from .dataset import FREEZE_NAME, DatasetError, dataset_freeze_issues, self_hash_ok, write_once
from .records import ARMS, sha256_file, sha256_json

METHOD_SCHEMA = "molt.method_freeze.v1"

# Every role needs files or an explicit reason for having none.
FILE_ROLES = ("initial_rules", "repaired_rules", "evidence", "prompts", "exemplar", "regex_patterns", "expert_configs")
CONFIG_KEYS = ("model", "budgets", "cache_policy", "repair_cap", "ablation", "bootstrap_seed")
# Analysis output can be corrected after the freeze without changing any run.
UNFROZEN_SOURCE = ("reporting",)


def source_hashes(repo_root: Union[str, Path]) -> dict:
    """Hashes of the ``molt`` package source, except the report renderer, and of
    the recipe that builds the verification image."""
    root = Path(repo_root)
    package = root / "src" / "molt"
    out = {}
    for path in sorted(package.rglob("*")):
        rel = path.relative_to(package)
        if path.suffix not in (".py", ".json") or "__pycache__" in rel.parts or rel.parts[0] in UNFROZEN_SOURCE:
            continue
        out[path.relative_to(root).as_posix()] = sha256_file(path)
    for name in RECIPE_FILES:
        if (root / "containers" / name).is_file():
            out[f"containers/{name}"] = sha256_file(root / "containers" / name)
    return out


def _arm_entries(arms: Mapping[str, object], replicates: Mapping[str, int]) -> dict:
    out = {}
    for name in sorted(arms):
        fingerprint = arms[name].fingerprint()
        out[name] = {"replicates": replicates[name], "fingerprint": fingerprint,
                     "fingerprint_sha256": sha256_json(fingerprint)}
    return out


def build_method_freeze(*, repo_root: Union[str, Path], dataset_dir: Union[str, Path], protocol_path: Union[str, Path],
                        engine_commit: str, arms: Mapping[str, object], replicates: Mapping[str, int], run_seed: int,
                        files: Mapping[str, Sequence[str]], omissions: Mapping[str, str], config: Mapping[str, object],
                        created_at: str) -> dict:
    """Assemble the manifest. ``files`` maps each role to repo-relative paths;
    a role without files must appear in ``omissions`` with a reason."""
    root = Path(repo_root)
    issues = [f"dataset: {i}" for i in dataset_freeze_issues(dataset_dir, protocol_path)]
    unknown = sorted((set(files) | set(omissions)) - set(FILE_ROLES)) + sorted(set(arms) - set(ARMS))
    if unknown:
        issues.append(f"unknown file roles or arms: {unknown}")
    for role in FILE_ROLES:
        if not files.get(role) and not omissions.get(role):
            issues.append(f"{role}: give the files or a reason for omitting them")
    for key in CONFIG_KEYS:
        if config.get(key) is None:
            issues.append(f"config.{key} is not set")
    if not arms:
        issues.append("no arm is configured")
    if sorted(arms) != sorted(replicates) or any(not isinstance(n, int) or n < 1 for n in replicates.values()):
        issues.append("replicates must give a positive count for exactly the configured arms")
    absent = [f"containers/{name}" for name in RECIPE_FILES if not (root / "containers" / name).is_file()]
    if absent:
        issues.append(f"the container recipe is missing: {absent}")
    if not engine_commit:
        issues.append("engine_commit is empty")
    hashed = {}
    for role, paths in files.items():
        for rel in paths:
            if (root / rel).is_file():
                hashed.setdefault(role, {})[rel] = sha256_file(root / rel)
            else:
                issues.append(f"{role}: {rel} does not exist")
    if issues:
        raise DatasetError(issues)
    freeze = json.loads((Path(dataset_dir) / FREEZE_NAME).read_text(encoding="utf-8"))
    manifest = {
        "schema": METHOD_SCHEMA, "created_at": created_at, "engine_commit": engine_commit,
        "protocol_sha256": sha256_file(protocol_path), "dataset_freeze_sha256": freeze["freeze_sha256"],
        "run_seed": run_seed, "arms": _arm_entries(arms, replicates), "source": source_hashes(root),
        "files": hashed, "omissions": dict(omissions), "config": dict(config),
    }
    manifest["freeze_sha256"] = sha256_json(manifest)
    return manifest


def freeze_method(path: Union[str, Path], **kwargs) -> dict:
    manifest = build_method_freeze(**kwargs)
    write_once(path, manifest)
    return manifest


def method_freeze_issues(path: Union[str, Path], *, repo_root: Union[str, Path], dataset_dir: Union[str, Path],
                         protocol_path: Union[str, Path], arms: Optional[Mapping[str, object]] = None,
                         replicates: Optional[Mapping[str, int]] = None, run_seed: Optional[int] = None) -> list:
    """Every difference between the frozen method and the current state."""
    path, root = Path(path), Path(repo_root)
    out = [f"dataset: {i}" for i in dataset_freeze_issues(dataset_dir, protocol_path)]
    if not path.is_file():
        return out + ["the method freeze does not exist"]
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return out + [f"the method freeze is not valid JSON: {exc}"]
    if not isinstance(manifest, dict) or manifest.get("schema") != METHOD_SCHEMA:
        return out + [f"the method freeze is not a {METHOD_SCHEMA} manifest"]
    if not self_hash_ok(manifest):
        return out + ["the method freeze was modified after it was written"]
    if sha256_file(protocol_path) != manifest["protocol_sha256"]:
        out.append("the protocol differs from the frozen one")
    dataset_freeze = Path(dataset_dir) / FREEZE_NAME
    if dataset_freeze.is_file():
        current = json.loads(dataset_freeze.read_text(encoding="utf-8")).get("freeze_sha256")
        if current != manifest["dataset_freeze_sha256"]:
            out.append("the method was frozen against a different dataset freeze")
    now = source_hashes(root)
    changed = sorted(k for k in set(now) | set(manifest["source"]) if now.get(k) != manifest["source"].get(k))
    if changed:
        out.append(f"source changed after the freeze: {changed}")
    for role, entries in manifest["files"].items():
        for rel, digest in entries.items():
            if not (root / rel).is_file():
                out.append(f"{role}: {rel} is missing")
            elif sha256_file(root / rel) != digest:
                out.append(f"{role}: {rel} changed after the freeze")
    if arms is not None:
        if sorted(arms) != sorted(manifest["arms"]):
            out.append(f"configured arms {sorted(arms)} differ from the frozen arms {sorted(manifest['arms'])}")
        for name in sorted(set(arms) & set(manifest["arms"])):
            if sha256_json(arms[name].fingerprint()) != manifest["arms"][name]["fingerprint_sha256"]:
                out.append(f"arm {name}: configuration differs from the frozen one")
    if replicates is not None and dict(replicates) != {k: v["replicates"] for k, v in manifest["arms"].items()}:
        out.append("replicate counts differ from the frozen ones")
    if run_seed is not None and run_seed != manifest["run_seed"]:
        out.append("the run-order seed differs from the frozen one")
    return out
