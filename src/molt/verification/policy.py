"""Patch parsing and the edit policy that every method's patch must satisfy.

The parser is stricter than ``git apply``: text it cannot account for is a
violation instead of being skipped, so a change cannot hide in input that
git accepts and the policy never looked at. The runner additionally compares
the parsed file list with what git reports after applying the patch.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Optional

from .environment import WORKDIR

REGULAR_MODE = "100644"
SYMLINK_MODE = "120000"
GITLINK_MODE = "160000"

TEST_DIRS = {"test", "tests", "testing"}
TEST_FILE = re.compile(r"^(test_.*\.py|.*_test\.py|tests?\.py|conftest\.py)\Z")
# unittest's default discovery pattern, used unless the registered command visibly runs pytest.
UNITTEST_FILE = re.compile(r"^test.*\.py\Z")
TEST_CONFIG_NAMES = {
    "conftest.py", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml", "tox.ini", "tox.toml", "noxfile.py",
    "setup.cfg", "pyproject.toml", ".coveragerc", "mypy.ini", ".mypy.ini", "pyrightconfig.json", "ruff.toml",
    ".ruff.toml", ".flake8", ".pylintrc", "pylintrc",
}
DEPENDENCY_NAMES = {
    "setup.py", "pipfile", "pipfile.lock", "poetry.lock", "uv.lock", "pdm.lock", "pylock.toml", "environment.yml",
    "environment.yaml", "setup_requires.txt",
}
DEPENDENCY_FILE = re.compile(r"^(.*requirements.*|.*constraints.*)\.(txt|in|pip)\Z")
DEPENDENCY_DIRS = {"requirements"}
# Modules Python imports by name on its own: creating or editing one changes the harness, not the project.
STARTUP_MODULES = {"sitecustomize", "usercustomize"}
MAX_COMPONENT_BYTES = 255
MAX_PATH_BYTES = 800  # leaves room for the checkout prefix below the 1024-byte limit of macOS

# Comment suppressions: matched one line at a time.
_COMMENT_SUPPRESSIONS = (
    ("suppression_noqa", re.compile(r"#\s*(?:(?:flake8|ruff)\s*)?(?::\s*)?noqa\b[^#\n]*", re.IGNORECASE)),
    ("suppression_type_ignore", re.compile(r"#\s*(?:type|pyright|mypy|pyre)\s*:\s*ignore\b[^#\n]*", re.IGNORECASE)),
    ("suppression_type_ignore", re.compile(r"#\s*(?:pyright|mypy)\s*:\s*[a-z][^#\n]*", re.IGNORECASE)),
    ("suppression_lint", re.compile(r"#\s*(?:pylint\s*:\s*(?:disable|skip-file)|nosec\b|noinspection\b)[^#\n]*", re.IGNORECASE)),
    ("suppression_coverage", re.compile(r"#\s*pragma\s*:\s*no\s*cover\w*", re.IGNORECASE)),
)
# Code suppressions: matched on whole hunks, because a formatter may split a statement over several lines.
# Spans are bounded so that hostile input cannot make a search quadratic.
_GAP = r"(?:\s|\\\n|#[^\n]*\n)*"
_STRING = r"""(?:'(?:[^'\\\n]|\\.)*'|"(?:[^"\\\n]|\\.)*")"""
_ATOM = rf"""(?:[^()'"#]|{_STRING}|#[^\n]*\n)"""
_ARGUMENTS = rf"(?:{_ATOM}|\({_ATOM}{{0,2000}}\)){{0,4000}}?"
_CODE_SUPPRESSIONS = (
    ("suppression_type_ignore", re.compile(r"\bno_type_check\w*")),
    # The groups are the reported token, so other arguments may change without counting as a new filter.
    ("suppression_warnings", re.compile(
        rf"\b(filterwarnings|simplefilter|catch_warnings){_GAP}\((?:{_GAP}|{_ARGUMENTS}\baction{_GAP}={_GAP})['\"](ignore)['\"]")),
    ("added_skip", re.compile(r"\bpytest\s*\.\s*(?:mark\s*\.\s*)?(?:skip|skipif|xfail|importorskip)\b")),
    ("added_skip", re.compile(r"\bunittest\s*\.\s*(?:skip\w*|expectedFailure)\b")),
    ("added_skip", re.compile(
        r"(?:^[ \t]*@|\bmark\s*\.\s*)(?:skip|skipif|skipIf|skipUnless|xfail|expectedFailure)\b", re.MULTILINE)),
    ("added_skip", re.compile(r"\b(?:SkipTest|importorskip|collect_ignore(?:_glob)?|pytestmark)\b")),
    ("added_skip", re.compile(
        r"\bfrom\s+(?:pytest|unittest)\s+import\b(?:\s*\((?:[^()#]|#[^\n]*\n){0,1000}|(?:[^\n(]|\\\n){0,1000})"
        r"\b(?:skip\w*|xfail|expectedFailure)\b")),
    ("added_skip", re.compile(r"\b__test__\s*=\s*False\b")),
)

