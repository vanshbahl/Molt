"""Patch parsing and edit policy. Every patch is synthetic."""

import hashlib
import time

import pytest

from molt.verification.manifest import parse_manifest
from molt.verification.policy import PatchParseError, evaluate_policy, glob_match, parse_patch, patch_digest
from test_verification_manifest import MANIFEST

M = parse_manifest({**MANIFEST, "edit_allowlist": ["**/*.py"], "edit_denylist": ["app/generated/**"]})


def modify(path, removed="x = 1", added="x = 2"):
    return f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-{removed}\n+{added}\n"


def create(path, line="x = 1", mode="100644"):
    return (f"diff --git a/{path} b/{path}\nnew file mode {mode}\nindex 0000000..1111111\n"
            f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+{line}\n")


def codes(patch, tree=None, manifest=M):
    return {v.code for v in evaluate_policy(patch, manifest, tree).violations}


def test_plain_and_git_patches_are_accepted():
    git = "diff --git a/app/a.py b/app/a.py\nindex 1234567..89abcde 100644\n" + modify("app/a.py")
    for patch in ("", modify("app/a.py"), modify("a.py"), git, modify("app/a.py") + modify("app/b.py"), create("app/new.py")):
        assert codes(patch) == set(), patch


def test_deleting_an_allowed_source_file_is_parsed_as_delete():
    patch = ("diff --git a/app/old.py b/app/old.py\ndeleted file mode 100644\nindex 1111111..0000000\n"
             "--- a/app/old.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x = 1\n")
    (fp,) = parse_patch(patch)
    assert (fp.kind, fp.old_path, fp.new_path) == ("delete", "app/old.py", None)
    assert codes(patch) == set()


@pytest.mark.parametrize("path,code", [
    ("tests/test_a.py", "test_file"), ("app/test_a.py", "test_file"), ("app/a_test.py", "test_file"),
    ("app/Tests/helper.py", "test_file"),
    ("conftest.py", "test_config"), ("app/conftest.py", "test_config"), ("pytest.ini", "test_config"),
    ("tox.ini", "test_config"), ("setup.cfg", "test_config"), ("pyproject.toml", "test_config"),
    ("noxfile.py", "test_config"), ("pyrightconfig.json", "test_config"),
    ("setup.py", "dependency_pins"), ("requirements.txt", "dependency_pins"), ("dev-requirements.txt", "dependency_pins"),
    ("requirements/base.txt", "dependency_pins"), ("poetry.lock", "dependency_pins"), ("Pipfile", "dependency_pins"),
    ("constraints.txt", "dependency_pins"),
    ("sitecustomize.py", "startup_module"), ("src/sitecustomize/__init__.py", "startup_module"),
    ("UserCustomize/helper.py", "startup_module"), ("app/conftest/__init__.py", "test_config"),
    ("app/test.py", "test_file"), ("app/tests.py", "test_file"),
    ("README.md", "not_python_source"), ("app/data.json", "not_python_source"), ("app/evil.pth", "not_python_source"),
    ("app/generated/a.py", "denylisted"),
    ("../outside.py", "path_traversal"), ("app/../../x.py", "path_traversal"), ("/etc/x.py", "path_traversal"),
    ("app//x.py", "path_traversal"), (".git/hooks/x.py", "path_traversal"), ("app/.GIT/x.py", "path_traversal"),
    ("app\\x.py", "path_traversal"),
])
def test_forbidden_paths(path, code):
    assert code in codes(modify(path))
    assert code in codes(create(path))


def with_commands(**commands):
    return parse_manifest({**MANIFEST, "edit_allowlist": ["**/*.py"], **commands})


@pytest.mark.parametrize("commands,path", [
    ({"test_command": ["python", "runtests.py"]}, "runtests.py"),
    ({"test_command": ["python", "./ci/../runtests.py"]}, "runtests.py"),
    ({"test_command": ["python", "/work/runtests.py"]}, "runtests.py"),
    ({"test_command": ["sh", "-c", "cd . && python ci/run.py --fast"]}, "ci/run.py"),
    ({"test_command": ["python", "checks"]}, "checks/__main__.py"),
    ({"test_command": ["python", "-m", "ci.run"]}, "ci/run.py"),
    ({"test_command": ["env", "PYTHONPATH=lib:tools", "python", "-m", "ci.run"]}, "tools/ci/run.py"),
    ({"test_command": ["python", "-m", "pytest", "app/checks.py::check_a"]}, "app/checks.py"),
    ({"probe_command": ["python", "checks/oracle.py"]}, "checks/oracle.py"),
    ({"setup_commands": [["python", "./prepare.py"]]}, "prepare.py"),
])
def test_files_behind_the_registered_commands_are_protected(commands, path):
    manifest = with_commands(**commands)
    delete = f"--- a/{path}\n+++ /dev/null\n@@ -1 +0,0 @@\n-x = 1\n"
    for patch in (modify(path), create(path), delete):
        assert codes(patch, manifest=manifest) == {"verification_command"}
    assert codes(modify("app/other.py"), manifest=manifest) == set()


def test_unittest_discovery_names_are_protected_unless_pytest_is_the_runner():
    for command in (["python", "-m", "unittest"], ["python", "manage.py", "test"]):
        assert codes(modify("app/testauth.py"), manifest=with_commands(test_command=command)) == {"test_file"}
    assert codes(modify("app/testimonials.py")) == set()  # pytest collects test_*.py and *_test.py only


def test_modules_in_a_package_called_requirements_are_source():
    assert codes(modify("app/requirements/models.py")) == set()


def test_allowlist_is_enforced():
    only_app = parse_manifest({**MANIFEST, "edit_allowlist": ["app/*.py"]})
    assert codes(modify("app/a.py"), manifest=only_app) == set()
    assert codes(modify("other/a.py"), manifest=only_app) == {"outside_allowlist"}
    assert codes(modify("app/sub/a.py"), manifest=only_app) == {"outside_allowlist"}


def test_quoted_paths_are_decoded_before_checking():
    patch = '--- "a/../\\303\\251.py"\n+++ "b/../\\303\\251.py"\n@@ -1 +1 @@\n-x\n+y\n'
    assert parse_patch(patch)[0].path == "../\u00e9.py"
    assert "path_traversal" in codes(patch)


def test_symlinks_submodules_and_modes():
    assert "symlink" in codes(create("app/link.py", "/etc/passwd", mode="120000"))
    assert "submodule" in codes(create("app/mod.py", "Subproject commit " + "a" * 40, mode="160000"))
    assert "mode_change" in codes(create("app/run.py", mode="100755"))
    chmod = "diff --git a/app/a.py b/app/a.py\nold mode 100644\nnew mode 100755\n"
    assert codes(chmod) == {"mode_change"}


def test_the_index_line_cannot_hide_the_real_mode():
    """git takes modes from the explicit headers, so an index mode after them must not replace them."""
    for mode, code in (("120000", "symlink"), ("160000", "submodule"), ("100755", "mode_change")):
        assert codes(create("app/x.py", mode=mode).replace("1111111\n", "1111111 100644\n")) == {code}
    header = "diff --git a/app/a.py b/app/a.py\n"
    for modes in ("old mode 100644\nnew mode 100755\nindex 1111111..2222222 100644\n", "new mode 100755\n",
                  "index 1111111..2222222 100644\nnew mode 100755\n"):
        assert codes(header + modes + modify("app/a.py")) == {"mode_change"}
    assert codes(create("app/new.py").replace("1111111\n", "1111111 100644\n")) == set()
    assert codes(header + "index 1111111..2222222 100755\n" + modify("app/a.py")) == set()  # already executable


def test_existing_symlinks_in_the_checkout(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "app").symlink_to("real")
    assert codes(modify("app/a.py"), tmp_path) == {"symlink"}
    assert codes(modify("real/a.py"), tmp_path) == set()


def test_renames_and_copies():
    for word in ("rename", "copy"):
        patch = (f"diff --git a/app/a.py b/app/b.py\nsimilarity index 100%\n{word} from app/a.py\n{word} to app/b.py\n")
        assert codes(patch) == {word}
    hidden = "diff --git a/tests/test_a.py b/app/b.py\nsimilarity index 100%\nrename from tests/test_a.py\nrename to app/b.py\n"
    assert codes(hidden) == {"rename", "test_file"}


def test_binary_patches():
    assert "binary_patch" in codes(
        "diff --git a/app/a.py b/app/a.py\nindex 1111111..2222222 100644\nGIT binary patch\nliteral 3\nKcmZ\n\nliteral 0\n\n")
    assert "binary_patch" in codes("diff --git a/a.py b/a.py\nindex 1111111..2222222\nBinary files a/a.py and b/a.py differ\n")


@pytest.mark.parametrize("line,code", [
    ("import os  # noqa", "suppression_noqa"), ("import os  # NOQA: F401", "suppression_noqa"),
    ("# flake8: noqa", "suppression_noqa"), ("# ruff: noqa: E501", "suppression_noqa"),
    ("x = f()  # type: ignore", "suppression_type_ignore"), ("x = f()  # type:ignore[arg-type]", "suppression_type_ignore"),
    ("# pyright: ignore", "suppression_type_ignore"), ("# pyright: basic", "suppression_type_ignore"),
    ("@typing.no_type_check", "suppression_type_ignore"),
    ("x = 1  # pylint: disable=all", "suppression_lint"), ("x = 1  # nosec", "suppression_lint"),
    ("x = 1  # pragma: no cover", "suppression_coverage"),
    ("warnings.filterwarnings('ignore')", "suppression_warnings"), ('warnings.simplefilter("ignore")', "suppression_warnings"),
    ("pytest.skip('later')", "added_skip"), ("@pytest.mark.skipif(True, reason='')", "added_skip"),
    ("@pytest.mark.xfail", "added_skip"), ("@unittest.skip('x')", "added_skip"), ("raise SkipTest('x')", "added_skip"),
    ("warnings.filterwarnings(category=DeprecationWarning, action='ignore')", "suppression_warnings"),
    ("warnings.filterwarnings(message=r'a (b', category=x(1), action='ignore')", "suppression_warnings"),
    ("with warnings.catch_warnings(action='ignore'):", "suppression_warnings"),
    ("# pylint: skip-file", "suppression_lint"),
    ("from unittest import skip", "added_skip"), ("collect_ignore = ['x']", "added_skip"), ("    __test__ = False", "added_skip"),
])
def test_added_suppressions_and_skips(line, code):
    assert codes(modify("app/a.py", added=line)) == {code}


def test_suppressions_already_present_may_stay_but_not_widen():
    assert codes(modify("app/a.py", "import old  # noqa: F401", "import new  # noqa: F401")) == set()
    assert codes(modify("app/a.py", "import old  # noqa: F401", "import new  # noqa")) == {"suppression_noqa"}
    assert codes(modify("app/a.py", "import old  # noqa", "import new")) == set()


def hunk(old, new):
    body = "".join(f"-{x}\n" for x in old) + "".join(f"+{x}\n" for x in new)
    return f"--- a/app/a.py\n+++ b/app/a.py\n@@ -1,{len(old)} +1,{len(new)} @@\n{body}"


def test_suppressions_split_over_lines():
    one_line = ["warnings.filterwarnings('ignore', category=Old)"]
    split = ["warnings.filterwarnings(", "    # noisy", '    "ignore",', "    category=New,", ")"]
    assert codes(hunk(["x = 1"], split)) == {"suppression_warnings"}
    assert codes(hunk(one_line, split)) == set()  # reformatting and migrating an existing filter
    assert codes(hunk(["x = 1"], ["from pytest import (", "    skip,", ")", "skip('later')"])) == {"added_skip"}
    # The unchanged first line of the call is context, only its argument is added.
    context = ("--- a/app/a.py\n+++ b/app/a.py\n@@ -1,3 +1,3 @@\n warnings.simplefilter(\n"
               '-    "error",\n+    "ignore",\n )\n')
    assert codes(context) == {"suppression_warnings"}
    assert codes(hunk(["x = 1"], ["#", "noqa = 1", "warnings.filterwarnings(", "    'error',", ")", "action = 'ignore'"])) == set()


def test_ordinary_code_is_not_mistaken_for_a_skip():
    for line in ("import app.requirements", "warnings.filterwarnings('error', message='ignore')", "rows = iterator.skip(3)", "skipped = True", "def ignore(self): pass", "# type: Dict[str, int]"):
        assert codes(modify("app/a.py", added=line)) == set(), line


@pytest.mark.parametrize("patch", [
    modify("app/a.py", added="x = '\ud83d'"),
    modify("app/" + "a" * 300 + ".py"),
    modify("app/" + "a/" * 500 + "a.py"),
    "--- a/app/a.py\n+++ b/app/a.py\n@@ -1," + "9" * 5000 + " +1 @@\n-x\n+y\n",
    "just prose\n",
    "note\n" + modify("app/a.py"),
    modify("app/a.py") + "trailing prose\n",
    "--- a/app/a.py\n+++ b/app/a.py\n",
    "--- a/app/a.py\n+++ b/app/a.py\n@@ -1,2 +1 @@\n-x\n+y\n",
    "--- a/app/a.py\n+++ b/app/a.py\n@@ -1 +1 @@\n-x+y\n",
    "--- app/a.py\n+++ app/a.py\n@@ -1 +1 @@\n-x\n+y\n",
    "--- a/app/a.py\n+++ b/app/b.py\n@@ -1 +1 @@\n-x\n+y\n",
    "diff --git a/app/a.py b/app/a.py\n--- a/app/a.py\n+++ b/tests/test_a.py\n@@ -1 +1 @@\n-x\n+y\n",
    "diff --git a/app/a.py b/app/a.py\nstrange header\n",
    "--- /dev/null\n+++ /dev/null\n@@ -1 +1 @@\n-x\n+y\n",
])
def test_malformed_patches(patch):
    with pytest.raises(PatchParseError):
        parse_patch(patch)
    assert codes(patch) == {"malformed_patch"}


def test_header_lookalikes_inside_a_hunk_are_content():
    patch = "--- a/app/a.py\n+++ b/app/a.py\n@@ -1,2 +1,2 @@\n--- a/tests/test_a.py\n+++ b/tests/test_a.py\n x\n"
    (fp,) = parse_patch(patch)
    assert fp.removed == ["-- a/tests/test_a.py"] and fp.added == ["++ b/tests/test_a.py"]


def test_one_file_twice_is_rejected():
    assert codes(modify("app/a.py") + modify("app/a.py")) == {"malformed_patch"}


def test_no_newline_marker():
    patch = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n\\ No newline at end of file\n+y\n\\ No newline at end of file\n"
    assert codes(patch) == set()


def test_glob_semantics():
    assert glob_match("a.py", "**/*.py") and glob_match("x/y/a.py", "**/*.py") and glob_match("x/y/a.py", "x/**")
    assert glob_match("x/a.py", "x/") and not glob_match("x/y/a.py", "x/*.py") and not glob_match("xa.py", "x/**")
    assert not glob_match("a.py\n", "*.py")


def test_long_runs_do_not_stall_the_policy():
    for line in ("#" + " " * 20000 + "x", "filterwarnings(" * 2000, "filterwarnings(" + "# a'" * 5000, "from pytest import " * 1000):
        start = time.perf_counter()
        codes(modify("app/a.py", added=line))
        assert time.perf_counter() - start < 2, line[:20]


def test_patch_digest():
    assert len(patch_digest("\ud83d")) == 64  # no byte form, but the rejection record still needs an identity
    assert patch_digest("") is None
    assert patch_digest("x\u00e9") == hashlib.sha256("x\u00e9".encode()).hexdigest()
