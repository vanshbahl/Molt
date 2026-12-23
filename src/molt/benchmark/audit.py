"""Deterministic audit sample (experiments/protocol.md section 16).

Changed sites are read from the patches themselves, so every arm is sampled by
the same rule. Reviewers receive items without arm labels; a separate key joins
their labels back.
"""

from __future__ import annotations

import math
from typing import Callable, Iterable, Mapping, Optional, Sequence

from ..baselines.base import changed_blocks
from .records import INFRASTRUCTURE_ERROR, NOT_AVAILABLE, SUCCESS, order_key, sha256_json

AUDIT_SEED = 20260924
CHANGED_SITES = 20
UNCHANGED_SITES = 10
SUCCESS_REPOSITORIES = 10
SECOND_REVIEW_FRACTION = 0.2

SITE_LABELS = (
    "correct_required_edit", "incorrect_required_edit", "unnecessary_edit", "missed_required_site",
    "correct_abstention", "unknown",
)
REPOSITORY_LABELS = ("confirmed_success", "not_a_success", "unknown")
INVENTORY_KINDS = ("required", "lookalike", "abstention")


def _first(ids: Iterable[str], limit: int) -> list:
    return sorted(ids, key=lambda i: (order_key(AUDIT_SEED, i), i))[:limit]


def inventory_issues(inventory: Sequence[Mapping]) -> list:
    """The inventory of candidate sites is labelled independently of any method."""
    out, seen = [], set()
    for i, s in enumerate(inventory):
        key = (s.get("migration_id"), s.get("site_id"))
        if key in seen or not s.get("site_id"):
            out.append(f"site {i}: missing or duplicate site_id")
        seen.add(key)
        if s.get("kind") not in INVENTORY_KINDS:
            out.append(f"site {i}: kind must be one of {INVENTORY_KINDS}")
        if not s.get("repo_id") or not s.get("file"):
            out.append(f"site {i}: repo_id and file are required")
        line, end = s.get("line"), s.get("end_line", s.get("line"))
        if not isinstance(line, int) or not isinstance(end, int) or not 1 <= line <= end:
            out.append(f"site {i}: line and end_line must be positive and ordered")
    return out


def _touches(block, site: Mapping) -> bool:
    if block.file != site["file"]:
        return False
    end = site.get("end_line", site["line"])
    if block.old_count == 0:  # an insertion after old_line changes only a site that spans it
        return site["line"] <= block.old_line < end
    return block.old_line <= end and site["line"] <= block.old_line + block.old_count - 1


def _review_id(*parts) -> str:
    return order_key(AUDIT_SEED, "review", *parts)[:16]


def audit_sample(records: Sequence[Mapping], read_patch: Callable[[str], str],
                 inventory: Sequence[Mapping] = ()) -> dict:
    """Draw the sample for every migration and arm.

    ``read_patch`` maps a record's ``patch_path`` to its text. Returns
    ``items`` (what reviewers see, ordered by an arm-independent id), ``key``
    (review id to run) and ``strata`` (population and sample sizes).

    An unavailable comparator contributes nothing. A run without a patch that
    ended in an infrastructure error or without a valid rule never decided to
    leave a site alone; it is only counted, in ``runs_without_action``.
    """
    problems = inventory_issues(inventory)
    if problems:
        raise ValueError("; ".join(problems))
    records = [r for r in records if r["terminal_status"] != NOT_AVAILABLE]
    items, key, strata = [], {}, []
    groups = sorted({(r["migration_id"], r["arm"]) for r in records})

    def add(kind, item_id, run, payload):
        rid = _review_id(kind, run["run_id"], item_id)
        items.append({"review_id": rid, "kind": kind, "migration_id": run["migration_id"], "repo_id": run["repo_id"], **payload})
        key[rid] = {"run_id": run["run_id"], "arm": run["arm"], "migration_id": run["migration_id"], "item_id": item_id}

    for mid, arm in groups:
        runs = sorted((r for r in records if r["migration_id"] == mid and r["arm"] == arm), key=lambda r: r["run_id"])
        inactive = [r for r in runs if not r["patch_path"] and r["terminal_status"] in (INFRASTRUCTURE_ERROR, "invalid_rule")]
        runs = [r for r in runs if r not in inactive]
        changed, unchanged, missed = {}, {}, 0
        successes = {}
        for run in runs:
            blocks = changed_blocks(read_patch(run["patch_path"])) if run["patch_path"] else []
            for b in blocks:
                changed[f"{run['repo_id']}:r{run['replicate']}:{b.file}:{b.old_line}"] = (run, b)
            for site in inventory:
                if site["migration_id"] != mid or site["repo_id"] != run["repo_id"] or any(_touches(b, site) for b in blocks):
                    continue
                if site["kind"] == "required":
                    missed += 1  # known from the inventory: no reviewer is needed
                else:
                    unchanged[f"{site['site_id']}:r{run['replicate']}"] = (run, site)
            if run["terminal_status"] == SUCCESS:
                successes.setdefault(run["repo_id"], run)  # runs are ordered, so the first replicate
        picked = {"changed_site": _first(changed, CHANGED_SITES), "unchanged_site": _first(unchanged, UNCHANGED_SITES),
                  "success_repository": _first(successes, SUCCESS_REPOSITORIES)}
        for item_id in picked["changed_site"]:
            run, b = changed[item_id]
            add("changed_site", item_id, run, {"file": b.file, "line": b.old_line, "before": b.before, "after": b.after})
        for item_id in picked["unchanged_site"]:
            run, site = unchanged[item_id]
            add("unchanged_site", item_id, run, {"file": site["file"], "line": site["line"], "site_id": site["site_id"]})
        for item_id in picked["success_repository"]:
            run = successes[item_id]
            add("success_repository", item_id, run, {"diff": read_patch(run["patch_path"])})
        strata.append({
            "migration_id": mid, "arm": arm,
            "changed_sites": {"population": len(changed), "sampled": len(picked["changed_site"])},
            "unchanged_sites": {"population": len(unchanged), "sampled": len(picked["unchanged_site"])},
            "success_repositories": {"population": len(successes), "sampled": len(picked["success_repository"])},
            "required_sites_untouched": missed if runs and any(s["migration_id"] == mid for s in inventory) else None,
            "runs_without_action": len(inactive),
        })
    items.sort(key=lambda i: i["review_id"])
    second = _first((i["review_id"] for i in items), math.ceil(SECOND_REVIEW_FRACTION * len(items)))
    out = {"schema": "molt.audit_sample.v1", "seed": AUDIT_SEED, "items": items, "key": key, "strata": strata,
           "second_review": sorted(second)}
    out["sample_sha256"] = sha256_json(out)
    return out


