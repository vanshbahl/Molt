import copy
import hashlib
import json
import math

import pytest
from benchmark_support import MIGRATION, admission, verification, write_dataset

from molt.benchmark.dataset import (
    FREEZE_NAME, DatasetError, admission_issues, build_dataset_freeze, dataset_freeze_issues, dataset_issues, dev_count,
    family_issues, freeze_dataset, linked_groups, load_dataset, load_frozen, screening_report, split_families,
)
from molt.benchmark.records import append_jsonl


@pytest.fixture
def protocol(tmp_path):
    path = tmp_path / "protocol.md"
    path.write_text("synthetic protocol\n")
    return path


def freeze(directory, protocol, **kw):
    return freeze_dataset(directory, protocol_path=protocol, created_at="2000-01-01", **kw)


# -- split -----------------------------------------------------------------


def test_dev_count_matches_the_registered_formula():
    for n in range(1, 60):
        assert dev_count(n) == min(5, max(3, math.ceil(3 * n / 10)))
    assert [dev_count(n) for n in (8, 10, 11, 14, 17, 30)] == [3, 3, 4, 5, 5, 5]


def test_split_order_is_the_registered_hash():
    families = [f"fam-{i}" for i in range(12)]
    split = split_families("mig", reversed(families))
    expected = sorted(families, key=lambda f: hashlib.sha256(f"20260924:mig:{f}".encode()).hexdigest())
    assert split["order"] == expected
    assert split["development"] == expected[:4] and split["held_out"] == expected[4:]
    assert split["n_dev_increased_by"] == []


def test_forced_families_join_development_and_are_recorded():
    families = [f"fam-{i}" for i in range(12)]
    base = split_families("mig", families)
    outside, inside = base["held_out"][-1], base["development"][0]
    split = split_families("mig", families, [outside, inside])
    assert split["n_dev_rule"] == 4 and split["n_dev"] == 5 and split["n_dev_increased_by"] == [outside]
    assert set(base["development"]) < set(split["development"])
    assert outside not in split["held_out"]


def test_split_needs_five_held_out_families():
    split_families("mig", [f"f{i}" for i in range(8)])
    with pytest.raises(DatasetError, match="at least 5"):
        split_families("mig", [f"f{i}" for i in range(7)])
    eight = [f"f{i}" for i in range(8)]
    with pytest.raises(DatasetError, match="at least 5"):
        split_families("mig", eight, [split_families("mig", eight)["held_out"][0]])
    with pytest.raises(DatasetError, match="not admitted"):
        split_families("mig", eight, ["stranger"])


# -- admission -------------------------------------------------------------


def test_complete_evidence_is_admitted():
    assert admission_issues(admission("synthetic-r1")) == []


def broken(path, value):
    rec = copy.deepcopy(admission("synthetic-r1"))
    target = rec
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return rec


def uncounted():
    rec = verification("synthetic-r1", environment="old")
    next(s for s in rec["stages"] if s["name"] == "tests")["detail"] = {"counts": None}
    return rec


@pytest.mark.parametrize("path, value, message", [
    (("manifest", "commit_sha"), "main", "commit_sha"),
    (("evidence", "old_baseline"), [verification("synthetic-r1", environment="old")] * 2, "3 consecutive"),
    (("evidence", "old_baseline", 1), verification("synthetic-r1", "test_failure", "old"), "flaky or broken"),
    (("evidence", "old_baseline", 0), verification("synthetic-r1"), "environment is not 'old'"),
    (("evidence", "old_baseline", 2), uncounted(), "no counts"),
    (("evidence", "target_failure"), None, "no unmodified target-version record"),
    (("evidence", "target_failure"), verification("synthetic-r1"), "not an attributable"),
    (("evidence", "target_failure"), verification("synthetic-r1", "install_failure"), "not an attributable"),
    (("evidence", "target_failure"), verification("synthetic-r1", "test_failure", installed={"synthetic-lib": "1.0"}), "expected '2.0'"),
    (("evidence", "target_failure"), verification("synthetic-r1", "test_failure", patch_sha256="1" * 64), "unmodified tree"),
    (("evidence", "target_failure"), verification("other", "test_failure"), "expected 'synthetic-r1'"),
    (("evidence", "site_classes_present"), [], "no in-scope site class"),
    (("evidence", "site_class_oracles"), {}, "no existing test or frozen probe"),
    (("evidence", "failing_site_classes"), [], "not attributed"),
    (("evidence", "requires_secrets"), None, "requires_secrets"),
    (("evidence", "requires_services"), True, "requires_services"),
    (("forced_development",), True, "recorded reason"),
])
def test_each_admission_criterion_is_enforced(path, value, message):
    assert message in "; ".join(admission_issues(broken(path, value)))


