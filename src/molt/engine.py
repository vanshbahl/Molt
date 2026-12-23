"""End-to-end deterministic application of one rule bundle to one repository.

Flow (DOCS/ENGINE.md):

    load + validate rule -> discover files -> parse -> pre-filter by import
    -> for each operation in order: fresh metadata, match, rewrite
    -> re-parse every output -> unified diff
    -> copy repo to a temp dir, write outputs, run verification there
    -> classify PASS / FAIL / ABSTAIN / UNVERIFIED (a file that could not be
       analysed but may hold a site rules out PASS)
    -> (only with write=True and PASS) publish files to the repo

The repository itself is never modified unless ``write=True`` and the
result is PASS; all outputs are validated before any byte is written.
"""

from __future__ import annotations

import difflib
import os
import re
import stat
import tempfile
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence, Union

import libcst as cst
from libcst.metadata import MetadataWrapper

from . import ENGINE_VERSION
from .matcher import APPLY, FileContext, match_operation, may_have_sites, read_scopes
from .models import (
    ABSTAIN,
    ABSTAINED,
    CHANGED,
    FAIL,
    PASS,
    UNVERIFIED,
    ChangeImport,
    EngineResult,
    FileIssue,
    RenameSymbol,
    RuleBundle,
    Site,
    Verification,
)
from .parser import (
    SourceError,
    discover_python_files,
    find_reexport_uses,
    import_facts,
    is_test_path,
    mentions_any,
    parse_file,
    parse_source,
)
from .schema import RuleValidationError, load_rule
from .transformer import SiteRewriter, rewrite_functions
from .verifier import copy_repo, run_verification

SNIPPET_CHARS = 300


class WriteRefused(RuntimeError):
    """Publishing was refused or rolled back; the repository is unchanged."""


def _snippet(module: cst.Module, node: cst.CSTNode) -> str:
    return _clip(module.code_for_node(node))


def _clip(code: str) -> str:
    return code if len(code) <= SNIPPET_CHARS else code[: SNIPPET_CHARS - 1] + "…"


@dataclass
class FileOutcome:
    rel_path: str
    before: bytes
    after: bytes
    sites: list


def transform_module(module: cst.Module, rule: RuleBundle, rel_path: str, reexported: Optional[dict] = None):
    """Apply every operation in order to one module. Returns (module, sites)."""
    sites = []
    context = FileContext(rel_path, reexported or {})
    wrapper = None  # kept until an operation changes the module: building its metadata dominates the run time
    for op in rule.operations:
        if wrapper is None:
            wrapper = MetadataWrapper(module)
            facts, scopes = import_facts(wrapper.module), read_scopes(wrapper)
        decisions = match_operation(wrapper, op, facts, scopes, context)
        if not decisions:
            continue
        rewrites = {}
        for d in decisions:
            if d.decision == APPLY:
                rewrites.update(rewrite_functions(op, d))
        rewriter = SiteRewriter(rewrites)
        new_module = wrapper.module.visit(rewriter) if rewrites else wrapper.module
        for d in decisions:
            applied = d.decision == APPLY
            produced = rewriter.produced.get(id(d.node))
            after = d.after if d.after is not None or produced is None else _snippet(new_module, produced)
            sites.append(Site(
                op_id=op.id, op=op.op, file=rel_path, line=d.line, column=d.column,
                decision=CHANGED if applied else ABSTAINED, reason=d.reason,
                before=_snippet(wrapper.module, d.node) if d.before is None else _clip(d.before),
                after=_clip(after) if applied and after is not None else None,
            ))
        if rewrites:
            module, wrapper = new_module, None
    return module, sites


def transform_source(source: Union[str, bytes], rule: RuleBundle, rel_path: str = "<string>"):
    """Convenience for tests: transform one source string."""
    raw = source.encode("utf-8") if isinstance(source, str) else source
    module, sites = transform_module(parse_source(raw), rule, rel_path)
    return module.code, sites


_NO_EOL = "\\ No newline at end of file\n"
_PLAIN_PATH = re.compile(r"[^\x00-\x1f\x7f\"\\]+")


def _diff_lines(data: bytes) -> list:
    """Lines as git sees them: only ``\\n`` ends a line. ``str.splitlines``
    would also split on form feeds, U+2028, lone CRs and more."""
    *lines, rest = data.decode("utf-8", "surrogateescape").split("\n")
    return [line + "\n" for line in lines] + ([rest] if rest else [])