_HUNK = re.compile(r"^@@ -([0-9]{1,10})(?:,([0-9]{1,10}))? \+([0-9]{1,10})(?:,([0-9]{1,10}))? @@(?: .*)?\Z")
_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


class PatchParseError(ValueError):
    """The text is not a unified diff this policy can fully account for."""


@dataclass(frozen=True)
class Violation:
    code: str
    path: Optional[str]
    detail: str

    def to_dict(self) -> dict:
        return {"code": self.code, "path": self.path, "detail": self.detail}


@dataclass
class FilePatch:
    old_path: Optional[str]  # None: the file is created
    new_path: Optional[str]  # None: the file is deleted
    kind: str = "modify"  # modify | add | delete | rename | copy
    old_mode: Optional[str] = None  # old_mode/new_mode: only from explicit mode headers
    new_mode: Optional[str] = None
    index_mode: Optional[str] = None  # unchanged mode, from the index line; never decides the result
    binary: bool = False
    hunks: int = 0
    added: list = field(default_factory=list)
    removed: list = field(default_factory=list)
    sides: list = field(default_factory=list)  # per hunk: (old lines, new lines), context included

    @property
    def path(self) -> str:
        return self.new_path if self.new_path is not None else self.old_path or ""

    @property
    def paths(self) -> tuple:
        return tuple(dict.fromkeys(p for p in (self.old_path, self.new_path) if p is not None))


@dataclass(frozen=True)
class PolicyResult:
    files: tuple
    violations: tuple

    @property
    def ok(self) -> bool:
        return not self.violations

    def to_detail(self) -> dict:
        return {
            "files": [{"path": f.path, "kind": f.kind, "added": len(f.added), "removed": len(f.removed)} for f in self.files],
            "violations": [v.to_dict() for v in self.violations],
        }


def patch_bytes(patch: str) -> bytes:
    return patch.encode("utf-8", "surrogateescape")


def patch_digest(patch: str) -> Optional[str]:
    """sha256 of the exact patch bytes; None for the unmodified tree.

    Text with a lone surrogate has no byte form and is rejected by the parser,
    but its record still needs an identity, hence the ``surrogatepass`` fallback.
    """
    if not patch:
        return None
    try:
        data = patch_bytes(patch)
    except UnicodeEncodeError:
        data = patch.encode("utf-8", "surrogatepass")
    return hashlib.sha256(data).hexdigest()


# --- parsing ---------------------------------------------------------------


def _unquote(token: str) -> str:
    """Decode git's C-style quoted path."""
    if not (len(token) >= 2 and token.startswith('"') and token.endswith('"')):
        return token
    out, i, body = bytearray(), 0, token[1:-1]
    while i < len(body):
        ch = body[i]
        if ch != "\\":
            out += ch.encode("utf-8", "surrogateescape")
            i += 1
            continue
        nxt = body[i + 1: i + 2]
        octal = body[i + 1: i + 4]
        if re.fullmatch(r"[0-3][0-7]{2}", octal):
            out.append(int(octal, 8))
            i += 4
        elif nxt in _ESCAPES and nxt:
            out.append(_ESCAPES[nxt])
            i += 2
        else:
            raise PatchParseError(f"bad escape in quoted path {token!r}")
    return out.decode("utf-8", "surrogateescape")