# -- families --------------------------------------------------------------


def linked(name, **evidence):
    rec = admission(name)
    rec["evidence"].update(evidence)
    return rec


def test_family_linking_rules():
    fork = linked("b", derived_from=["git@example.test:synthetic-lib-1-to-2/a.git"])
    copied = linked("c", relevant_files={"x.py": "h1", "y.py": "h2"})
    copy_of_c = linked("d", relevant_files={"moved/x.py": "h1", "z.py": "h9"})
    alone = linked("e", relevant_files={"x.py": "h1", "p.py": "h7", "q.py": "h8"})
    alone["evidence"]["relevant_files"]["x.py"] = "h5"
    assert linked_groups([linked("a"), fork, copied, copy_of_c, alone]) == [["a", "b"], ["c", "d"], ["e"]]
    assert "['a', 'b']" in family_issues([linked("a"), fork])[0]
    fork["family_id"] = "fam-a"
    assert family_issues([linked("a"), fork]) == []


# -- floor, freeze and re-verification ------------------------------------


def test_floor_counts_only_work_inside_the_screening_ceiling(tmp_path):
    ok = load_dataset(write_dataset(tmp_path / "ok", families=8))
    assert screening_report(ok, MIGRATION)["meets_floor"]
    slow = load_dataset(write_dataset(tmp_path / "slow", families=8, minutes=31))
    report = screening_report(slow, MIGRATION)
    assert not report["meets_floor"] and report["beyond_ceiling"] == ["synthetic-r8"]
    assert "beyond the screening ceiling" in dataset_issues(slow)[0]
    unknown = load_dataset(write_dataset(tmp_path / "unknown", families=8, minutes=None))
    report = screening_report(unknown, MIGRATION)
    assert report["screening_minutes"] is None and "missing" in report["floor_problems"][0]


def test_every_candidate_needs_a_decision(tmp_path):
    d = write_dataset(tmp_path / "d", families=8)
    cand = json.loads((d / "candidates.jsonl").read_text().split("\n")[0])
    append_jsonl(d / "candidates.jsonl", {**cand, "repo_id": "synthetic-x", "screening_order": 9})
    assert "neither admitted nor excluded" in dataset_issues(load_dataset(d))[0]
    exclusion = {"schema": "molt.exclusion.v1", "migration_id": MIGRATION, "repo_id": "synthetic-x", "reason": "flaky_baseline", "detail": "1 of 3 failed"}
    append_jsonl(d / "exclusions.jsonl", exclusion)
    assert dataset_issues(load_dataset(d)) == []
    append_jsonl(d / "exclusions.jsonl", {**exclusion, "repo_id": "synthetic-r1", "reason": "bad luck"})
    assert "unknown exclusion reason" in "; ".join(dataset_issues(load_dataset(d)))


def test_freeze_assigns_partitions_and_detects_later_changes(tmp_path, protocol):
    d = write_dataset(tmp_path / "d", migrations=3, families=9)
    out = freeze(d, protocol)
    assert out["study_scope"] == "main_study" and len(out["main_study_migrations"]) == 3
    assert dataset_freeze_issues(d, protocol) == []
    _, manifests = load_frozen(d)
    assert sorted(m["partition"] for m in manifests) == ["development"] * 9 + ["held_out"] * 18
    with pytest.raises(FileExistsError):
        freeze(d, protocol)

    protocol.write_text("amended\n")
    assert "protocol changed" in dataset_freeze_issues(d, protocol)[0]
    text = (d / "repositories.jsonl").read_text()
    (d / "repositories.jsonl").write_text(text.replace("synthetic\"", "edited\"", 1))
    assert "repositories.jsonl changed" in dataset_freeze_issues(d)[0]
    with pytest.raises(DatasetError):
        load_frozen(d)
    (d / "repositories.jsonl").write_text(text)
    assert dataset_freeze_issues(d) == []


