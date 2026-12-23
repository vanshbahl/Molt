"""Bounded repair feedback packets (``molt.repair_feedback.v1``).

A packet summarises how one proposal behaved on the development set. Every
value that is shortened or dropped to respect the limits is listed in
``truncations``, inside the packet, so neither the model nor a reader can
mistake an excerpt for the whole. Output of the external probe stage is
withheld: final probes stay hidden from every method (ROADMAP, correctness contract).
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

from ..inference.evidence import require_development, sha256_text

FEEDBACK_SCHEMA = "molt.repair_feedback.v1"
MIN_TOTAL_CHARS = 4000
_SHRINK_STEPS = (1, 2, 4, 8, 16, 32)
# Logs give way before rules: the model cannot return a corrected bundle that it cannot read in full.
_SCALES = [(d, 1) for d in _SHRINK_STEPS] + [(_SHRINK_STEPS[-1], r) for r in _SHRINK_STEPS[1:]]
_LOCATION = re.compile(r"(?P<a>[\w./-]+\.py):(?P<al>\d{1,7})(?!\d)|File \"(?P<b>[^\"\n]+\.py)\", line (?P<bl>\d{1,7})(?!\d)")
_CONTEXT_LINES = 3


@dataclass(frozen=True)
class FeedbackLimits:
    """Character and item bounds. ``max_total_chars`` applies to the compact JSON packet."""

    max_total_chars: int = 24000
    max_rule_chars: int = 12000
    max_text_chars: int = 2000
    max_items: int = 20
    max_snippets: int = 6

    def __post_init__(self):
        if self.max_total_chars < MIN_TOTAL_CHARS:
            raise ValueError(f"max_total_chars must be at least {MIN_TOTAL_CHARS}")
        if min(self.max_rule_chars, self.max_text_chars, self.max_items, self.max_snippets) < 1:
            raise ValueError("feedback limits must be positive")


def packet_chars(packet: dict) -> int:
    return len(json.dumps(packet, ensure_ascii=False, separators=(",", ":")))


class _Trimmer:
    """Applies limits at one shrink step and records everything it removes."""

    def __init__(self, limits: FeedbackLimits, divisor: int, rule_divisor: int):
        self.text_limit = max(1, limits.max_text_chars // divisor)
        self.rule_limit = max(1, limits.max_rule_chars // rule_divisor)
        self.item_limit = max(1, limits.max_items // divisor)
        self.snippet_limit = max(1, limits.max_snippets // divisor)
        self.records = []

    def text(self, path: str, value: Optional[str], *, keep: str = "head", limit: Optional[int] = None) -> str:
        value = value or ""
        limit = limit or self.text_limit
        if len(value) <= limit:
            return value
        self.records.append({"path": path, "kind": f"text_{keep}", "original": len(value), "kept": limit})
        return value[:limit] if keep == "head" else value[-limit:]

    def items(self, path: str, values, limit: Optional[int] = None) -> list:
        values = list(values)
        limit = limit or self.item_limit
        if len(values) > limit:
            self.records.append({"path": path, "kind": "items", "original": len(values), "kept": limit})
        return values[:limit]


# --------------------------------------------------------------------------
# Source snippets
# --------------------------------------------------------------------------


def _inside(tree: Path, name: str) -> Optional[Path]:
    """Map a path printed by a tool (possibly a container path) to a file in ``tree``."""
    parts = [p for p in Path(name).parts if p not in ("/", ".")]
    if ".." in parts:
        return None
    root = tree.resolve()
    for i in range(len(parts)):
        candidate = root.joinpath(*parts[i:])
        if candidate.is_file() and candidate.resolve().is_relative_to(root):
            return candidate
    return None


def source_snippets(tree: Path, stages: list) -> list:
    """Lines of the unmodified tree around ``file.py:line`` locations in failed, non-probe stages.

    The output is untrusted text. A location that names no readable file is ignored.
    """
    found = {}
    for stage in stages:
        if stage.get("status") in ("pass", "not_run", "not_applicable") or stage.get("name") == "probe":
            continue
        for match in _LOCATION.finditer(f"{stage.get('stdout_tail') or ''}\n{stage.get('stderr_tail') or ''}"):
            line = int(match["al"] or match["bl"])
            try:
                path = _inside(tree, match["a"] or match["b"])
                if path is None:
                    continue
                key = (path.relative_to(tree.resolve()).as_posix(), line)
                if key in found:
                    continue
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except (OSError, ValueError):  # for example a name longer than the file system allows
                continue
            start = max(1, line - _CONTEXT_LINES)
            chunk = lines[start - 1: line + _CONTEXT_LINES]
            if chunk:
                found[key] = {"file": key[0], "reported_line": line, "first_line": start, "text": "\n".join(chunk)}
    return list(found.values())


# --------------------------------------------------------------------------
# Packet assembly
# --------------------------------------------------------------------------


def _stage(trim: _Trimmer, path: str, stage: dict) -> dict:
    out = {"name": stage.get("name"), "status": stage.get("status"), "exit_code": stage.get("exit_code")}
    if stage.get("name") == "probe":
        out["output"] = "withheld: probe output is evaluation-only"
        return out
    out["stdout_tail"] = trim.text(f"{path}.stdout_tail", stage.get("stdout_tail"), keep="tail")
    out["stderr_tail"] = trim.text(f"{path}.stderr_tail", stage.get("stderr_tail"), keep="tail")
    # Where the harness explains policy, syntax and collection failures. Artifact entries are local paths.
    detail = {k: v for k, v in (stage.get("detail") or {}).items() if k != "artifacts"}
    if detail:
        detail = json.dumps(detail, sort_keys=True, ensure_ascii=False, default=str)
        out["detail_json"] = trim.text(f"{path}.detail", detail)
    return out


def _site(trim: _Trimmer, path: str, site: dict) -> dict:
    return {
        "op_id": site["op_id"], "file": site["file"], "line": site["line"],
        "reason": trim.text(f"{path}.reason", site.get("reason")),
        "before": trim.text(f"{path}.before", site.get("before")),
        "after": trim.text(f"{path}.after", site["after"]) if site.get("after") else None,
    }


def _repository(trim: _Trimmer, path: str, repo: dict) -> dict:
    out = {"repo_id": repo["repo_id"], "verified_success": repo["verified_success"],
           "verification_status": repo["verification"]["status"], "sites": repo["sites_summary"]}
    if repo["verified_success"]:
        return out
    abstained = [s for s in repo["sites"] if s["decision"] == "abstained"]
    changed = [s for s in repo["sites"] if s["decision"] == "changed"]
    failed = [s for s in repo["verification"]["stages"] if s["status"] not in ("pass", "not_run", "not_applicable")]
    out["engine_reason"] = trim.text(f"{path}.engine_reason", repo["engine_reason"])
    out["failed_stages"] = [_stage(trim, f"{path}.failed_stages[{i}]", s) for i, s in enumerate(failed)]
    for name, sites in (("abstentions", abstained), ("changed_sites", changed)):
        kept = trim.items(f"{path}.{name}", sites)
        out[name] = [_site(trim, f"{path}.{name}[{i}]", s) for i, s in enumerate(kept)]
    out["file_issues"] = [
        {"file": f["file"], "kind": f["kind"], "detail": trim.text(f"{path}.file_issues[{i}].detail", f["detail"])}
        for i, f in enumerate(trim.items(f"{path}.file_issues", repo["file_issues"]))]
    snippets = trim.items(f"{path}.source_snippets", repo["source_snippets"], trim.snippet_limit)
    out["source_snippets"] = [{**s, "text": trim.text(f"{path}.source_snippets[{i}].text", s["text"])}
                              for i, s in enumerate(snippets)]
    return out


def _fixture(trim: _Trimmer, path: str, fixture: dict) -> dict:
    out = {"fixture_id": fixture["fixture_id"], "required": fixture["required"], "error": fixture["error"]}
    if fixture.get("unflagged_lines"):
        out["lines_that_need_a_person_but_were_not_flagged"] = fixture["unflagged_lines"]
    for key in ("source", "expected", "actual"):
        value = fixture[key]
        out[key] = None if value is None else trim.text(f"{path}.{key}", value)
    return out


def _rule_fields(trim: _Trimmer, name: str, rule: dict) -> dict:
    text = json.dumps(rule, ensure_ascii=False, separators=(",", ":"))
    if len(text) <= trim.rule_limit:
        return {name: rule}
    return {name: None, f"{name}_excerpt": trim.text(name, text, limit=trim.rule_limit)}


def _summary(evaluation: Optional[dict]) -> Optional[dict]:
    """The totals without the count that comes from the hand labels: labels are for scoring, not for the model."""
    return {k: v for k, v in evaluation["totals"].items() if k != "excused_abstentions"} if evaluation else None


def _body(candidate: dict, reference: Optional[dict], regression: Optional[dict], trim: _Trimmer) -> dict:
    proposal = candidate["proposal"]
    evaluation = candidate["evaluation"]
    body = {
        "schema": FEEDBACK_SCHEMA, "partition": "development", "proposal_index": candidate["proposal_index"],
        "outcome": proposal["outcome"],
        "validation_issues": [trim.text(f"validation_issues[{i}]", t)
                              for i, t in enumerate(trim.items("validation_issues", proposal["issues"]))],
    }
    if proposal["outcome"] == "valid":
        body.update(_rule_fields(trim, "previous_rule", proposal["rule"]))
    else:
        body["previous_response_excerpt"] = trim.text("previous_response", proposal["response_text"],
                                                      limit=trim.rule_limit)
    if evaluation:
        body["development_summary"] = _summary(evaluation)
        body["repositories"] = [_repository(trim, f"repositories[{i}]", r)
                                for i, r in enumerate(evaluation["repositories"])]
        failing = [f for f in evaluation["fixtures"] if not f["passed"]]
        body["failed_safety_fixtures"] = [_fixture(trim, f"failed_safety_fixtures[{i}]", f)
                                          for i, f in enumerate(trim.items("failed_safety_fixtures", failing))]
    if reference:
        body["reference"] = {"proposal_index": reference["proposal_index"], "eligible": reference["eligible"],
                             "development_summary": _summary(reference["evaluation"])}
        body.update(_rule_fields(trim, "reference_rule", reference["proposal"]["rule"]))
    if regression:
        body["regression"] = regression
    return body


def _minimal(candidate: dict, limits: FeedbackLimits) -> dict:
    """Last resort: totals plus an excerpt of the previous output, with the omissions recorded."""
    proposal, evaluation = candidate["proposal"], candidate["evaluation"]
    text = proposal["response_text"]
    keep = limits.max_total_chars // 2
    while True:
        body = {
            "schema": FEEDBACK_SCHEMA, "partition": "development", "proposal_index": candidate["proposal_index"],
            "outcome": proposal["outcome"], "previous_response_excerpt": text[:keep],
            "development_summary": _summary(evaluation),
            "truncations": [
                {"path": "previous_response", "kind": "text_head", "original": len(text), "kept": min(keep, len(text))},
                {"path": "all other sections", "kind": "dropped", "original": None, "kept": 0}],
        }
        if packet_chars(body) <= limits.max_total_chars:
            return body
        keep //= 2


def build_feedback(candidate: dict, *, reference: Optional[dict] = None, regression: Optional[dict] = None,
                   limits: FeedbackLimits = FeedbackLimits()) -> dict:
    """Return ``{"packet", "record"}`` for one candidate of a repair trajectory.

    ``reference`` is an earlier evaluated candidate worth returning to (the best
    one so far) when it is not this one. ``record`` holds the hash, size, limits and shrink step for lineage.
    """
    for repo in (candidate["evaluation"] or {}).get("repositories", []):
        require_development(repo, f"feedback for {repo.get('repo_id')!r}")
    step = "minimal"
    for divisor, rule_divisor in _SCALES:
        trim = _Trimmer(limits, divisor, rule_divisor)
        packet = _body(candidate, reference, regression, trim)
        packet["truncations"] = trim.records
        if packet_chars(packet) <= limits.max_total_chars:
            step = f"1/{divisor}" + (f", rules 1/{rule_divisor}" if rule_divisor > 1 else "")
            break
    else:
        packet = _minimal(candidate, limits)
    text = json.dumps(packet, ensure_ascii=False, separators=(",", ":"))
    return {"packet": packet, "record": {
        "sha256": sha256_text(text), "chars": len(text), "limits": asdict(limits), "limit_scale": step,
        "truncations": packet["truncations"]}}
