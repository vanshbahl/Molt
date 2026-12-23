"""Parser: repository discovery and syntax facts."""

import os
from pathlib import Path

import pytest

from molt.parser import (
    SourceError,
    discover_python_files,
    find_reexport_uses,
    import_facts,
    mentions_any,
    parse_file,
    parse_source,
    resolve_relative,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "pyjwt_repo"


def write(root: Path, files: dict) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def test_discovers_fixture_sources_sorted_and_excludes_tests():
    assert discover_python_files(FIXTURE) == ["app/__init__.py", "app/auth.py", "app/codec.py", "app/errors.py"]
    assert "tests/test_auth.py" in discover_python_files(FIXTURE, include_tests=True)


def test_discovery_skips_vendored_hidden_and_symlinked_paths(tmp_path):
    write(tmp_path, {
        "pkg/mod.py": "", ".venv/lib/x.py": "", "node_modules/y.py": "", "build/gen.py": "",
        "pkg/test_mod.py": "", "pkg/mod_test.py": "", "conftest.py": "", "notes.txt": "",
    })
    outside = tmp_path.parent / f"{tmp_path.name}-outside.py"
    outside.write_text("import jwt\n")
    os.symlink(outside, tmp_path / "pkg" / "linked.py")
    assert discover_python_files(tmp_path) == ["pkg/mod.py"]


def test_ambiguous_directory_names_are_skipped_only_at_a_project_root(tmp_path):
    write(tmp_path, {
        "app/build/a.py": "", "app/env/b.py": "", "app/dist/c.py": "", "app/venv/pyvenv.cfg": "", "app/venv/lib/d.py": "",
        "libs/one/pyproject.toml": "", "libs/one/build/e.py": "", "env/f.py": "", "build/g.py": "", "app/node_modules/h.py": "",
        "conda/conda-meta/history": "", "conda/i.py": "",
    })
    skipped = []
    assert discover_python_files(tmp_path, on_skipped=skipped.append) == ["app/build/a.py", "app/dist/c.py", "app/env/b.py"]
    assert skipped == ["build", "env", "libs/one/build"]  # environments and caches are not worth a mention


def test_import_facts_find_module_usage():
    facts = import_facts(parse_source(
        b"import jwt as pyjwt\n"
        b"import os.path\n"
        b"from jwt.exceptions import InvalidTokenError\n"
        b"from . import sibling\n"
        b"from .jwt import local\n"
        b"from json import *\n"
    ))
    assert facts.modules == {"jwt", "os", "json"}
    assert facts.star_modules == {"json"}


def test_imports_inside_functions_are_seen():
    facts = import_facts(parse_source(b"def f():\n    from jwt import decode\n    return decode\n"))
    assert "jwt" in facts.modules


def test_parse_error_is_reported_not_raised(tmp_path):
    write(tmp_path, {"bad.py": "print 'python 2'\n"})
    parsed = parse_file(tmp_path, "bad.py")
    assert parsed.module is None and "line" in parsed.error


def test_parse_round_trips_bytes_exactly():
    source = FIXTURE.joinpath("app", "auth.py").read_bytes()
    assert parse_source(source).bytes == source


@pytest.mark.parametrize("source, fragment", [
    (b"x = '\xe9'\n", "encoding"),
    (b"x = 1\ny = 2  # \xc3\x28\n", "cannot decode source as utf-8"),
    (b"# coding: nope\nx = 1\n", "unknown encoding"),
    (b"# coding: rot13\nx = 1\n", "encoding"),
    (b"x = 1\x00\n", "line 1"),
    (b"(" * 5000 + b")" * 5000, "nested too deeply"),
], ids=["undeclared-latin-1", "bad-utf-8", "unknown-codec", "non-text-codec", "nul-byte", "bracket-bomb"])
def test_every_parse_failure_is_a_source_error(source, fragment, tmp_path):
    (tmp_path / "bad.py").write_bytes(source)
    with pytest.raises(SourceError):
        parse_source(source)
    parsed = parse_file(tmp_path, "bad.py")
    assert parsed.module is None and fragment in parsed.error and not parsed.unreadable


def test_brackets_inside_strings_are_not_nesting():
    assert parse_source(b"x = '" + b"(" * 5000 + b"'\n") is not None


def test_missing_file_is_unreadable_not_raised(tmp_path):
    parsed = parse_file(tmp_path, "gone.py")
    assert parsed.module is None and parsed.unreadable and "cannot read" in parsed.error


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="permission bits do not bind this user")
def test_unlistable_directory_is_reported(tmp_path):
    write(tmp_path, {"a.py": "", "closed/b.py": ""})
    (tmp_path / "closed").chmod(0)
    seen = []
    try:
        assert discover_python_files(tmp_path, on_unreadable=lambda rel, why: seen.append(rel)) == ["a.py"]
    finally:
        (tmp_path / "closed").chmod(0o755)
    assert seen == ["closed"]


def test_import_facts_record_relative_imports_separately():
    facts = import_facts(parse_source(b"from .jwt import decode\nfrom . import x as y\n"))
    assert facts.modules == set() and facts.relative_imports == {("jwt", "decode"), ("", "x")}


@pytest.mark.parametrize("source, expected", [
    (b"import jwt\n", True), (b"import jwt_extra, xjwt\n", False), ("import jwt".encode("utf-16"), True), (b"", False),
])
def test_mentions_any_matches_whole_words_in_raw_bytes(source, expected):
    assert mentions_any(source, {"jwt"}) is expected


@pytest.mark.parametrize("path, level, module, expected", [
    ("a/b/c.py", 1, "d", "a.b.d"), ("a/b/__init__.py", 1, "d", "a.b.d"), ("a/b/c.py", 2, "", "a"), ("a/c.py", 3, "x", None),
])
def test_resolve_relative(path, level, module, expected):
    assert resolve_relative(path, level, module) == expected


def test_reexport_uses_are_attributed_to_the_right_module(tmp_path):
    write(tmp_path, {
        "src/app/__init__.py": "", "src/app/errors.py": "from jwt import E\n", "src/app/other.py": "E = 1\n",
        "src/app/use.py": "from app.errors import E\nfrom jwt import E as E2\n",
        "src/app/attr.py": "from . import errors as e\ne.E\nunknown.E\n",
    })
    files = discover_python_files(tmp_path)
    assert find_reexport_uses(tmp_path, files, {"E"}) == {"src/app/errors.py": {"E": ["src/app/attr.py", "src/app/use.py"]}}


def test_django_style_test_modules_are_not_transformed(tmp_path):
    from molt.parser import discover_python_files

    (tmp_path / "app").mkdir()
    for name in ("tests.py", "test.py", "views.py"):
        (tmp_path / "app" / name).write_text("import jwt\n")
    assert discover_python_files(tmp_path) == ["app/views.py"]
