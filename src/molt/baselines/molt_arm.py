"""Arms C and D: apply one frozen rule bundle per generation replicate.

This module has no model client. C uses the untouched initial proposal and D
the bundle selected by development-only repair; both run through the same
engine with the same file scope.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

from ..benchmark.records import sha256_file
from ..engine import apply_rule
from .base import ArmResult


@dataclass(frozen=True)
class RuleSlot:
    """The frozen outcome of one generation replicate for one migration.

    ``path`` is None when generation produced no parsable bundle at all;
    ``reason`` then says why. Such a replicate stays in the denominator.
    """

    path: Optional[Path] = None
    reason: str = ""

    def digest(self) -> str:
        return sha256_file(self.path) if self.path is not None else f"no rule: {self.reason}"


class MoltArm:
    uses_model = False

    def __init__(self, arm: str, rules: Mapping[tuple, RuleSlot]):
        """``rules`` maps ``(migration_id, replicate)`` to its rule slot."""
        if arm not in ("C", "D"):
            raise ValueError("MoltArm implements arms C and D")
        for key, slot in rules.items():
            if slot.path is None and not slot.reason:
                raise ValueError(f"{key}: a missing rule needs a reason")
        self.arm = arm
        self.rules = dict(rules)

    def fingerprint(self) -> dict:
        return {"arm": self.arm, "rules": {f"{m}#r{r}": s.digest() for (m, r), s in sorted(self.rules.items())}}

    def run(self, manifest, repo, *, replicate, run_tests) -> ArmResult:
        slot = self.rules.get((manifest["migration_id"], replicate))
        if slot is None:
            raise KeyError(f"arm {self.arm} has no rule slot for {manifest['migration_id']} replicate {replicate}")
        if slot.path is None:
            return ArmResult(terminal_status="invalid_rule", provenance={"reason": slot.reason})
        start = time.perf_counter()
        result = apply_rule(slot.path, repo, repo_label=manifest["repo_id"]).to_dict()
        elapsed = round(time.perf_counter() - start, 6)
        provenance = {"rule_file_sha256": slot.digest(), "engine_version": result["engine_version"],
                      "engine_status": result["status"], "engine_reason": result["reason"],
                      "file_issues": result["file_issues"]}
        if result["rule_errors"]:
            return ArmResult(terminal_status="invalid_rule", application_s=elapsed,
                             provenance={**provenance, "rule_errors": result["rule_errors"]})
        provenance["abstentions"] = [
            {k: s[k] for k in ("op_id", "file", "line", "reason")} for s in result["sites"] if s["decision"] == "abstained"
        ]
        return ArmResult(patch=result["diff"], sites=result["summary"], application_s=elapsed,
                         rule_sha256=result["rule"]["sha256"], provenance=provenance)
