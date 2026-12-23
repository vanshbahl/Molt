"""The arm interface and the file-scope and patch helpers every arm shares.

An arm receives a clean checkout of one repository and returns a patch. It
never returns a verdict: the runner verifies every patch with the same
verifier. An arm cannot see final-probe output or any other repository.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Optional, Protocol

from ..benchmark.records import NO_MODEL_CALLS
from ..parser import discover_python_files
from ..verification.policy import evaluate_policy

NO_MODEL_COST_BASIS = "no model calls were made; local compute is not priced"


@dataclass
class ArmResult:
    """What one arm did to one repository.

    ``terminal_status`` is None when the patch should decide the outcome by
    verification. With ``verify_anyway`` the status is a method limit (for
    example an exhausted budget) that a successful verification overrides.
    """

    patch: str = ""
    terminal_status: Optional[str] = None
    verify_anyway: bool = False
    sites: Optional[dict] = None
    usage: Optional[dict] = field(default_factory=lambda: dict(NO_MODEL_CALLS))
    cost_usd: Optional[float] = 0.0
    cost_basis: str = NO_MODEL_COST_BASIS
    generation_s: Optional[float] = None
    application_s: Optional[float] = None
    rule_sha256: Optional[str] = None
    provenance: dict = field(default_factory=dict)
    artifacts: dict = field(default_factory=dict)  # file name -> text, stored beside the run


class ArmFailed(RuntimeError):
    """Infrastructure stopped the arm. Carries what the attempt already used."""

    def __init__(self, message: str, usage: Optional[dict] = None, cost_usd: Optional[float] = None,
                 cost_basis: Optional[str] = None, artifacts: Optional[Mapping] = None):
        super().__init__(message)
        self.usage, self.cost_usd, self.cost_basis = usage, cost_usd, cost_basis
        self.artifacts = dict(artifacts or {})  # file name -> text, as in ArmResult


class ArmPaused(ArmFailed):
    """A quota or permission gate closed. The run must stop, not retry."""


class Arm(Protocol):
    """``uses_model`` tells the runner whether a crashed attempt has unknown usage."""

    uses_model: bool

    def fingerprint(self) -> dict: ...

    def run(self, manifest: Mapping, repo: Path, *, replicate: int, run_tests: Callable[[str], dict]) -> ArmResult: ...


# ---------------------------------------------------------------------------
# File scope
# ---------------------------------------------------------------------------


def source_scope(repo: Path) -> list:
    """The files the Molt engine would consider: production ``*.py``, no tests."""
    return discover_python_files(repo)


def may_edit(path: str, manifest: Mapping) -> bool:
    """The production-source write scope shared by all arms.

    This is the same rule the verifier's policy stage enforces on the finished
    patch, applied early so that a model learns about a refused edit at once.
    """
    probe = make_patch({path: b"a = 1\n"}, {path: b"a = 2\n"})
    return evaluate_policy(probe, _Globs(manifest)).ok


class _Globs:
    """The two manifest fields the policy reads, without validating a full manifest."""

    def __init__(self, manifest: Mapping):
        self.edit_allowlist = tuple(manifest.get("edit_allowlist") or ())
        self.edit_denylist = tuple(manifest.get("edit_denylist") or ())


# ---------------------------------------------------------------------------
# Patches
# ---------------------------------------------------------------------------


def _lines(data: bytes) -> list:
    """Split on ``\\n`` only: git does the same, unlike ``str.splitlines``."""
    parts = data.decode("utf-8", "surrogateescape").split("\n")
    return [p + "\n" for p in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def make_patch(before: Mapping[str, Optional[bytes]], after: Mapping[str, Optional[bytes]], context: int = 3) -> str:
    """Unified diff for ``git apply``. None or an absent key means "no such file"."""
    out = []
    for path in sorted(set(before) | set(after)):
        old, new = before.get(path), after.get(path)
        if old == new:
            continue
        a, b, tab = f"a/{path}", f"b/{path}", "\t" if " " in path else ""
        out.append(f"diff --git {a} {b}\n")
        if old is None:
            out.append("new file mode 100644\n")
        if new is None:
            out.append("deleted file mode 100644\n")
        diff = difflib.unified_diff(
            _lines(old or b""), _lines(new or b""),
            fromfile="/dev/null" if old is None else a + tab, tofile="/dev/null" if new is None else b + tab, n=context,
        )
        for line in diff:
            out.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(out)


HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class ChangedBlock:
    """One contiguous run of removed and added lines in a patch."""

    file: str
    old_line: int  # first removed line, or the line after which text was inserted
    old_count: int
    before: str
    after: str


def _patch_path(header: str) -> str:
    name = header[4:].rstrip("\n").split("\t")[0]
    return name[2:] if name[:2] in ("a/", "b/") else name


def changed_blocks(patch: str) -> list:
    """Changed line blocks of a unified diff, identical in meaning for every arm."""
    blocks, old_path, path, lines, i = [], None, None, patch.split("\n"), 0
    while i < len(lines):
        line = lines[i]
        match = HUNK.match(line)
        if line.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
            old_path, new_path = _patch_path(line), _patch_path(lines[i + 1])
            path = old_path if new_path == "/dev/null" else new_path
            i += 2
            continue
        i += 1
        if not match:
            continue
        old_no, old_left = int(match[1]), int(match[2] or 1)
        if old_left == 0:  # "-5,0" names the line before the insertion
            old_no += 1
        new_left = int(match[4] or 1)
        removed, added, start = [], [], None

        def flush():
            if removed or added:
                blocks.append(ChangedBlock(path, start, len(removed), "\n".join(removed), "\n".join(added)))

        while i < len(lines) and (old_left > 0 or new_left > 0):
            tag, text = lines[i][:1], lines[i][1:]
            i += 1
            if tag == "\\":
                continue
            if tag in ("-", "+"):
                if start is None:
                    start = old_no if tag == "-" else max(old_no - 1, 0)
                if tag == "-":
                    removed.append(text)
                    old_no, old_left = old_no + 1, old_left - 1
                else:
                    added.append(text)
                    new_left -= 1
                continue
            flush()
            removed, added, start = [], [], None
            old_no, old_left, new_left = old_no + 1, old_left - 1, new_left - 1
        flush()
    return blocks


def patch_files(patch: str) -> list:
    return sorted({b.file for b in changed_blocks(patch)})
