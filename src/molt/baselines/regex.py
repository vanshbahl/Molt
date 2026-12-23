"""Arm E: transparent, ordered text substitutions stored as data.

There is no syntax tree and no name resolution here. A pattern file lists
Python regular expressions applied in order to the same production files the
engine considers. Whatever the patterns get wrong in strings, comments or
unrelated names is part of what the arm measures.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Mapping, Union

from ..benchmark.records import sha256_json
from .base import ArmResult, make_patch, source_scope

PATTERN_SCHEMA = "molt.regex_patterns.v1"
DATA_DIR = Path(__file__).parent / "data"
FLAGS = {"MULTILINE": re.MULTILINE, "DOTALL": re.DOTALL, "IGNORECASE": re.IGNORECASE, "VERBOSE": re.VERBOSE}


class PatternError(ValueError):
    pass


def load_patterns(source: Union[str, Path, dict]) -> dict:
    """Load and compile-check a pattern file. Raises ``PatternError``."""
    data = source if isinstance(source, dict) else json.loads(Path(source).read_text(encoding="utf-8"))
    if data.get("schema") != PATTERN_SCHEMA or not data.get("migration_id"):
        raise PatternError(f"not a {PATTERN_SCHEMA} file with a migration_id")
    subs, seen = data.get("substitutions"), set()
    if not isinstance(subs, list) or not subs:
        raise PatternError("substitutions must be a non-empty list")
    for sub in subs:
        unknown = set(sub) - {"id", "pattern", "replacement", "flags", "file_must_match", "note"}
        if unknown or not sub.get("id") or sub["id"] in seen:
            raise PatternError(f"bad or duplicate substitution {sub.get('id')!r} (unknown keys {sorted(unknown)})")
        seen.add(sub["id"])
        try:
            _compiled(sub)
            if sub.get("file_must_match"):
                re.compile(sub["file_must_match"], re.MULTILINE)
        except (re.error, KeyError, TypeError) as exc:
            raise PatternError(f"{sub['id']}: {exc}") from exc
    return data


def _compiled(sub: dict):
    flags = 0
    for name in sub.get("flags") or []:
        flags |= FLAGS[name]
    pattern = re.compile(sub["pattern"], flags)
    if not isinstance(sub["replacement"], str):
        raise TypeError("replacement must be a string")
    return pattern


def substitute(text: str, patterns: dict) -> tuple:
    """Apply every substitution once, in file order. Returns ``(text, counts)``."""
    counts = {}
    for sub in patterns["substitutions"]:
        guard = sub.get("file_must_match")
        if guard and not re.search(guard, text, re.MULTILINE):
            continue
        text, n = _compiled(sub).subn(sub["replacement"], text)
        if n:
            counts[sub["id"]] = n
    return text, counts


def apply_patterns(patterns: dict, repo: Path) -> dict:
    """Transform a checkout in memory. The checkout itself is not modified."""
    before, after, hits = {}, {}, []
    for rel in source_scope(repo):
        raw = (Path(repo) / rel).read_bytes()
        text, counts = substitute(raw.decode("utf-8", "surrogateescape"), patterns)
        if counts:
            hits.append({"file": rel, "substitutions": counts})
        new = text.encode("utf-8", "surrogateescape")
        if new != raw:
            before[rel], after[rel] = raw, new
    total = sum(sum(h["substitutions"].values()) for h in hits)
    return {"patch": make_patch(before, after), "hits": hits, "count": total}


class RegexArm:
    uses_model = False

    def __init__(self, patterns_by_migration: Mapping[str, Union[str, Path, dict]]):
        self.patterns = {m: load_patterns(p) for m, p in patterns_by_migration.items()}
        for mid, data in self.patterns.items():
            if data["migration_id"] != mid:
                raise PatternError(f"patterns for {data['migration_id']!r} were given for {mid!r}")

    def fingerprint(self) -> dict:
        return {"arm": "E", "patterns": {m: sha256_json(p) for m, p in sorted(self.patterns.items())}}

    def run(self, manifest, repo, *, replicate, run_tests) -> ArmResult:
        patterns = self.patterns.get(manifest["migration_id"])
        if patterns is None:
            return ArmResult(terminal_status="not_available",
                             provenance={"reason": "no pattern file exists for this migration"})
        start = time.perf_counter()
        out = apply_patterns(patterns, repo)
        elapsed = round(time.perf_counter() - start, 6)
        return ArmResult(
            patch=out["patch"], application_s=elapsed,
            sites={"matched": out["count"], "changed": out["count"], "abstained": 0},
            provenance={"patterns_sha256": sha256_json(patterns), "hits": out["hits"],
                        "sites_note": "counts are text substitutions, not semantic sites"},
        )
