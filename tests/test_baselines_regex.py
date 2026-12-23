import shutil
import subprocess
import sys
from pathlib import Path

import jwt
import pytest
from benchmark_support import manifest

from molt.baselines.expert import load_expert_config
from molt.baselines.regex import DATA_DIR, PatternError, RegexArm, apply_patterns, load_patterns, substitute
from molt.benchmark.records import sha256_file

ROOT = Path(__file__).parents[1]
PYJWT = DATA_DIR / "pyjwt-1-to-2.regex.json"
FIXTURE = ROOT / "tests" / "fixtures" / "pyjwt_repo"


@pytest.fixture(scope="module")
def pyjwt():
    return load_patterns(PYJWT)


@pytest.mark.parametrize("before, after", [
    ("except jwt.ExpiredSignature:", "except jwt.ExpiredSignatureError:"),
    ("(jwt.InvalidAudience, jwt.InvalidIssuer)", "(jwt.InvalidAudienceError, jwt.InvalidIssuerError)"),
    ("from jwt import ExpiredSignature\nraise ExpiredSignature", "from jwt import ExpiredSignatureError\nraise ExpiredSignatureError"),
    ("jwt.decode(t, s, verify_expiration=False)", 'jwt.decode(t, s, options={"verify_exp": False})'),
    ("jwt.decode(t, s, verify_expiration=strict, algorithms=a)", 'jwt.decode(t, s, options={"verify_exp": strict}, algorithms=a)'),
    ("jwt.decode(f(g(t)), s, verify_expiration=not x)", 'jwt.decode(f(g(t)), s, options={"verify_exp": not x})'),
])
def test_pyjwt_patterns(pyjwt, before, after):
    assert substitute(before, pyjwt)[0] == after
    assert substitute(after, pyjwt) == (after, {})  # already migrated code is stable


@pytest.mark.parametrize("call", [
    'jwt.decode(t, s, options={"verify_aud": False}, verify_expiration=False)',
    'jwt.decode(t, s, verify_expiration=False, options={"verify_aud": False})',
    'jwt.decode(\n    t,\n    options={"verify_aud": False},  # why\n    verify_expiration=False,\n)',
])
def test_pyjwt_patterns_merge_options(pyjwt, call):
    out = substitute(call, pyjwt)[0]
    seen = {}
    fake = type("jwt", (), {"decode": staticmethod(lambda *a, **k: seen.update(k))})
    eval(out, {"jwt": fake, "t": 1, "s": 2})
    assert seen == {"options": {"verify_exp": False, "verify_aud": False}}


@pytest.mark.parametrize("text", [
    'raw.decode("utf-8")', "codec.decode(x, verify_expiration=True)", "raise ExpiredSignature", "from other import ExpiredSignature",
    "jwt.decode(t, options=opts, verify_expiration=False)", "jwt.decode(t, verify_expiration=f(x))", "jwt.decode(t, s)",
])
def test_pyjwt_patterns_leave_text_alone(pyjwt, text):
    assert substitute(text, pyjwt) == (text, {})


def test_pattern_file_names_its_only_source(pyjwt):
    source = pyjwt["authored_from"]
    assert sha256_file(ROOT / source["file"]) == source["sha256"]


def test_fixture_migration_passes_its_own_tests(tmp_path, pyjwt):
    assert jwt.__version__.startswith("2.")
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    before = (repo / "app" / "auth.py").read_bytes()
    out = apply_patterns(pyjwt, repo)
    assert (repo / "app" / "auth.py").read_bytes() == before  # nothing is written
    assert [h["file"] for h in out["hits"]] == ["app/auth.py", "app/errors.py"]
    subprocess.run(["git", "apply", "-"], cwd=repo, input=out["patch"].encode(), check=True, capture_output=True)
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"], cwd=repo, capture_output=True, text=True)
    assert run.returncode == 0, run.stdout


def test_scope_matches_the_engine_and_bytes_survive(tmp_path):
    for rel in ("app/m.py", "tests/test_m.py", "venv/x.py", "notes.txt"):
        (tmp_path / rel).parent.mkdir(exist_ok=True)
        (tmp_path / rel).write_bytes(b"# \xe9\r\nold()\r\n")
    patterns = {"schema": "molt.regex_patterns.v1", "migration_id": "m", "substitutions": [{"id": "a", "pattern": "old", "replacement": "new"}]}
    out = apply_patterns(patterns, tmp_path)
    assert out["count"] == 1 and "+new()\r\n" in out["patch"] and "\udce9" in out["patch"]
    assert out["patch"].count("+++ ") == 1


def test_arm_reports_missing_patterns_as_not_available(tmp_path, pyjwt):
    arm = RegexArm({"pyjwt-1-to-2": pyjwt})
    assert arm.run(manifest(), tmp_path, replicate=1, run_tests=None).terminal_status == "not_available"
    result = arm.run(manifest(migration_id="pyjwt-1-to-2"), FIXTURE, replicate=1, run_tests=None)
    assert result.sites == {"matched": 6, "changed": 6, "abstained": 0} and result.cost_usd == 0.0 and result.usage["calls"] == 0
    with pytest.raises(PatternError, match="were given for"):
        RegexArm({"other": pyjwt})


@pytest.mark.parametrize("subs", [
    [], [{"id": "a", "pattern": "(", "replacement": ""}], [{"id": "a", "pattern": "x"}],
    [{"id": "a", "pattern": "x", "replacement": "", "code": "1"}], [{"id": "a", "pattern": "x", "replacement": ""}] * 2,
])
def test_bad_pattern_files_are_rejected(subs):
    with pytest.raises(PatternError):
        load_patterns({"schema": "molt.regex_patterns.v1", "migration_id": "m", "substitutions": subs})


def test_pyjwt_expert_comparator_is_declared_unavailable():
    config = load_expert_config(DATA_DIR / "pyjwt-1-to-2.expert.json")
    assert config["available"] is False and "CANDIDATES.md" in config["evidence"]
