"""Repository discovery and LibCST parsing.

File discovery is deliberately conservative: sorted order for determinism,
no symlinks followed, and test files excluded by default because the
experiment contract forbids methods from editing existing tests.
"""

from __future__ import annotations

import ast
import fnmatch
import os
import re
import warnings
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Optional

import libcst as cst
from libcst.helpers import get_full_name_for_node

# Never first-party source, wherever they are.
ALWAYS_EXCLUDED = {
    ".git", ".hg", ".svn", ".venv", ".env", ".tox", ".nox", "__pycache__",
    "node_modules", "site-packages", ".mypy_cache", ".pytest_cache", ".eggs",
}
# Generated output or an environment at a project root, but also ordinary package names.
ROOT_EXCLUDED = {"build", "dist", "env", "venv"}
EXCLUDED_DIRS = ALWAYS_EXCLUDED | ROOT_EXCLUDED
TEST_PATTERNS = ("test_*.py", "*_test.py", "test.py", "tests.py", "conftest.py")
TEST_DIRS = {"tests", "test", "testing"}


def is_test_path(rel: Path) -> bool:
    return any(part in TEST_DIRS for part in rel.parts[:-1]) or any(
        fnmatch.fnmatch(rel.name, pat) for pat in TEST_PATTERNS
    )


def is_environment(path: Path) -> bool:
    """Whether a directory is a virtual or conda environment."""
    return os.path.isfile(path / "pyvenv.cfg") or os.path.isdir(path / "conda-meta")  # False if unreadable


def _is_project_root(path: Path, repo: Path) -> bool:
    return path == repo or any(os.path.isfile(path / name) for name in ("pyproject.toml", "setup.py", "setup.cfg"))


def skip_directory(path: Path, repo: Path) -> bool:
    """Whether a directory is never listed as source (see ``discover_python_files``)."""
    if path.name in ALWAYS_EXCLUDED or path.name.endswith(".egg-info") or path.is_symlink() or is_environment(path):
        return True
    return path.name in ROOT_EXCLUDED and _is_project_root(path.parent, repo)


def discover_python_files(repo: Path, include_tests: bool = False, on_unreadable=None, on_skipped=None) -> list:
    """Repository-relative POSIX paths of candidate source files, sorted.

    ``on_unreadable(rel_path, detail)`` is called for directories that cannot
    be listed; without it they are skipped, as ``os.walk`` does.
    ``on_skipped(rel_path)`` is called for directories skipped only because
    of a name in ``ROOT_EXCLUDED``: they may hold first-party code after all.
    """
    repo = Path(repo)
    found = []

    def onerror(exc: OSError) -> None:
        if on_unreadable is not None:
            on_unreadable(Path(exc.filename).relative_to(repo).as_posix(), exc.strerror or str(exc))

    for dirpath, dirnames, filenames in os.walk(repo, onerror=onerror, followlinks=False):
        base = Path(dirpath)
        kept = []
        for name in sorted(dirnames):
            path = base / name
            if name in ALWAYS_EXCLUDED or name.endswith(".egg-info") or path.is_symlink() or is_environment(path):
                continue
            if name in ROOT_EXCLUDED and _is_project_root(base, repo):
                if on_skipped is not None:
                    on_skipped(path.relative_to(repo).as_posix())
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in filenames:
            path = base / name
            if not name.endswith(".py") or path.is_symlink():
                continue
            rel = path.relative_to(repo)
            if not include_tests and is_test_path(rel):
                continue
            found.append(rel.as_posix())
    return sorted(found)


@dataclass
class ParsedFile:
    rel_path: str
    source: bytes
    module: Optional[cst.Module] = None
    error: Optional[str] = None
    unreadable: bool = False


class SourceError(ValueError):
    """A source file that cannot be turned into a syntax tree."""


MAX_BRACKET_DEPTH = 200  # CPython's own tokenizer limit
_BRACKET = re.compile(rb"[()\[\]{}]")


def _reject_deep_nesting(source: bytes) -> None:
    """Refuse bracket nesting beyond CPython's limit before LibCST sees it:
    its native parser overflows the C stack and kills the process instead of
    raising. Brackets are first counted bytewise; since that also counts
    those in strings and comments, only CPython's parser may reject the file."""
    depth = deepest = 0
    for match in _BRACKET.finditer(source):
        depth += 1 if match.group() in b"([{" else -1
        deepest = max(deepest, depth)
    if deepest <= MAX_BRACKET_DEPTH:
        return
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        raise SourceError(f"brackets nested too deeply to parse safely ({exc})") from exc