def _diff_path(prefix: str, rel_path: str) -> str:
    """A file name as git writes it: C-quoted if it holds control characters,
    quotes or backslashes, tab-terminated if it holds spaces."""
    path = f"{prefix}/{rel_path}"
    if not _PLAIN_PATH.fullmatch(path):
        quoted = "".join(
            f"\\{ch}" if ch in '"\\' else f"\\{ord(ch):03o}" if ord(ch) < 0x20 or ord(ch) == 0x7F else ch for ch in path
        )
        return f'"{quoted}"'
    return path + "\t" if " " in path else path


def unified_diff(outcomes: Sequence[FileOutcome]) -> str:
    """A patch that ``git apply`` accepts.

    Bytes that are not valid UTF-8 appear as lone surrogates
    (``surrogateescape``); :func:`diff_bytes` restores them exactly.
    """
    chunks = []
    for o in outcomes:
        if o.before == o.after:
            continue
        lines = difflib.unified_diff(
            _diff_lines(o.before), _diff_lines(o.after),
            fromfile=_diff_path("a", o.rel_path), tofile=_diff_path("b", o.rel_path),
        )
        for line in lines:
            chunks.append(line)
            if not line.endswith("\n"):
                chunks.append("\n" + _NO_EOL)
    return "".join(chunks)


def diff_bytes(diff: str) -> bytes:
    """The patch file content for ``EngineResult.diff``. Use this instead of
    ``diff.encode()``, which fails on patches for non-UTF-8 sources."""
    return diff.encode("utf-8", "surrogateescape")


