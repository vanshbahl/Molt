"""Typed, strict loading of ``molt.repo_manifest.v1`` repository manifests.

A manifest is reviewed input, but it still decides what runs and what may be
edited, so unknown keys, unpinned requirements, credentials in URLs and
inconsistent dependency pins are all rejected before anything executes.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Mapping, Optional, Union
from urllib.parse import urlsplit

import jsonschema

MANIFEST_SCHEMA_ID = "molt.repo_manifest.v1"
ENVIRONMENTS = ("old", "target")
PROBE_MOUNT = "/probe"
MAX_TIMEOUT_S = 7200

_ARGV = {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1, "pattern": r"^[^\x00]+\Z"}}
_PINS = {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "string"}}
_GLOBS = {"type": "array", "items": {"type": "string", "minLength": 1}}
_TEXT = {"type": "string", "minLength": 1}

MANIFEST_JSON_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema", "repo_id", "migration_id", "family_id", "partition", "url", "commit_sha", "license",
        "python", "platform", "image", "image_digest", "dependency", "requirements_old", "requirements_new",
        "setup_commands", "test_command", "probe_command", "expected_tests", "timeouts",
        "edit_allowlist", "edit_denylist", "notes",
    ],
    "properties": {
        "schema": {"const": MANIFEST_SCHEMA_ID},
        "repo_id": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z"},
        "migration_id": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z"},
        "family_id": _TEXT,
        "partition": {"enum": ["development", "held_out"]},
        "url": _TEXT,
        "commit_sha": {"type": "string", "pattern": r"^[0-9a-f]{40}\Z"},
        "license": _TEXT,
        "python": {"type": "string", "pattern": r"^3\.\d{1,2}\Z"},
        "platform": {"enum": ["linux/arm64", "linux/amd64"]},
        "image": _TEXT,
        "image_digest": {"type": ["string", "null"], "pattern": r"^sha256:[0-9a-f]{64}\Z"},
        "dependency": {
            "type": "object",
            "additionalProperties": False,
            "required": ["name", "old_version", "new_version"],
            "properties": {"name": _TEXT, "old_version": _TEXT, "new_version": _TEXT},
        },
        "requirements_old": _PINS,
        "requirements_new": _PINS,
        "setup_commands": {"type": "array", "items": _ARGV},
        "test_command": _ARGV,
        "probe_command": {"anyOf": [_ARGV, {"type": "null"}]},
        "expected_tests": {
            "anyOf": [
                {"type": "null"},
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["min_collected"],
                    "properties": {"min_collected": {"type": "integer", "minimum": 1}},
                },
            ]
        },
        "timeouts": {
            "type": "object",
            "additionalProperties": False,
            "required": ["install_s", "test_s"],
            "properties": {
                "install_s": {"type": "number", "exclusiveMinimum": 0, "maximum": MAX_TIMEOUT_S},
                "test_s": {"type": "number", "exclusiveMinimum": 0, "maximum": MAX_TIMEOUT_S},
            },
        },
        "edit_allowlist": {**_GLOBS, "minItems": 1},
        "edit_denylist": _GLOBS,
        "notes": {"type": ["string", "null"]},
    },
}

# "name==version" or "name[extra]==version". No ranges, wildcards, markers,
# URLs, local paths or pip options: each would make the closure unpinned.
_PIN = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)(\[[A-Za-z0-9._,-]+\])?==([A-Za-z0-9][A-Za-z0-9.!+_-]*)\Z")


class ManifestError(ValueError):
    """The manifest is not acceptable. ``issues`` lists every problem found."""

    def __init__(self, issues):
        self.issues = list(issues)
        super().__init__("; ".join(self.issues))


@dataclass(frozen=True)
class Dependency:
    name: str
    old_version: str
    new_version: str


@dataclass(frozen=True)
class Manifest:
    repo_id: str
    migration_id: str
    family_id: str
    partition: str
    url: str
    commit_sha: str
    license: str
    python: str
    platform: str
    image: str
    image_digest: Optional[str]
    dependency: Dependency
    requirements_old: tuple
    requirements_new: tuple
    setup_commands: tuple
    test_command: tuple
    probe_command: Optional[tuple]
    min_collected: Optional[int]
    install_timeout_s: float
    test_timeout_s: float
    edit_allowlist: tuple
    edit_denylist: tuple
    notes: Optional[str]

    def requirements(self, environment: str) -> tuple:
        _check_environment(environment)
        return self.requirements_old if environment == "old" else self.requirements_new

    def expected_version(self, environment: str) -> str:
        _check_environment(environment)
        return self.dependency.old_version if environment == "old" else self.dependency.new_version

    @property
    def image_setup_commands(self) -> tuple:
        """Setup commands baked into the cached image (they cannot see the repository)."""
        return tuple(c for c in self.setup_commands if not is_repo_scoped(c))

    @property
    def repo_setup_commands(self) -> tuple:
        """Setup commands run offline inside the disposable copy, before the tests."""
        return tuple(c for c in self.setup_commands if is_repo_scoped(c))


def is_repo_scoped(argv) -> bool:
    """A setup command refers to the checkout when an argument is ``.``, ``.[extra]`` or starts with ``./``."""
    return any(a == "." or a.startswith(("./", ".[")) for a in argv)


def _check_environment(environment: str) -> None:
    if environment not in ENVIRONMENTS:
        raise ValueError(f"environment must be one of {ENVIRONMENTS}, got {environment!r}")


def normalize_name(name: str) -> str:
    """PEP 503 project-name normalisation."""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_pin(requirement: str) -> tuple:
    """``"PyJWT[crypto]==2.10.1"`` -> ``("pyjwt", "2.10.1")``; raises ValueError when not an exact pin."""
    match = _PIN.match(requirement)
    if not match:
        raise ValueError(f"not an exact 'name==version' pin: {requirement!r}")
    return normalize_name(match.group(1)), match.group(3)


def _pin_issues(key: str, pins, name: str, version: str) -> list:
    issues, seen = [], {}
    for pin in pins:
        try:
            pkg, ver = parse_pin(pin)
        except ValueError as exc:
            issues.append(f"{key}: {exc}")
            continue
        if pkg in seen:
            issues.append(f"{key}: {pkg} is pinned more than once")
        seen[pkg] = ver
    wanted = normalize_name(name)
    if wanted not in seen:
        issues.append(f"{key}: does not pin the migrated dependency {name!r}")
    elif seen[wanted] != version:
        issues.append(f"{key}: pins {name}=={seen[wanted]} but dependency declares {version}")
    return issues


def _url_issues(url: str) -> list:
    try:
        parts = urlsplit(url)
        host, has_login = parts.hostname, bool(parts.username or parts.password)
    except ValueError as exc:
        return [f"url: {exc}"]
    issues = []
    if parts.scheme != "https" or not host:
        issues.append("url: must be an https:// repository URL")
    if has_login:
        issues.append("url: must not contain credentials")
    if parts.query or parts.fragment:
        issues.append("url: must not contain a query string or fragment")
    return issues


def _glob_issues(key: str, patterns) -> list:
    issues = []
    for pattern in patterns:
        if pattern.startswith("/") or "\\" in pattern or ".." in PurePosixPath(pattern).parts:
            issues.append(f"{key}: glob must be repository-relative POSIX without '..': {pattern!r}")
    return issues


def _semantic_issues(data: Mapping) -> list:
    dep = data["dependency"]
    issues = _url_issues(data["url"])
    issues += [f"timeouts.{k}: must be finite" for k, v in data["timeouts"].items() if not math.isfinite(v)]
    expected_image = f"python:{data['python']}-slim-bookworm"
    if data["image"] != expected_image:
        issues.append(f"image: must be the official base image {expected_image!r}, got {data['image']!r}")
    if int(data["python"].split(".")[1]) < 8:
        issues.append("python: 3.8 or newer is required (the harness reads installed versions with importlib.metadata)")
    if dep["old_version"] == dep["new_version"]:
        issues.append("dependency: old_version and new_version are identical")
    issues += _pin_issues("requirements_old", data["requirements_old"], dep["name"], dep["old_version"])
    issues += _pin_issues("requirements_new", data["requirements_new"], dep["name"], dep["new_version"])
    issues += _glob_issues("edit_allowlist", data["edit_allowlist"])
    issues += _glob_issues("edit_denylist", data["edit_denylist"])
    return issues


def parse_manifest(data: Mapping) -> Manifest:
    """Validate a manifest dict and return the typed form; raises :class:`ManifestError`."""
    validator = jsonschema.Draft202012Validator(MANIFEST_JSON_SCHEMA)
    issues = [
        f"{'.'.join(str(p) for p in err.absolute_path) or '(root)'}: {err.message}"
        for err in sorted(validator.iter_errors(data), key=lambda e: [str(p) for p in e.absolute_path])
    ]
    if not issues:
        issues = _semantic_issues(data)
    if issues:
        raise ManifestError(issues)
    probe, expected = data["probe_command"], data["expected_tests"]
    return Manifest(
        repo_id=data["repo_id"], migration_id=data["migration_id"], family_id=data["family_id"],
        partition=data["partition"], url=data["url"], commit_sha=data["commit_sha"], license=data["license"],
        python=data["python"], platform=data["platform"], image=data["image"], image_digest=data["image_digest"],
        dependency=Dependency(**data["dependency"]),
        requirements_old=tuple(data["requirements_old"]), requirements_new=tuple(data["requirements_new"]),
        setup_commands=tuple(tuple(c) for c in data["setup_commands"]),
        test_command=tuple(data["test_command"]), probe_command=None if probe is None else tuple(probe),
        min_collected=None if expected is None else expected["min_collected"],
        install_timeout_s=float(data["timeouts"]["install_s"]), test_timeout_s=float(data["timeouts"]["test_s"]),
        edit_allowlist=tuple(data["edit_allowlist"]), edit_denylist=tuple(data["edit_denylist"]),
        notes=data["notes"],
    )


def load_manifest_dict(path: Union[str, Path]) -> dict:
    """Read and validate a manifest file, returning the plain dict (the shape ``verify`` takes)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestError([f"{path}: {exc}"]) from exc
    parse_manifest(data)
    return data


def load_manifest(path: Union[str, Path]) -> Manifest:
    return parse_manifest(load_manifest_dict(path))