def parse_source(source: bytes) -> cst.Module:
    """Parse module source, raising only :class:`SourceError`.

    LibCST lets several other exceptions out: ``SyntaxError`` and
    ``LookupError`` for unusable coding cookies, ``UnicodeDecodeError`` for
    bytes that contradict the encoding, ``RecursionError`` for deep nesting.
    """
    _reject_deep_nesting(source)
    try:
        return cst.parse_module(source)
    except cst.ParserSyntaxError as exc:
        raise SourceError(f"{exc.message} (line {exc.raw_line}, column {exc.raw_column})") from exc
    except UnicodeDecodeError as exc:
        raise SourceError(f"cannot decode source as {exc.encoding}: {exc.reason} at byte {exc.start}") from exc
    except (SyntaxError, LookupError) as exc:
        raise SourceError(f"cannot determine source encoding: {exc}") from exc
    except RecursionError as exc:
        raise SourceError("expression nested too deeply to parse") from exc


def parse_file(repo: Path, rel_path: str) -> ParsedFile:
    try:
        source = (Path(repo) / rel_path).read_bytes()
    except OSError as exc:
        return ParsedFile(rel_path, b"", error=f"cannot read file: {exc.strerror or exc}", unreadable=True)
    try:
        return ParsedFile(rel_path, source, module=parse_source(source))
    except SourceError as exc:
        return ParsedFile(rel_path, source, error=str(exc))


def mentions_any(source: bytes, names) -> bool:
    """Whether any of the ASCII identifiers occurs as a word in raw source.

    Works on bytes so that it also answers for files that do not decode.
    NUL bytes are ignored to cover UTF-16/32 text."""
    if not names:
        return False
    words = b"|".join(re.escape(n.encode("ascii")) for n in sorted(names))
    return re.search(rb"(?<![A-Za-z0-9_])(?:" + words + rb")(?![A-Za-z0-9_])", source.replace(b"\0", b"")) is not None


@dataclass
class ImportFacts:
    """Cheap, syntax-only facts about a module's imports (no metadata)."""

    modules: set = field(default_factory=set)  # top-level modules imported absolutely
    star_modules: set = field(default_factory=set)  # dotted modules with `from m import *`
    relative_imports: set = field(default_factory=set)  # (module as written after the dots or "", imported name)


class _ImportCollector(cst.CSTVisitor):
    def __init__(self) -> None:
        self.facts = ImportFacts()

    def visit_Import(self, node: cst.Import) -> bool:
        for alias in node.names:
            name = get_full_name_for_node(alias.name)
            if name:
                self.facts.modules.add(name.split(".")[0])
        return False

    def visit_ImportFrom(self, node: cst.ImportFrom) -> bool:
        name = get_full_name_for_node(node.module) if node.module is not None else ""
        if node.relative:
            if not isinstance(node.names, cst.ImportStar):
                self.facts.relative_imports.update((name, get_full_name_for_node(a.name)) for a in node.names)
            return False
        if name:
            self.facts.modules.add(name.split(".")[0])
            if isinstance(node.names, cst.ImportStar):
                self.facts.star_modules.add(name)
        return False


def import_facts(module: cst.Module) -> ImportFacts:
    collector = _ImportCollector()
    module.visit(collector)
    return collector.facts


# --------------------------------------------------------------------------
# Cross-file use of names a module merely imports (re-exports)
# --------------------------------------------------------------------------


def package_parts(rel_path: str) -> list:
    """Directory components of a repository-relative path."""
    return rel_path.split("/")[:-1]


def module_parts(rel_path: str) -> list:
    """Dotted-module components of a file, counted from the repository root."""
    parts = package_parts(rel_path)
    stem = rel_path.split("/")[-1][: -len(".py")]
    return parts if stem == "__init__" else [*parts, stem]


def resolve_relative(rel_path: str, level: int, module: str) -> Optional[str]:
    """Repository-rooted dotted path of ``from <level dots><module> import``."""
    parts = package_parts(rel_path)
    if level - 1 > len(parts):
        return None
    base = parts[: len(parts) - (level - 1)]
    return ".".join(base + ([module] if module else []))