def _checked_target(root: Path, outcome: FileOutcome) -> Path:
    """The path to replace, provided it is a regular file reached without
    symlinks inside ``root`` that still has the content that was analysed."""
    rel = Path(outcome.rel_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise WriteRefused(f"{outcome.rel_path}: path leaves the repository")
    root = root.resolve()
    target = root / rel
    if target.is_symlink() or target.resolve() != target:
        raise WriteRefused(f"{outcome.rel_path}: path goes through a symlink")
    try:
        current = target.read_bytes()
    except OSError as exc:
        raise WriteRefused(f"{outcome.rel_path}: {exc.strerror or exc}") from exc
    if current != outcome.before:
        raise WriteRefused(f"{outcome.rel_path}: file changed since it was analysed")
    return target


def _write_beside(target: Path, data: bytes) -> Path:
    """Write ``data`` to a new temp file next to ``target`` with its mode bits."""
    fd, name = tempfile.mkstemp(prefix=f".{target.name[:100]}.", suffix=".molt-tmp", dir=target.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp, stat.S_IMODE(target.stat().st_mode))
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def _write_files(root: Path, outcomes: Sequence[FileOutcome]) -> None:
    """Replace every changed file, or none.

    All targets are checked and all new contents are on disk before the first
    replacement. If a replacement fails, those already made are undone.
    """
    changed = [o for o in outcomes if o.before != o.after]
    targets = [_checked_target(root, o) for o in changed]
    staged, replaced = [], []
    try:
        for target, outcome in zip(targets, changed):
            staged.append(_write_beside(target, outcome.after))
        for target, tmp, outcome in zip(targets, staged, changed):
            os.replace(tmp, target)
            replaced.append((target, outcome))
    except OSError as exc:
        for target, outcome in replaced:
            os.replace(_write_beside(target, outcome.before), target)
        raise WriteRefused(f"could not write files: {exc}") from exc
    finally:
        for tmp in staged:
            tmp.unlink(missing_ok=True)


def _compiles(source: bytes) -> bool:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            compile(source, "<molt>", "exec", dont_inherit=True)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    return True


def _output_problem(before: bytes, after: bytes) -> Optional[str]:
    """Why ``after`` must not be published, or None.

    LibCST accepts some programs CPython rejects, so an output must also
    compile whenever its input did under the running interpreter."""
    try:
        parse_source(after)
    except SourceError as exc:
        return str(exc)
    if _compiles(before) and not _compiles(after):
        return "output is not valid Python although the input was"
    return None


def _transform_file(parsed, rule: RuleBundle, reexported: dict) -> tuple:
    """``(after, sites, issue)`` for one parsed file. Never raises for a
    problem confined to this file; it is reported and the file left alone."""
    rel, before = parsed.rel_path, parsed.source
    try:
        new_module, sites = transform_module(parsed.module, rule, rel, reexported)
        after = new_module.bytes
    except RecursionError:
        return before, [], FileIssue(rel, "analysis_error", "code nested or chained too deeply to analyse")
    except Exception as exc:  # LibCST metadata/codegen defects must not hide other files' results
        return before, [], FileIssue(rel, "analysis_error", f"{type(exc).__name__}: {exc}")
    if not any(s.decision == CHANGED for s in sites):
        return before, sites, None  # LibCST does not round-trip every byte (e.g. form feeds)
    if parsed.module.bytes != before:
        reason = "file does not round-trip through LibCST (e.g. it contains form feeds); editing it would change other bytes"
        return before, [_as_abstained(s, reason) for s in sites], None
    problem = _output_problem(before, after)
    if problem is not None:
        reason = "engine produced unparsable output; file left unchanged"
        # Its sites are on record as abstentions, so the issue itself hides nothing.
        return before, [_as_abstained(s, reason) for s in sites], FileIssue(rel, "invalid_output", problem, blocks_pass=False)
    return after, sites, None


def _rule_summary(rule: Optional[RuleBundle], rule_path: str) -> dict:
    if rule is None:
        return {"path": rule_path}
    return {"path": rule_path, "bundle_id": rule.bundle_id, "bundle_version": rule.bundle_version, "sha256": rule.sha256}


def apply_rule(
    rule_source: Union[str, Path, dict],
    repo: Union[str, Path],
    *,
    verify_command: Optional[Sequence[str]] = None,
    write: bool = False,
    include_tests: bool = False,
    timeout_s: float = 300,
    repo_label: Optional[str] = None,
) -> EngineResult:
    repo = Path(repo).resolve()
    rule_label = rule_source if isinstance(rule_source, (str, Path)) else "<dict>"
    repo_info = {"path": repo_label or repo.name, "files_scanned": 0, "files_with_candidates": 0, "files_changed": 0}
    base = dict(engine_version=ENGINE_VERSION, dry_run=not write, repo=repo_info)

    try:
        rule = load_rule(rule_source)
    except RuleValidationError as exc:
        return EngineResult(
            status=FAIL, reason="rule_invalid: the rule failed schema/semantic validation; nothing was applied",
            rule=_rule_summary(None, str(rule_label)), summary=_summary([]), rule_errors=[str(i) for i in exc.issues],
            verification=Verification([], "not_run"), **base,
        )

    if not repo.is_dir():
        return EngineResult(
            status=FAIL, reason="repo_invalid: the repository path is not a directory; nothing was applied",
            rule=_rule_summary(rule, str(rule_label)), summary=_summary([]), verification=Verification([], "not_run"), **base,
        )

    rule_modules = rule.modules()
    outcomes, sites, issues = [], [], []

    def on_unreadable(rel: str, detail: str) -> None:
        issues.append(FileIssue(rel, "parse_error", f"cannot list directory: {detail}"))

    def on_skipped(rel: str) -> None:
        relevant = _files_mentioning(repo, rel, rule_modules, include_tests)
        if relevant:
            issues.append(FileIssue(rel, "skipped_directory", "taken for generated output or an environment because of its name, "
                                    f"but {len(relevant)} file(s) mention the rule's module: {', '.join(relevant[:5])}"))

    files = discover_python_files(repo, include_tests=include_tests, on_unreadable=on_unreadable, on_skipped=on_skipped)
    reexports = _find_reexports(repo, rule)
    repo_info["files_scanned"] = len(files)
    for rel in files:
        parsed = parse_file(repo, rel)
        if parsed.module is None:
            may_hide_site = parsed.unreadable or mentions_any(parsed.source, rule_modules)
            issues.append(FileIssue(rel, "parse_error", parsed.error, blocks_pass=may_hide_site))
            continue
        try:
            relevant = may_have_sites(rule, import_facts(parsed.module), rel)
        except RecursionError:
            relevant = mentions_any(parsed.source, rule_modules)  # reported by _transform_file below
        if not relevant:
            continue  # no import of the rule's library: no candidate syntax
        repo_info["files_with_candidates"] += 1
        after, file_sites, issue = _transform_file(parsed, rule, reexports.get(rel, {}))
        if issue is not None:
            issues.append(issue)
        sites.extend(file_sites)
        outcomes.append(FileOutcome(rel, parsed.source, after, file_sites))

    unanalysed = [i.file for i in issues if i.blocks_pass]
    changed_files = [o for o in outcomes if o.before != o.after]
    repo_info["files_changed"] = len(changed_files)
    summary = _summary(sites)
    result = EngineResult(
        status=ABSTAIN, reason="", rule=_rule_summary(rule, str(rule_label)), summary=summary,
        sites=sites, file_issues=issues, diff=unified_diff(outcomes), **base,
    )

    if not changed_files:
        if summary["abstained"]:
            result.reason = "no_safe_transformation: every candidate site abstained"
        elif unanalysed:
            result.reason = f"no_safe_transformation: no site found, but {_unanalysed_note(unanalysed)}"
        else:
            result.reason = "no_applicable_sites: nothing in the repository matches the rule"
        result.verification = Verification(list(verify_command or []), "not_run")
        return result

    if verify_command:
        with tempfile.TemporaryDirectory(prefix="molt-verify-") as tmp:
            workdir = Path(tmp) / "repo"
            try:
                copy_repo(repo, workdir)
                _write_files(workdir, changed_files)
            except (OSError, WriteRefused) as exc:  # shutil.Error is an OSError
                result.verification = Verification(list(verify_command), "error", stderr_tail=f"could not prepare the copy: {exc}"[:4000])
            else:
                result.verification = run_verification(verify_command, workdir, timeout_s, original=repo)
    else:
        result.verification = Verification([], "not_run")

    v = result.verification.status
    if v == "not_run":
        result.status, result.reason = UNVERIFIED, "no verification command: the transformation is untested"
    elif v == "error":
        result.status, result.reason = FAIL, "verification_error: the transformed repository was not tested (see stderr_tail)"
    elif v != "pass":
        result.status, result.reason = FAIL, f"verification_{v}: the transformed repository did not pass"
    elif summary["abstained"] or unanalysed:
        gaps = [f"{summary['abstained']} site(s) abstained and still need a human"] if summary["abstained"] else []
        gaps += [_unanalysed_note(unanalysed)] if unanalysed else []
        result.status, result.reason = ABSTAIN, f"partial: verification passed but {'; '.join(gaps)}"
    else:
        result.status, result.reason = PASS, "all candidate sites changed and verification passed"

    if write and result.status == PASS:
        try:
            _write_files(repo, changed_files)
            result.written = True
        except WriteRefused as exc:
            result.status, result.reason = FAIL, f"write_refused: verification passed but nothing was written: {exc}"
    return result


def _find_reexports(repo: Path, rule: RuleBundle) -> dict:
    """Uses, anywhere in the repository including tests, of names the rule may
    rename or drop from another module's namespace."""
    names = {op.old_attr for op in rule.operations if isinstance(op, RenameSymbol)}
    names |= {op.name for op in rule.operations if isinstance(op, ChangeImport)}
    if not names:
        return {}
    return find_reexport_uses(repo, discover_python_files(repo, include_tests=True), names)


def _files_mentioning(repo: Path, directory: str, modules: set, include_tests: bool) -> list:
    """Python files under a skipped directory that mention one of ``modules``."""
    found = []
    for path in sorted((repo / directory).rglob("*.py")):
        rel = path.relative_to(repo)
        if path.is_symlink() or not path.is_file() or (is_test_path(rel) and not include_tests):
            continue
        try:
            relevant = mentions_any(path.read_bytes(), modules)
        except OSError:
            relevant = True
        if relevant:
            found.append(rel.as_posix())
    return found


def _unanalysed_note(files: list) -> str:
    return f"{len(files)} file(s) or directories that may contain sites could not be analysed (see file_issues): {', '.join(files[:5])}"


def _as_abstained(site: Site, reason: str) -> Site:
    site.decision, site.reason, site.after = ABSTAINED, reason, None
    return site


def _summary(sites) -> dict:
    changed = sum(1 for s in sites if s.decision == CHANGED)
    abstained = sum(1 for s in sites if s.decision == ABSTAINED)
    return {"matched": changed + abstained, "changed": changed, "abstained": abstained}
