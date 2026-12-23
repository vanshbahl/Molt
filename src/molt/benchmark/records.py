"""Record formats shared by the benchmark: canonical JSON, JSONL and run records.

A run record is one arm x repository x replicate. Missing measurements are
``None`` ("unavailable") and stay ``None`` through every sum; they are never
turned into zero.
"""

from __future__ import annotations

import hashlib
import json
import os
from fractions import Fraction
from pathlib import Path
from typing import Iterable, Optional, Union

RUN_RECORD_SCHEMA = "molt.run_record.v1"
MANIFEST_SCHEMA = "molt.repo_manifest.v1"
VERIFICATION_SCHEMA = "molt.verification.v1"

ARMS = ("A", "B", "C", "D", "E", "F")
ARM_NAMES = {
    "A": "Direct LLM",
    "B": "Direct LLM + exemplar",
    "C": "Molt, no repair",
    "D": "Molt + repair",
    "E": "Regex/text",
    "F": "Official/expert",
}
PARTITIONS = ("development", "held_out")
SUCCESS = "success"
NOT_AVAILABLE = "not_available"
INFRASTRUCTURE_ERROR = "infrastructure_error"
TERMINAL_STATUSES = (
    SUCCESS, "verification_failed", "abstained", "invalid_rule", "forbidden_edit",
    "budget_exhausted", "timeout", INFRASTRUCTURE_ERROR, NOT_AVAILABLE,
)
VERIFICATION_STATUSES = (
    "success", "policy_violation", "install_failure", "wrong_dependency_version", "syntax_error",
    "test_failure", "collection_changed", "probe_failure", "timeout", "infrastructure_error",
)
STAGES = ("policy", "install", "version_check", "syntax", "tests", "probe")
STAGE_STATUSES = ("pass", "fail", "timeout", "error", "not_run", "not_applicable")
TOKEN_KEYS = ("prompt_tokens", "cached_prompt_tokens", "output_tokens", "thinking_tokens")
RUNTIME_KEYS = ("generation", "application", "verification")
RUN_RECORD_KEYS = (
    "schema", "run_id", "migration_id", "repo_id", "family_id", "partition", "arm", "replicate",
    "terminal_status", "patch_sha256", "patch_path", "verification", "sites", "usage", "cost_usd",
    "cost_basis", "runtime_s", "rule_sha256", "infrastructure_retries", "provenance",
)

# An arm that made no model call used exactly zero tokens: this is a known zero,
# not a missing measurement.
NO_MODEL_CALLS = {"calls": 0, **{k: 0 for k in TOKEN_KEYS}}


class RecordError(ValueError):
    """A record or JSONL file violates its format."""


# ---------------------------------------------------------------------------
# Hashing and JSONL
# ---------------------------------------------------------------------------