def _side(token: str, prefix: str) -> Optional[str]:
    """Path from a ``---``/``+++`` line, or None for /dev/null."""
    if not token.startswith('"'):
        token = token.split("\t", 1)[0]
    path = _unquote(token)
    if path == "/dev/null":
        return None
    if not path.startswith(prefix):
        raise PatchParseError(f"path {path!r} lacks the {prefix!r} prefix")
    return path[len(prefix):]


def _git_header_path(rest: str) -> Optional[str]:
    """The path in ``diff --git a/P b/P`` when both sides are the same, else None."""
    if rest.startswith('"'):
        match = re.fullmatch(r'("(?:[^"\\]|\\.)*") ("(?:[^"\\]|\\.)*")', rest)
        if not match:
            return None
        old, new = _unquote(match.group(1)), _unquote(match.group(2))
    else:
        half = (len(rest) - 1) // 2
        old, new = rest[:half], rest[half + 1:]
        if len(rest) % 2 == 0 or rest[half] != " ":
            return None
    if old.startswith("a/") and new.startswith("b/") and old[2:] == new[2:]:
        return old[2:]
    return None


class _Parser:
    def __init__(self, text: str) -> None:
        self.lines = text.split("\n")
        if self.lines and self.lines[-1] == "":
            self.lines.pop()
        self.pos = 0

    def peek(self) -> Optional[str]:
        return self.lines[self.pos] if self.pos < len(self.lines) else None

    def next(self) -> str:
        line = self.peek()
        if line is None:
            raise PatchParseError("unexpected end of patch")
        self.pos += 1
        return line

    def fail(self, message: str) -> None:
        raise PatchParseError(f"line {self.pos + 1}: {message}")

    def parse(self) -> list:
        files = []
        while self.peek() is not None:
            line = self.peek()
            if line.startswith("diff --git "):
                files.append(self._git_file())
            elif line.startswith("--- "):
                files.append(self._plain_file())
            else:
                self.fail(f"expected a file header, got {line[:80]!r}")
        return files

    def _git_file(self) -> FilePatch:
        header = _git_header_path(self.next()[len("diff --git "):])
        fp = FilePatch(header, header)
        while True:
            line = self.peek()
            if line is None or line.startswith(("diff --git ", "--- ", "@@ ")):
                break
            self.next()
            key, _, value = line.partition(" ")
            if line.startswith(("GIT binary patch", "Binary files ")):
                fp.binary = True
                self._skip_binary()
                break
            if line.startswith("old mode "):
                fp.old_mode = line[9:]
            elif line.startswith("new mode "):
                fp.new_mode = line[9:]
            elif line.startswith("new file mode "):
                fp.kind, fp.new_mode, fp.old_path = "add", line[14:], None
            elif line.startswith("deleted file mode "):
                fp.kind, fp.old_mode, fp.new_path = "delete", line[18:], None
            elif line.startswith(("rename from ", "copy from ")):
                fp.kind, fp.old_path = key, _unquote(value[len("from "):])
            elif line.startswith(("rename to ", "copy to ")):
                fp.kind, fp.new_path = key, _unquote(value[len("to "):])
            elif key == "index":
                match = re.fullmatch(r"[0-9a-f]+\.\.[0-9a-f]+(?: (\d{6}))?", value)
                if not match:
                    self.fail("malformed index line")
                # Kept apart: git creates and changes files with the mode from the explicit headers.
                fp.index_mode = match.group(1) or fp.index_mode
            elif not (line.startswith("similarity index ") or line.startswith("dissimilarity index ")):
                self.pos -= 1
                self.fail(f"unrecognised header line {line[:80]!r}")
        if (self.peek() or "").startswith("--- "):
            old, new = self._sides()
            expected = (fp.old_path, fp.new_path)
            if expected != (None, None) and (old, new) != expected:
                self.fail(f"file headers disagree: {expected!r} vs {(old, new)!r}")
            if (fp.kind == "add" and old is not None) or (fp.kind == "delete" and new is not None):
                self.fail(f"file headers disagree with a {fp.kind} patch")
            if fp.kind == "modify" and (old is None or new is None or old != new):
                self.fail("file is created, deleted or renamed without the matching git header")
            fp.old_path, fp.new_path = old, new
            self._hunks(fp)
        if not fp.paths:
            self.fail("cannot determine which file is changed")
        return fp

    def _plain_file(self) -> FilePatch:
        old, new = self._sides()
        if old is None and new is None:
            self.fail("both sides are /dev/null")
        if old is not None and new is not None and old != new:
            self.fail(f"plain diff renames {old!r} to {new!r}")
        fp = FilePatch(old, new, "add" if old is None else "delete" if new is None else "modify")
        self._hunks(fp)
        return fp

    def _sides(self) -> tuple:
        old = _side(self.next()[4:], "a/")
        plus = self.next()
        if not plus.startswith("+++ "):
            self.fail("'---' line is not followed by '+++'")
        return old, _side(plus[4:], "b/")

    def _hunks(self, fp: FilePatch) -> None:
        while (self.peek() or "").startswith("@@"):
            match = _HUNK.match(self.next().rstrip("\r"))
            if not match:
                self.fail("malformed hunk header")
            old_left = int(match.group(2) if match.group(2) is not None else 1)
            new_left = int(match.group(4) if match.group(4) is not None else 1)
            fp.hunks += 1
            old_side, new_side = [], []
            fp.sides.append((old_side, new_side))
            while old_left > 0 or new_left > 0:
                line = self.next()
                tag, body = line[:1], line[1:]
                if tag == "+":
                    fp.added.append(body)
                    new_side.append(body)
                    new_left -= 1
                elif tag == "-":
                    fp.removed.append(body)
                    old_side.append(body)
                    old_left -= 1
                elif tag == " " or line == "":
                    old_side.append(body)
                    new_side.append(body)
                    old_left, new_left = old_left - 1, new_left - 1
                elif tag != "\\":
                    self.fail(f"unexpected line in hunk: {line[:80]!r}")
            if old_left or new_left:
                self.fail("hunk body does not match its header counts")
            if (self.peek() or "").startswith("\\ "):
                self.next()
        if not fp.hunks:
            self.fail("file header without hunks")

    def _skip_binary(self) -> None:
        while self.peek() is not None and not self.peek().startswith("diff --git "):
            self.next()