def audit_summary(sample: Mapping, labels: Sequence[Mapping]) -> dict:
    """Join reviewer labels to the sample.

    Labels are ``{review_id, reviewer, label, adjudicated?}``. Two different
    labels stay an open disagreement until one is adjudicated.
    """
    by_item, kinds = {}, {i["review_id"]: i["kind"] for i in sample["items"]}
    for entry in labels:
        rid = entry.get("review_id")
        if rid not in kinds:
            raise ValueError(f"label for unknown review item {rid!r}")
        allowed = REPOSITORY_LABELS if kinds[rid] == "success_repository" else SITE_LABELS
        if entry.get("label") not in allowed or not entry.get("reviewer"):
            raise ValueError(f"{rid}: label must be one of {allowed} with a named reviewer")
        by_item.setdefault(rid, []).append(entry)

    def resolved(rid) -> Optional[str]:
        entries = by_item.get(rid, [])
        final = {e["label"] for e in entries if e.get("adjudicated")} or {e["label"] for e in entries}
        return final.pop() if len(final) == 1 else None

    out = []
    for s in sample["strata"]:
        ids = [r for r, k in sample["key"].items() if k["migration_id"] == s["migration_id"] and k["arm"] == s["arm"]]
        row = {"migration_id": s["migration_id"], "arm": s["arm"], "kinds": {}, "edit_errors": None, "confirmed_successes": None}
        for kind in ("changed_site", "unchanged_site", "success_repository"):
            rids = sorted(r for r in ids if kinds[r] == kind)
            counts = {}
            for rid in rids:
                label = resolved(rid)
                if label is not None:
                    counts[label] = counts.get(label, 0) + 1
            row["kinds"][kind] = {
                "sampled": len(rids), "labelled": sum(r in by_item for r in rids), "resolved": sum(counts.values()),
                "open_disagreements": [r for r in rids if r in by_item and resolved(r) is None],
                "labels": dict(sorted(counts.items())),
            }
        edits = row["kinds"]["changed_site"]["labels"]
        judged = sum(n for label, n in edits.items() if label != "unknown")
        wrong = edits.get("incorrect_required_edit", 0) + edits.get("unnecessary_edit", 0)
        if judged:
            row["edit_errors"] = {"errors": wrong, "audited_edits": judged, "fraction": wrong / judged}
        repos = row["kinds"]["success_repository"]
        if repos["resolved"]:
            row["confirmed_successes"] = {"confirmed": repos["labels"].get("confirmed_success", 0), "reviewed": repos["resolved"],
                                          "reported": s["success_repositories"]["population"]}
        out.append(row)
    reviewers = sorted({e["reviewer"] for e in labels})
    done = sum(r in by_item for r in kinds)
    return {"rows": out, "items": len(kinds), "labelled": done, "complete": bool(kinds) and done == len(kinds),
            "reviewers": len(reviewers),
            "limitation": "single reviewer" if len(reviewers) == 1 else "not reviewed" if not reviewers else None}
