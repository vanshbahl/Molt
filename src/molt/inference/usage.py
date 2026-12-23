"""Append-only JSONL usage ledger.

One line per proposal request, successful or not. Token counts the provider
did not report stay ``null``; they are never replaced by 0 or an estimate.
Monetary cost is ``null`` unless the operator asserted that a live call costs nothing
(Gemini Free Tier, or a Claude plan with usage credits off), in which case it is 0.0 labelled as an assertion, not a measurement.
"""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
from typing import Iterable, Optional, Union

from .client import LIVE, USAGE_FIELDS

ENTRY_SCHEMA = "molt.usage_entry.v1"


class LedgerError(ValueError):
    """A ledger line or a new entry is not a valid usage entry."""


FREE_TIER_BASIS = "operator_assertion: Free Tier project without billing; not a measurement"


def cost_record(source: str, free_tier_confirmed: bool, basis: str = FREE_TIER_BASIS) -> dict:
    if source != LIVE:
        return {"cost_usd": None, "cost_basis": "not_applicable: no API request was made (replayed or fake response)"}
    if free_tier_confirmed:
        return {"cost_usd": 0.0, "cost_basis": basis}
    return {"cost_usd": None, "cost_basis": "unknown: the key's billing tier is not observable"}


def make_entry(response: dict, *, purpose: str, outcome: str, model_requested: Optional[str],
               free_tier_confirmed: bool, context: Optional[dict] = None,
               zero_cost_basis: str = FREE_TIER_BASIS) -> dict:
    """Build a ledger entry from a client result."""
    source = response.get("source", "unspecified")
    usage = response.get("usage") or {}
    attempts = response.get("attempts") or []
    return {
        "schema": ENTRY_SCHEMA,
        "recorded_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "purpose": purpose,
        "context": dict(context or {}),
        "source": source,
        "model_requested": model_requested,
        "model_version": response.get("model_version"),
        "outcome": outcome,
        "requests_sent": len(attempts) if source == LIVE else 0,
        "attempts": attempts,
        "latency_ms": response.get("latency_ms"),
        "usage": {k: usage.get(k) for k in USAGE_FIELDS},
        **cost_record(source, free_tier_confirmed, zero_cost_basis),
    }


def _check(entry: dict) -> None:
    if not isinstance(entry, dict) or entry.get("schema") != ENTRY_SCHEMA:
        raise LedgerError(f"usage entry schema must be {ENTRY_SCHEMA!r}")
    usage = entry.get("usage")
    if not isinstance(usage, dict) or set(usage) != set(USAGE_FIELDS):
        raise LedgerError("usage must list every token field, using null for unavailable values")
    for key, value in usage.items():
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise LedgerError(f"usage.{key} must be a non-negative integer or null, got {value!r}")
    if entry.get("cost_usd") is not None and not str(entry.get("cost_basis", "")).startswith("operator_assertion"):
        raise LedgerError("cost_usd must be null unless the operator asserted that calls cost nothing")


class UsageLedger:
    """Appends entries to one file. There is no update or delete operation."""

    def __init__(self, path: Union[str, Path]):
        self.path = Path(path)

    def _open(self) -> int:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)

    def check_writable(self) -> None:
        """Raise OSError if an entry could not be appended."""
        os.close(self._open())

    def append(self, entry: dict) -> dict:
        _check(entry)
        line = (json.dumps(entry, sort_keys=True) + "\n").encode("utf-8")
        fd = self._open()
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
        return entry

    def entries(self) -> list:
        if not self.path.exists():
            return []
        out = []
        for number, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), 1):
            try:
                entry = json.loads(line)
                _check(entry)
            except ValueError as exc:  # includes LedgerError and JSONDecodeError
                raise LedgerError(f"{self.path}:{number}: {exc}") from exc
            out.append(entry)
        return out

    def summary(self) -> dict:
        """Totals per response source, so replayed tokens never join live totals."""
        groups = {}
        for entry in self.entries():
            groups.setdefault(entry["source"], []).append(entry)
        return {source: {
            "entries": len(items),
            "requests_sent": sum(e["requests_sent"] for e in items),
            "outcomes": {o: sum(e["outcome"] == o for e in items) for o in sorted({e["outcome"] for e in items})},
            "tokens": token_coverage(e["usage"] for e in items),
        } for source, items in sorted(groups.items())}


def token_coverage(usages: Iterable[Optional[dict]]) -> dict:
    """Per field: the sum of reported values (null if none) and how many were missing."""
    usages = [u or {} for u in usages]
    out = {}
    for key in USAGE_FIELDS:
        values = [u[key] for u in usages if u.get(key) is not None]
        out[key] = {"reported_sum": sum(values) if values else None, "reported": len(values),
                    "missing": len(usages) - len(values)}
    return out


def strict_totals(usages: Iterable[Optional[dict]]) -> dict:
    """Run-record totals: a field is null if any call did not report it."""
    usages = list(usages)
    coverage = token_coverage(usages)
    totals = {k: (c["reported_sum"] if usages and not c["missing"] else None) for k, c in coverage.items()}
    return {"calls": len(usages), **{k: totals[k] for k in USAGE_FIELDS if k != "total_tokens"}}