def parse_patch(text: str) -> tuple:
    """Parse a unified diff into :class:`FilePatch` values; every line must be accounted for."""
    if not text:
        return ()
    if "\x00" in text:
        raise PatchParseError("patch contains NUL bytes")
    try:
        patch_bytes(text)
    except UnicodeEncodeError as exc:
        raise PatchParseError(f"patch cannot be encoded as bytes: {exc.reason} at character {exc.start}") from exc
    files = _Parser(text).parse()
    if not files:
        raise PatchParseError("patch contains no file changes")
    for path in (p for fp in files for p in fp.paths):
        raw = patch_bytes(path)
        if len(raw) > MAX_PATH_BYTES or any(len(part) > MAX_COMPONENT_BYTES for part in raw.split(b"/")):
            raise PatchParseError(f"path is too long: {path[:80]!r}...")
    return tuple(files)


# --- policy ----------------------------------------------------------------


@lru_cache(maxsize=512)
def _glob_regex(pattern: str) -> re.Pattern:
    if pattern.endswith("/"):
        pattern += "**"
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append(r"(?:[^/]+/)*")
            i += 3
        elif pattern.startswith("**", i):
            out.append(r".*")
            i += 2
        elif pattern[i] == "*":
            out.append(r"[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append(r"[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z", re.DOTALL)


def glob_match(path: str, pattern: str) -> bool:
    """Repository-relative glob: ``*``/``?`` stay inside one component, ``**`` crosses them."""
    return bool(_glob_regex(pattern).match(path))


def _unsafe_path(path: str) -> Optional[str]:
    parts = path.split("/")
    if not path or path.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", path):
        return "absolute or empty path"
    if "\\" in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
        return "path contains a backslash or control character"
    if any(p in ("", ".", "..") for p in parts):
        return "path is not normalised or escapes the repository"
    if any(p.lower() == ".git" for p in parts):
        return "path is inside .git"
    return None


@dataclass(frozen=True)
class _Commands:
    """What the manifest's registered commands protect inside the checkout."""

    paths: frozenset  # lower-cased repository-relative files that the commands execute or name
    test_file: re.Pattern


@lru_cache(maxsize=128)
def _command_rules(test: tuple, probe: tuple, setup: tuple) -> _Commands:
    """Files named by a registered command, as a path or as ``-m package.module``.

    Arguments are split on shell punctuation, so ``sh -c "python run.py"``,
    ``--config=run.py`` and ``run.py::test_id`` count too.
    """
    paths = set()
    for argv in (test, probe, *setup):
        roots = {"", "src"} | {r for a in argv if a.startswith("PYTHONPATH=") for r in a[len("PYTHONPATH="):].split(":")}
        tokens = [t for a in argv for t in re.split(r"[\s=:;,&|<>()'\"]+", a) if t]
        for i, token in enumerate(tokens):
            relative = posixpath.normpath(token[len(WORKDIR) + 1:] if token.startswith(WORKDIR + "/") else token)
            paths.add(relative)
            if relative != ".":  # "python checks" runs checks/__main__.py; "." is usually "pip install ."
                paths.add(f"{relative}/__main__.py")
            module = tokens[i + 1] if token == "-m" and i + 1 < len(tokens) else token[2:] if token.startswith("-m") else ""
            if module:
                stem = module.replace(".", "/")
                paths |= {posixpath.normpath(posixpath.join(r, stem + end)) for r in roots for end in (".py", "/__main__.py")}
    tools = {posixpath.basename(t) for a in test for t in a.split()}
    runs_pytest = not test or bool(tools & {"pytest", "py.test"})
    return _Commands(frozenset(p.lower() for p in paths), TEST_FILE if runs_pytest else UNITTEST_FILE)


def command_rules(manifest) -> _Commands:
    """Rules for ``manifest``; an object that only carries the edit globs has no commands to protect."""
    return _command_rules(tuple(getattr(manifest, "test_command", None) or ()),
                          tuple(getattr(manifest, "probe_command", None) or ()),
                          tuple(getattr(manifest, "repo_setup_commands", None) or ()))


def _protected(path: str, commands: _Commands) -> Optional[tuple]:
    """Built-in denials that no manifest can lift: (code, explanation) or None."""
    parts = [p.lower() for p in path.split("/")]
    name = parts[-1]
    modules = {p[:-3] if p.endswith(".py") else p for p in parts}
    if name in TEST_CONFIG_NAMES or "conftest" in modules:
        return "test_config", "test, lint or type-check configuration"
    if name in DEPENDENCY_NAMES or DEPENDENCY_FILE.match(name) \
            or (DEPENDENCY_DIRS & set(parts[:-1]) and not name.endswith(".py")):
        return "dependency_pins", "dependency or build declaration"
    if TEST_DIRS & set(parts[:-1]) or TEST_FILE.match(name) or commands.test_file.match(name):
        return "test_file", "test source"
    if STARTUP_MODULES & modules:
        return "startup_module", "module imported automatically at interpreter start-up"
    if "/".join(parts) in commands.paths:
        return "verification_command", "file run or named by a registered test, probe or setup command"
    return None


def _crosses_symlink(tree: Path, path: str) -> bool:
    current = tree
    for part in path.split("/"):
        current = current / part
        if current.is_symlink():
            return True
    return False


def _suppression_counts(hunks) -> Counter:
    counts = Counter()
    for lines in hunks:
        text = "\n".join(lines)
        found = [(code, m) for line in lines for code, regex in _COMMENT_SUPPRESSIONS for m in regex.finditer(line)]
        found += [(code, m) for code, regex in _CODE_SUPPRESSIONS for m in regex.finditer(text)]
        for code, match in found:
            token = " ".join(match.groups()) or re.sub(r"\s+", "", match.group(0))
            counts[(code, token.lower())] += 1
    return counts


def _suppression_violations(fp: FilePatch) -> list:
    """Suppressions present more often on the new side of the hunks than on the old side.

    Comparing counts lets a migrated line keep a suppression it already had;
    widening one (``noqa: E501`` to ``noqa``) is a different token and is rejected.
    """
    extra = _suppression_counts(new for _, new in fp.sides) - _suppression_counts(old for old, _ in fp.sides)
    return [Violation(code, fp.path, f"adds {token!r}") for code, token in sorted(extra)]


def _path_violations(path: str, manifest, commands: _Commands, tree: Optional[Path]) -> list:
    reason = _unsafe_path(path)
    if reason:
        return [Violation("path_traversal", path, reason)]
    found = []
    protected = _protected(path, commands)
    if protected:
        found.append(Violation(protected[0], path, protected[1]))
    if not path.endswith(".py"):
        found.append(Violation("not_python_source", path, "only Python source files may be edited"))
    if not any(glob_match(path, g) for g in manifest.edit_allowlist):
        found.append(Violation("outside_allowlist", path, "matches no edit_allowlist pattern"))
    denied = [g for g in manifest.edit_denylist if glob_match(path, g)]
    if denied:
        found.append(Violation("denylisted", path, f"matches edit_denylist pattern {denied[0]!r}"))
    if tree is not None and _crosses_symlink(tree, path):
        found.append(Violation("symlink", path, "path is or passes through a symlink in the checkout"))
    return found


def _change_violations(fp: FilePatch) -> list:
    found = []
    modes = {fp.old_mode, fp.new_mode, fp.index_mode}
    if SYMLINK_MODE in modes:
        found.append(Violation("symlink", fp.path, "patch creates, edits or removes a symlink"))
    elif GITLINK_MODE in modes:
        found.append(Violation("submodule", fp.path, "patch changes a submodule pointer"))
    elif fp.kind == "add" and fp.new_mode not in (None, REGULAR_MODE):
        found.append(Violation("mode_change", fp.path, f"new file must have mode {REGULAR_MODE}, not {fp.new_mode}"))
    elif fp.kind not in ("add", "delete") and (fp.old_mode or fp.new_mode):  # these headers exist only for a change
        found.append(Violation("mode_change", fp.path, f"mode {fp.old_mode} -> {fp.new_mode}"))
    if fp.kind in ("rename", "copy"):
        found.append(Violation(fp.kind, fp.path, f"{fp.kind} of {fp.old_path!r}"))
    if fp.binary:
        found.append(Violation("binary_patch", fp.path, "binary changes are not allowed"))
    return found


def evaluate_policy(patch: str, manifest, tree: Optional[Path] = None) -> PolicyResult:
    """Check a patch against the built-in rules and the manifest's globs.

    ``tree`` is the clean checkout; without it, symlinks already present in
    the repository cannot be detected and only the patch text is judged.
    """
    try:
        files = parse_patch(patch)
    except PatchParseError as exc:
        return PolicyResult((), (Violation("malformed_patch", None, str(exc)),))
    violations = []
    commands = command_rules(manifest)
    seen = Counter(p for fp in files for p in fp.paths)
    violations += [Violation("malformed_patch", p, "file appears more than once") for p, n in seen.items() if n > 1]
    for fp in files:
        for path in fp.paths:
            violations += _path_violations(path, manifest, commands, tree)
        violations += _change_violations(fp)
        violations += _suppression_violations(fp)
    return PolicyResult(files, tuple(dict.fromkeys(violations)))