class _NameUseCollector(cst.CSTVisitor):
    """Which modules this file may take any of ``names`` from.

    Purely syntactic: a local name stands for every module that any import in
    the file binds to it. That can name too many modules, which only causes an
    abstention. A use is missed, and a rename may then break the file, where
    the module is not reached through an import: ``m = errors; m.Name``,
    ``importlib``, a function argument.
    """

    def __init__(self, rel_path: str, names: set):
        super().__init__()
        self.rel_path, self.names = rel_path, names
        self.uses = set()  # (dotted module, is repository-rooted, name or "*")
        self.aliases = {}  # local name -> {(dotted module, is repository-rooted)}
        self.stars = set()  # {(dotted module, is repository-rooted)} of star imports
        self.attributes = []  # dotted expressions ending in one of ``names``

    def visit_Import(self, node: cst.Import) -> bool:
        for alias in node.names:
            dotted = get_full_name_for_node(alias.name)
            if alias.asname is not None:
                self._bind(get_full_name_for_node(alias.asname.name), dotted, False)
            else:
                self._bind(dotted.split(".")[0], dotted.split(".")[0], False)
        return False

    def _bind(self, local: str, module: str, rooted: bool) -> None:
        self.aliases.setdefault(local, set()).add((module, rooted))

    def visit_ImportFrom(self, node: cst.ImportFrom) -> bool:
        module = get_full_name_for_node(node.module) if node.module is not None else ""
        rooted = bool(node.relative)
        if rooted:
            module = resolve_relative(self.rel_path, len(node.relative), module)
            if module is None:
                return False
        if isinstance(node.names, cst.ImportStar):
            self.uses.add((module, rooted, "*"))
            self.stars.add((module, rooted))
            return False
        for alias in node.names:
            name = get_full_name_for_node(alias.name)
            if name in self.names:
                self.uses.add((module, rooted, name))
            local = get_full_name_for_node(alias.asname.name) if alias.asname is not None else name
            self._bind(local, f"{module}.{name}" if module else name, rooted)
        return False

    def visit_Attribute(self, node: cst.Attribute) -> None:
        if node.attr.value in self.names:
            dotted = get_full_name_for_node(node.value)
            if dotted:
                self.attributes.append((dotted, node.attr.value))

    def resolved_uses(self) -> set:
        for dotted, name in self.attributes:
            head, _, rest = dotted.partition(".")
            for module, rooted in self.aliases.get(head, ()):
                self.uses.add((f"{module}.{rest}" if rest else module, rooted, name))
        return self.uses


class _ModuleIndex:
    """Which repository files a dotted module path may denote."""

    def __init__(self, repo: Path, rel_paths, names: set):
        self.repo, self.names = Path(repo), names
        self.by_module = {}
        for rel in rel_paths:
            self.by_module.setdefault(".".join(module_parts(rel)), []).append(rel)
        self._deepest = max((dotted.count(".") + 1 for dotted in self.by_module), default=0)
        self._collected = {}

    def collect(self, rel: str) -> Optional[_NameUseCollector]:
        """The imports and uses of one file, or None if it cannot be analysed."""
        if rel not in self._collected:
            collector = _NameUseCollector(rel, self.names)
            try:
                parse_source((self.repo / rel).read_bytes()).visit(collector)
            except (OSError, SourceError, RecursionError):
                collector = None
            self._collected[rel] = collector
        return self._collected[rel]

    def _files(self, module: str, rooted: bool) -> list:
        return [rel for dotted, files in self.by_module.items()
                if dotted == module or (not rooted and dotted.endswith(f".{module}")) for rel in files]

    def providers(self, module: str, rooted: bool) -> set:
        """Files that ``module`` may denote, directly or because a package on
        the way imports a module under that name (``from . import errors as exc``)."""
        found, pending, seen = set(), [(module, rooted)], set()
        longest = self._deepest + module.count(".") + 1  # `from .x import x` in a package would grow for ever
        while pending:
            module, rooted = pending.pop()
            parts = module.split(".")
            if (module, rooted) in seen or len(parts) > longest:
                continue
            seen.add((module, rooted))
            found.update(self._files(module, rooted))
            for i in range(0 if rooted else 1, len(parts)):
                for rel in self._files(".".join(parts[:i]), rooted):
                    imports = self.collect(rel)
                    if imports is None:
                        continue
                    pending += [(".".join([target, *parts[i + 1:]]), r) for target, r in imports.aliases.get(parts[i], ())]
                    pending += [(".".join(filter(None, [star, *parts[i:]])), r) for star, r in imports.stars]
        return found


def find_reexport_uses(repo: Path, rel_paths, names: set) -> dict:
    """``{file: {name: [files that may take the name from it]}}``.

    Lets the engine see that renaming a name bound by an import would break
    another file. Test files count as users even when they are not edited. A
    file that mentions a name but cannot be analysed may take it from any file.
    """
    rel_paths = list(rel_paths)
    index = _ModuleIndex(repo, rel_paths, names)
    providers = lru_cache(maxsize=None)(index.providers)
    found = {}

    def add(provider: str, name: str, user: str) -> None:
        if provider != user:
            found.setdefault(provider, {}).setdefault(name, set()).add(user)

    for user in rel_paths:
        try:
            source = (Path(repo) / user).read_bytes()
        except OSError:
            source = None
        mentioned = {n for n in names if source is None or mentions_any(source, {n})}
        if not mentioned and re.search(rb"import\s*\(?\s*\*", source) is None:
            continue
        collector = index.collect(user)
        if collector is None:
            for name in mentioned:
                for provider in rel_paths:
                    add(provider, name, user)
            continue
        for module, rooted, name in collector.resolved_uses():
            for provider in providers(module, rooted):
                for used in names if name == "*" else [name]:
                    add(provider, used, user)
    return {rel: {name: sorted(users) for name, users in sorted(uses.items())} for rel, uses in sorted(found.items())}
