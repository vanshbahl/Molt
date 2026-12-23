"""Strict validation of molt.repo_manifest.v1. All manifests here are synthetic."""

import copy
import json

import pytest

from molt.verification.manifest import ManifestError, load_manifest, normalize_name, parse_manifest, parse_pin

MANIFEST = {
    "schema": "molt.repo_manifest.v1", "repo_id": "synthetic-app", "migration_id": "pyjwt-1-to-2",
    "family_id": "synthetic", "partition": "development", "url": "https://example.invalid/synthetic/app",
    "commit_sha": "a" * 40, "license": "MIT", "python": "3.8", "platform": "linux/arm64",
    "image": "python:3.8-slim-bookworm", "image_digest": None,
    "dependency": {"name": "PyJWT", "old_version": "1.7.1", "new_version": "2.10.1"},
    "requirements_old": ["PyJWT==1.7.1", "pytest==8.3.4"], "requirements_new": ["pyjwt[crypto]==2.10.1", "pytest==8.3.4"],
    "setup_commands": [], "test_command": ["python", "-m", "pytest", "-q"], "probe_command": None,
    "expected_tests": {"min_collected": 3}, "timeouts": {"install_s": 300, "test_s": 60},
    "edit_allowlist": ["app/**/*.py"], "edit_denylist": [], "notes": "synthetic",
}


def edited(path, value):
    data = copy.deepcopy(MANIFEST)
    target = data
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return data


def test_valid_manifest_is_typed(tmp_path):
    path = tmp_path / "m.json"
    path.write_text(json.dumps(MANIFEST))
    m = load_manifest(path)
    assert m.min_collected == 3 and m.test_command == ("python", "-m", "pytest", "-q")
    assert m.requirements("old")[0] == "PyJWT==1.7.1" and m.expected_version("target") == "2.10.1"
    with pytest.raises(ValueError):
        m.requirements("new")


@pytest.mark.parametrize("path,value,expected", [
    (["schema"], "molt.repo_manifest.v2", "schema"),
    (["surprise"], 1, "surprise"),
    (["commit_sha"], "abc123", "commit_sha"),
    (["commit_sha"], "a" * 40 + "\n", "commit_sha"),
    (["repo_id"], "../escape", "repo_id"),
    (["partition"], "test", "partition"),
    (["python"], "3.7", "3.8 or newer"),
    (["image"], "evil/python:3.8", "official base image"),
    (["image"], "python:3.9-slim-bookworm", "official base image"),
    (["image_digest"], "sha256:123", "image_digest"),
    (["url"], "http://example.invalid/x", "https"),
    (["url"], "https://user:secret@example.invalid/x", "credentials"),
    (["url"], "https://example.invalid/x?token=1", "query"),
    (["dependency", "new_version"], "1.7.1", "identical"),
    (["dependency", "old_version"], "1.6.0", "declares 1.6.0"),
    (["requirements_new"], ["pytest==8.3.4"], "does not pin"),
    (["requirements_old"], ["PyJWT==1.7.1", "pytest>=8"], "not an exact"),
    (["requirements_old"], ["PyJWT==1.7.1", "pytest==8.*"], "not an exact"),
    (["requirements_old"], ["PyJWT==1.7.1", "--index-url=https://example.invalid"], "not an exact"),
    (["requirements_old"], ["PyJWT==1.7.1", "x @ https://example.invalid/x.whl"], "not an exact"),
    (["requirements_old"], ["PyJWT==1.7.1\n--pre"], "not an exact"),
    (["requirements_old"], ["PyJWT==1.7.1", "pyjwt==1.7.0"], "more than once"),
    (["test_command"], "pytest", "test_command"),
    (["test_command"], [], "test_command"),
    (["timeouts", "test_s"], 0, "test_s"),
    (["timeouts", "test_s"], float("nan"), "finite"),
    (["expected_tests"], {"min_collected": 0}, "expected_tests"),
    (["edit_allowlist"], [], "edit_allowlist"),
    (["edit_allowlist"], ["../**/*.py"], "repository-relative"),
    (["edit_denylist"], ["/etc/*"], "repository-relative"),
])
def test_rejections(path, value, expected):
    with pytest.raises(ManifestError) as info:
        parse_manifest(edited(path, value))
    assert expected in str(info.value)


@pytest.mark.parametrize("key", sorted(MANIFEST))
def test_every_key_is_required(key):
    data = {k: v for k, v in MANIFEST.items() if k != key}
    with pytest.raises(ManifestError, match=key):
        parse_manifest(data)


def test_unreadable_file_is_a_manifest_error(tmp_path):
    (tmp_path / "bad.json").write_text("{")
    for name in ("bad.json", "absent.json"):
        with pytest.raises(ManifestError):
            load_manifest(tmp_path / name)


def test_setup_commands_split_by_scope():
    m = parse_manifest(edited(["setup_commands"], [
        ["apt-get", "install", "-y", "libffi-dev"], ["pip", "install", "--no-deps", "-e", "."], ["sh", "./prepare.sh"]]))
    assert m.image_setup_commands == (("apt-get", "install", "-y", "libffi-dev"),)
    assert m.repo_setup_commands == (("pip", "install", "--no-deps", "-e", "."), ("sh", "./prepare.sh"))


def test_pin_names_are_normalised():
    assert parse_pin("Foo_Bar.baz[x,y]==1.0.post1") == ("foo-bar-baz", "1.0.post1")
    assert normalize_name("PyJWT") == "pyjwt"
