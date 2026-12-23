import hashlib
import json

import pytest
from benchmark_support import MIGRATION, run_record

from molt.baselines.base import make_patch
from molt.benchmark.audit import audit_sample, audit_summary


def patch(n):
    """``n`` separate one-line changes, 10 lines apart."""
    before = [f"line {i}\n" for i in range(10 * n + 1)]
    after = [x.replace("line", "LINE") if i % 10 == 5 else x for i, x in enumerate(before)]
    return make_patch({"app/m.py": "".join(before).encode()}, {"app/m.py": "".join(after).encode()})


def sample(records, patches, inventory=()):
    return audit_sample(records, lambda path: patches[path], inventory)


def key(text):
    return hashlib.sha256(f"20260924:{text}".encode()).hexdigest()


def test_changed_sites_follow_the_registered_order_and_cap():
    rec = run_record("r", "D")
    out = sample([rec], {rec["patch_path"]: patch(25)})
    ids = [f"r:r1:app/m.py:{10 * i + 6}" for i in range(25)]
    picked = {k["item_id"] for r, k in out["key"].items() if ":app/m.py:" in k["item_id"]}
    assert picked == set(sorted(ids, key=key)[:20])
    assert out["strata"][0]["changed_sites"] == {"population": 25, "sampled": 20}
    few = sample([rec], {rec["patch_path"]: patch(20)})
    assert few["strata"][0]["changed_sites"] == {"population": 20, "sampled": 20}


def test_success_repositories_are_capped_at_ten_and_failures_are_not_reviewed():
    recs = [run_record(f"r{i}", "D") for i in range(12)] + [run_record("bad", "D", "verification_failed")]
    out = sample(recs, {r["patch_path"]: patch(1) for r in recs})
    repos = [i["repo_id"] for i in out["items"] if i["kind"] == "success_repository"]
    assert sorted(repos) == sorted(sorted((f"r{i}" for i in range(12)), key=key)[:10])


def test_unchanged_candidates_and_untouched_required_sites():
    rec = run_record("r", "D")
    base = {"migration_id": MIGRATION, "repo_id": "r", "file": "app/m.py"}
    inventory = [
        {**base, "site_id": "touched", "kind": "lookalike", "line": 6},
        {**base, "site_id": "left", "kind": "lookalike", "line": 8, "end_line": 9},
        {**base, "site_id": "declined", "kind": "abstention", "line": 2},
        {**base, "site_id": "missed", "kind": "required", "line": 3},
        {**base, "site_id": "done", "kind": "required", "line": 4, "end_line": 6},
        {**base, "site_id": "elsewhere", "kind": "lookalike", "line": 1, "repo_id": "other"},
    ]
    out = sample([rec], {rec["patch_path"]: patch(1)}, inventory)
    assert sorted(i["site_id"] for i in out["items"] if i["kind"] == "unchanged_site") == ["declined", "left"]
    assert out["strata"][0]["required_sites_untouched"] == 1
    assert sample([rec], {rec["patch_path"]: patch(1)})["strata"][0]["required_sites_untouched"] is None
    with pytest.raises(ValueError, match="kind"):
        sample([rec], {rec["patch_path"]: patch(1)}, [{**inventory[0], "kind": "maybe"}])


def test_runs_that_never_acted_are_not_credited_with_abstaining():
    """An unavailable tool, an outage or a missing rule leaves files untouched without deciding anything."""
    base = {"migration_id": MIGRATION, "repo_id": "r", "file": "app/m.py"}
    inventory = [{**base, "site_id": "declined", "kind": "abstention", "line": 2}, {**base, "site_id": "missed", "kind": "required", "line": 3}]
    outage = run_record("r", "B", "infrastructure_error", patch_path="patches/b.patch")  # the patch exists, only its check failed
    recs = [run_record("r", "A", "infrastructure_error"), outage, run_record("r", "C", "invalid_rule"),
            run_record("r", "D", "abstained"), run_record("r", "F", "not_available")]
    out = sample(recs, {"patches/b.patch": patch(1)}, inventory)
    rows = {s["arm"]: (s["unchanged_sites"]["population"], s["required_sites_untouched"], s["runs_without_action"]) for s in out["strata"]}
    assert rows == {"A": (0, None, 1), "B": (1, 1, 0), "C": (0, None, 1), "D": (1, 1, 0)}
    assert {k["arm"] for k in out["key"].values()} == {"B", "D"}


def test_review_items_are_blind_and_deterministic():
    recs = [run_record("r", a) for a in "AD"]
    patches = {r["patch_path"]: patch(3) for r in recs}
    out = sample(recs, patches)
    assert out == sample(list(reversed(recs)), patches)
    text = json.dumps(out["items"])
    assert all("arm" not in i and "run_id" not in i for i in out["items"]) and "--D--" not in text
    assert len(out["items"]) == 8 and len(out["second_review"]) == 2


def test_summary_reports_coverage_errors_and_disagreements():
    rec = run_record("r", "D")
    out = sample([rec], {rec["patch_path"]: patch(4)})
    sites = [i["review_id"] for i in out["items"] if i["kind"] == "changed_site"]
    (repo,) = [i["review_id"] for i in out["items"] if i["kind"] == "success_repository"]
    lab = lambda rid, label, who="one", **k: {"review_id": rid, "reviewer": who, "label": label, **k}
    labels = [lab(sites[0], "correct_required_edit"), lab(sites[1], "unnecessary_edit"), lab(sites[2], "unknown"),
              lab(repo, "confirmed_success"), lab(repo, "not_a_success", "two")]
    s = audit_summary(out, labels)
    row = s["rows"][0]
    assert row["edit_errors"] == {"errors": 1, "audited_edits": 2, "fraction": 0.5}
    assert row["kinds"]["success_repository"]["open_disagreements"] == [repo] and row["confirmed_successes"] is None
    assert not s["complete"] and s["labelled"] == 4 and s["reviewers"] == 2
    labels.append(lab(repo, "not_a_success", "two", adjudicated=True))
    assert audit_summary(out, labels)["rows"][0]["confirmed_successes"] == {"confirmed": 0, "reviewed": 1, "reported": 1}
    assert audit_summary(out, [])["limitation"] == "not reviewed"
    with pytest.raises(ValueError, match="unknown review item"):
        audit_summary(out, [lab("nope", "unknown")])
    with pytest.raises(ValueError, match="must be one of"):
        audit_summary(out, [lab(repo, "correct_required_edit")])