def canonical_json(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8", "surrogateescape"))


def _json_bytes(obj) -> bytes:
    """Canonical JSON as UTF-8. A lone surrogate, which UTF-8 cannot hold, becomes its JSON escape."""
    return canonical_json(obj).encode("utf-8", "backslashreplace")


def sha256_json(obj) -> str:
    return sha256_bytes(_json_bytes(obj))


def sha256_file(path: Union[str, Path]) -> str:
    return sha256_bytes(Path(path).read_bytes())


def order_key(*parts) -> str:
    """The protocol's deterministic ordering key: sha256 of colon-joined parts."""
    return sha256_text(":".join(str(p) for p in parts))


def read_jsonl(path: Union[str, Path]) -> list:
    """Read a JSONL file; any malformed line is an error. A missing file is empty."""
    path = Path(path)
    if not path.exists():
        return []
    out = []
    for n, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            raise RecordError(f"{path.name}:{n}: not valid JSON: {exc}") from exc
        if not isinstance(obj, dict):
            raise RecordError(f"{path.name}:{n}: expected a JSON object")
        out.append(obj)
    return out


def append_jsonl(path: Union[str, Path], obj: dict) -> None:
    """Append one line and flush it to disk before returning."""
    with open(path, "ab") as fh:
        fh.write(_json_bytes(obj) + b"\n")
        fh.flush()
        os.fsync(fh.fileno())


def recover_torn_tail(path: Union[str, Path]) -> Optional[str]:
    """Move an unterminated last line (a crash during append) to ``<file>.torn``.

    Complete lines are never touched. Returns the removed text, if any.
    """
    path = Path(path)
    if not path.exists():
        return None
    data = path.read_bytes()
    if not data or data.endswith(b"\n"):
        return None
    keep = data.rfind(b"\n") + 1
    tail = data[keep:]
    with open(path.with_name(path.name + ".torn"), "ab") as fh:
        fh.write(tail + b"\n")
    with open(path, "r+b") as fh:
        fh.truncate(keep)
    return tail.decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# Usage and cost arithmetic
# ---------------------------------------------------------------------------


def exact_sum(values: Iterable) -> Optional[Fraction]:
    """Sum of the values as written in decimal, or None as soon as one is unavailable."""
    total = Fraction(0)
    for v in values:
        if v is None:
            return None
        total += Fraction(str(v))
    return total


def add_known(values: Iterable) -> Optional[float]:
    """``exact_sum`` for output: an int when every addend is an int, otherwise a float."""
    values = list(values)
    total = exact_sum(values)
    return total if total is None else int(total) if all(isinstance(v, int) for v in values) else float(total)


def sum_usage(usages: Iterable[Optional[dict]]) -> Optional[dict]:
    """Field-wise total of usage dicts; an unknown usage makes the total unknown."""
    usages = list(usages)
    if any(u is None for u in usages):
        return None
    return {k: add_known(u.get(k) for u in usages) for k in ("calls",) + TOKEN_KEYS}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def stage_field(verification: Optional[dict], name: str, key: str):
    for stage in (verification or {}).get("stages") or []:
        if stage.get("name") == name:
            return stage.get(key)
    return None


def stage_status(verification: Optional[dict], name: str) -> Optional[str]:
    return stage_field(verification, name, "status")


def verification_issues(record, *, repo_id=None, commit_sha=None, require_probe: bool = False,
                        require_baseline: bool = False) -> list:
    """Structural problems of a verification record, including claims of success
    that its own stages do not support.

    With ``require_baseline`` a success must have been compared with an
    old-version run: without one, lost or newly skipped tests go unnoticed.
    """
    if not isinstance(record, dict):
        return ["verification record is not an object"]
    out = []
    if record.get("schema") != VERIFICATION_SCHEMA:
        out.append(f"schema is {record.get('schema')!r}, expected {VERIFICATION_SCHEMA!r}")
    if record.get("status") not in VERIFICATION_STATUSES:
        out.append(f"unknown verification status {record.get('status')!r}")
    if repo_id is not None and record.get("repo_id") != repo_id:
        out.append(f"record is for repository {record.get('repo_id')!r}, expected {repo_id!r}")
    if commit_sha is not None and record.get("commit_sha") != commit_sha:
        out.append(f"record is for commit {record.get('commit_sha')!r}, expected {commit_sha!r}")
    stages = record.get("stages")
    if not isinstance(stages, list):
        return out + ["stages is not a list"]
    for s in stages:
        if not isinstance(s, dict) or s.get("name") not in STAGES or s.get("status") not in STAGE_STATUSES:
            return out + [f"malformed stage {s!r}"]
    if record.get("status") == "success":
        bad = [s["name"] for s in stages if s["status"] in ("fail", "timeout", "error")]
        if bad:
            out.append(f"claims success but stage(s) {bad} did not pass")
        if stage_status(record, "tests") != "pass":
            out.append("claims success but the tests stage did not pass")
        if require_probe and stage_status(record, "probe") != "pass":
            out.append("claims success but the manifest's probe did not pass")
        if require_baseline and (stage_field(record, "tests", "detail") or {}).get("baseline") != "compared":
            out.append("claims success but its tests were not compared with an old-version baseline")
    return out


def _is_count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _is_amount(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0


def run_record_issues(rec) -> list:
    """Every way ``rec`` violates ``molt.run_record.v1``. Empty means valid."""
    if not isinstance(rec, dict):
        return ["run record is not an object"]
    missing = [k for k in RUN_RECORD_KEYS if k not in rec]
    extra = sorted(set(rec) - set(RUN_RECORD_KEYS))
    if missing or extra:
        return [f"missing keys {missing}, unexpected keys {extra}"]
    out = []
    if rec["schema"] != RUN_RECORD_SCHEMA:
        out.append(f"schema is {rec['schema']!r}")
    for key, allowed in (("arm", ARMS), ("partition", PARTITIONS), ("terminal_status", TERMINAL_STATUSES)):
        if rec[key] not in allowed:
            out.append(f"{key} is {rec[key]!r}")
    for key in ("run_id", "migration_id", "repo_id", "family_id", "cost_basis"):
        if not isinstance(rec[key], str) or not rec[key]:
            out.append(f"{key} must be a non-empty string")
    if not _is_count(rec["replicate"]):
        out.append("replicate must be a non-negative integer")
    if not _is_count(rec["infrastructure_retries"]) or rec["infrastructure_retries"] > 2:
        out.append("infrastructure_retries must be 0, 1 or 2")
    if rec["cost_usd"] is not None and not _is_amount(rec["cost_usd"]):
        out.append("cost_usd must be null or a non-negative number")
    if rec["usage"] is not None:
        if not isinstance(rec["usage"], dict) or set(rec["usage"]) != {"calls", *TOKEN_KEYS}:
            out.append("usage has the wrong keys")
        elif any(v is not None and not _is_count(v) for v in rec["usage"].values()):
            out.append("usage values must be null or non-negative integers")
    if rec["sites"] is not None:
        s = rec["sites"]
        if not isinstance(s, dict) or set(s) != {"matched", "changed", "abstained"} or not all(map(_is_count, s.values())):
            out.append("sites must hold matched/changed/abstained counts")
    rt = rec["runtime_s"]
    if not isinstance(rt, dict) or set(rt) != set(RUNTIME_KEYS):
        out.append("runtime_s has the wrong keys")
    elif any(v is not None and not _is_amount(v) for v in rt.values()):
        out.append("runtime_s values must be null or non-negative numbers")
    if not isinstance(rec["provenance"], dict):
        out.append("provenance must be an object")
    if rec["verification"] is not None:
        out += verification_issues(rec["verification"], repo_id=rec["repo_id"], require_baseline=rec["terminal_status"] == SUCCESS)
    if rec["terminal_status"] == SUCCESS and (rec["verification"] or {}).get("status") != "success":
        out.append("terminal_status success requires a successful verification record")
    return out


def check_run_records(records: Iterable[dict]) -> list:
    """Validate a list of run records and reject duplicate run ids."""
    records = list(records)
    seen = set()
    for i, rec in enumerate(records):
        issues = run_record_issues(rec)
        if issues:
            raise RecordError(f"run record {i}: {'; '.join(issues)}")
        if rec["run_id"] in seen:
            raise RecordError(f"duplicate run_id {rec['run_id']!r}")
        seen.add(rec["run_id"])
    return records