def test_moving_a_repository_in_the_manifest_is_detected(tmp_path, protocol):
    d = write_dataset(tmp_path / "d")
    freeze(d, protocol)
    path = d / FREEZE_NAME
    data = json.loads(path.read_text())
    entry = next(r for r in data["repositories"] if r["partition"] == "held_out")
    entry["partition"] = "development"
    path.write_text(json.dumps(data))
    assert "modified after" in dataset_freeze_issues(d)[0]
    from molt.benchmark.records import sha256_json
    data["freeze_sha256"] = sha256_json({k: v for k, v in data.items() if k != "freeze_sha256"})
    path.write_text(json.dumps(data))
    assert "different assignment" in dataset_freeze_issues(d)[0]


def with_probe(record, command=("python", "/probe/check.py")):
    record["manifest"]["probe_command"] = list(command)
    return record


def test_probe_files_are_part_of_the_freeze(tmp_path, protocol):
    d = write_dataset(tmp_path / "d", edit=with_probe)
    with pytest.raises(DatasetError, match="probes/ has no files"):
        freeze(d, protocol)
    (d / "probes" / "__pycache__").mkdir(parents=True)
    (d / "probes" / "__pycache__" / "x.pyc").write_text("cache")  # never copied to /probe
    (d / "probes" / "other.py").write_text("x")
    with pytest.raises(DatasetError, match="probes/check.py does not exist"):
        freeze(d, protocol)
    (d / "probes" / "check.py").write_text("strict")
    assert [f for f in freeze(d, protocol)["files"] if f.startswith("probes/")] == ["probes/check.py", "probes/other.py"]
    assert dataset_freeze_issues(d) == []
    (d / "probes" / "json.py").write_text("shadow")
    assert "json.py'] were added" in dataset_freeze_issues(d)[0]
    (d / "probes" / "json.py").unlink()
    (d / "probes" / "check.py").write_text("weaker")
    assert "probes/check.py changed" in dataset_freeze_issues(d)[0]


def test_a_small_migration_is_feasibility_only(tmp_path, protocol):
    d = write_dataset(tmp_path / "d", families=4)
    out = build_dataset_freeze(d, protocol_path=protocol, created_at="2000-01-01")
    assert out["study_scope"] == "feasibility_pilot" and out["main_study_migrations"] == []
    assert out["migrations"][MIGRATION]["scope"] == "feasibility_only"
    assert {r["partition"] for r in out["repositories"]} == {"development"}


def test_freeze_refuses_empty_missing_and_contradicting_input(tmp_path, protocol):
    with pytest.raises(DatasetError, match="no repository is admitted"):
        freeze(tmp_path / "empty", protocol)
    d = write_dataset(tmp_path / "d")
    with pytest.raises(DatasetError, match="extra files not found"):
        freeze(d, protocol, extra_files=["probe.py"])
    lines = [json.loads(x) for x in (d / "repositories.jsonl").read_text().splitlines()]
    held = build_dataset_freeze(d, protocol_path=protocol, created_at="x")["migrations"][MIGRATION]["split"]["held_out"][0]
    for rec in lines:
        if rec["family_id"] == held:
            rec["manifest"]["partition"] = "development"
    (d / "repositories.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    with pytest.raises(DatasetError, match="the split gives held_out"):
        freeze(d, protocol)


def test_shared_projects_across_migrations_are_reported(tmp_path, protocol):
    d = write_dataset(tmp_path / "d", migrations=2)
    text = (d / "repositories.jsonl").read_text()
    (d / "repositories.jsonl").write_text(text.replace("to-2-1/synthetic-r1\"", "to-2-0/synthetic-r1\""))
    out = build_dataset_freeze(d, protocol_path=protocol, created_at="x")
    assert [o["migrations"] for o in out["cross_migration_overlaps"]] == [[f"{MIGRATION}-0", f"{MIGRATION}-1"]]
