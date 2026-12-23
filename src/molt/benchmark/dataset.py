"""Dataset curation records, admission rules, family split and dataset freeze.

Implements experiments/protocol.md sections 15 and 16. A dataset directory holds

    candidates.jsonl    every screened repository, in screening order
    exclusions.jsonl    every rejected candidate with a recorded reason
    repositories.jsonl  every admitted repository with its manifest and evidence
    probes/             files the manifests' probe commands use under /probe, if any
    dataset_freeze.json the split and the hashes of everything above

Nothing here reads method outcomes, so a split cannot depend on them.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterable, Optional, Sequence, Union

from ..verification.manifest import PROBE_MOUNT, ManifestError, parse_manifest
from ..verification.runner import differing_fields
from .records import order_key, read_jsonl, sha256_file, sha256_json, stage_field, verification_issues

SPLIT_SEED = 20260924
CANDIDATE_SCHEMA = "molt.candidate.v1"
EXCLUSION_SCHEMA = "molt.exclusion.v1"
ADMISSION_SCHEMA = "molt.admission.v1"
FREEZE_SCHEMA = "molt.dataset_freeze.v1"
FREEZE_NAME = "dataset_freeze.json"
DATA_FILES = ("candidates.jsonl", "exclusions.jsonl", "repositories.jsonl")
PROBE_DIR = "probes"
PROBE_EXCLUDED = (".git", "__pycache__")  # top-level names the verifier leaves out of the probe archive

# Protocol 15 and 16. The screening numbers are PROVISIONAL there.
BASELINE_RUNS = 3
MIN_FAMILIES = 8
MIN_HELD_OUT = 5
MAX_SCREENED = 20
MAX_SCREENING_MINUTES = 4 * 60
MIN_MAIN_STUDY_MIGRATIONS = 3
FAMILY_OVERLAP = 0.5

EXCLUSION_REASONS = (
    "artifact_unavailable", "old_baseline_failed", "flaky_baseline", "secrets_or_services_required",
    "no_targeted_usage", "no_attributable_target_failure", "insufficient_oracle", "license_or_access",
    "duplicate_family", "beyond_screening_ceiling", "other",
)
# Target-version outcomes that can be attributed to the migrated API. An install
# failure, timeout or infrastructure error says nothing about the API change.
ATTRIBUTABLE_FAILURES = ("test_failure", "collection_changed", "probe_failure")
EMPTY_PATCH_HASHES = (None, "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")


class DatasetError(ValueError):
    """The dataset violates an admission, split or freeze rule."""

    def __init__(self, issues):
        self.issues = [issues] if isinstance(issues, str) else list(issues)
        super().__init__("; ".join(self.issues))


# ---------------------------------------------------------------------------
# Record checks
# ---------------------------------------------------------------------------


def candidate_issues(rec: dict) -> list:
    out = []
    if rec.get("schema") != CANDIDATE_SCHEMA:
        out.append(f"schema must be {CANDIDATE_SCHEMA}")
    for key in ("migration_id", "repo_id", "url", "discovery_query", "screened_on"):
        if not isinstance(rec.get(key), str) or not rec[key]:
            out.append(f"{key} must be a non-empty string")
    order = rec.get("screening_order")
    if not isinstance(order, int) or isinstance(order, bool) or order < 1:
        out.append("screening_order must be a positive integer")
    minutes = rec.get("screening_minutes")
    if minutes is not None and (not isinstance(minutes, (int, float)) or isinstance(minutes, bool) or minutes < 0):
        out.append("screening_minutes must be null or a non-negative number")
    return out


def exclusion_issues(rec: dict) -> list:
    out = []
    if rec.get("schema") != EXCLUSION_SCHEMA:
        out.append(f"schema must be {EXCLUSION_SCHEMA}")
    if rec.get("reason") not in EXCLUSION_REASONS:
        out.append(f"unknown exclusion reason {rec.get('reason')!r}")
    for key in ("migration_id", "repo_id", "detail"):
        if not isinstance(rec.get(key), str) or not rec[key]:
            out.append(f"{key} must be a non-empty string")
    return out


def _same_name(a: str, b: str) -> bool:
    return re.sub(r"[-_.]+", "-", a).lower() == re.sub(r"[-_.]+", "-", b).lower()


def _installed_version(record: dict, package: str) -> Optional[str]:
    for name, version in (record.get("installed") or {}).items():
        if _same_name(name, package):
            return version
    return None


def _reports_passed_tests(record: dict) -> bool:
    counts = (stage_field(record, "tests", "detail") or {}).get("counts") or {}
    return all(isinstance(counts.get(k), int) and counts[k] > 0 for k in ("collected", "passed"))


def baseline_differences(record: dict, admitted: dict) -> list:
    """How a new old-version run differs from the frozen ones; empty when it repeats one of them.

    Test ids are left out: parametrised ids can hold text that changes from run to run.
    """
    found = []
    for run in admitted["evidence"]["old_baseline"]:
        try:
            found.append(sorted(set(differing_fields(run, record)) - {"test_ids_sha256"}))
        except KeyError as exc:
            found.append([f"missing field {exc}"])
    return min(found, key=len)


def admission_issues(rec: dict) -> list:
    """Protocol 15's minimum oracle criteria, checked against recorded evidence.

    Every criterion needs its own evidence: a missing record fails the check.
    """
    out = []
    if rec.get("schema") != ADMISSION_SCHEMA:
        out.append(f"schema must be {ADMISSION_SCHEMA}")
    manifest = rec.get("manifest") or {}
    evidence = rec.get("evidence") or {}
    try:  # the split assigns the partition later, so any value will do here
        parse_manifest({**manifest, "partition": manifest.get("partition") or "development"})
    except ManifestError as exc:
        out.append(f"manifest: {exc}")
    for key in ("migration_id", "repo_id", "family_id"):
        if not isinstance(rec.get(key), str) or not rec[key]:
            out.append(f"{key} must be a non-empty string")
        elif manifest.get(key) != rec[key]:
            out.append(f"manifest {key} differs from the admission record")
    sha = manifest.get("commit_sha")
    dep = manifest.get("dependency") or {}
    name, old, new = dep.get("name"), dep.get("old_version"), dep.get("new_version")

    def check(record, label, version):
        problems = verification_issues(record, repo_id=rec.get("repo_id"), commit_sha=sha)
        if problems:
            out.append(f"{label}: {'; '.join(problems)}")
            return False
        if record.get("patch_sha256") not in EMPTY_PATCH_HASHES:
            out.append(f"{label}: must verify the unmodified tree")
        if name and version and _installed_version(record, name) != version:
            out.append(f"{label}: installed {name} is {_installed_version(record, name)!r}, expected {version!r}")
        return True

    baseline = evidence.get("old_baseline") or []
    if len(baseline) != BASELINE_RUNS:
        out.append(f"{BASELINE_RUNS} consecutive old-version runs are required, found {len(baseline)}")
    for i, run in enumerate(baseline, 1):
        if check(run, f"old baseline run {i}", old):
            if run.get("environment") != "old":
                out.append(f"old baseline run {i}: environment is not 'old'")
            if run["status"] != "success":
                out.append(f"old baseline run {i}: status is {run['status']} (repository is flaky or broken)")
            elif not _reports_passed_tests(run):
                out.append(f"old baseline run {i}: no counts of collected and passed tests")

    target = evidence.get("target_failure")
    if target is None:
        out.append("no unmodified target-version record")
    elif check(target, "target failure", new):
        if target.get("environment") != "target":
            out.append("target failure: environment is not 'target'")
        if target["status"] not in ATTRIBUTABLE_FAILURES:
            out.append(f"target failure: status {target['status']} is not an attributable migration failure")

    present = evidence.get("site_classes_present") or []
    oracle = evidence.get("site_class_oracles") or {}
    if not present:
        out.append("no in-scope site class is present")
    uncovered = [c for c in present if not oracle.get(c)]
    if uncovered:
        out.append(f"no existing test or frozen probe exercises site class(es) {uncovered}")
    if not set(evidence.get("failing_site_classes") or []) & set(present):
        out.append("the target failure is not attributed to an in-scope site class")
    for key in ("requires_secrets", "requires_services"):
        if evidence.get(key) is not False:
            out.append(f"{key} must be recorded as false")
    if rec.get("forced_development") and not rec.get("forced_development_reason"):
        out.append("forced_development needs a recorded reason")
    return out


# ---------------------------------------------------------------------------
# Families
# ---------------------------------------------------------------------------


def _normal_url(url: str) -> str:
    url = re.sub(r"^[a-z+]+://|^git@", "", (url or "").strip().lower()).replace(":", "/")
    return re.sub(r"(\.git)?/*$", "", url)


def _overlap(a: dict, b: dict) -> float:
    """Share of byte-identical migration-relevant files, relative to the smaller set.

    ``relevant_files`` maps path to content hash. Files are compared by content,
    so a copied file under another path still counts.
    """
    ha, hb = sorted(a.values()), sorted(b.values())
    if not ha or not hb:
        return 0.0
    shared, rest = 0, list(hb)
    for h in ha:
        if h in rest:
            rest.remove(h)
            shared += 1
    return shared / min(len(ha), len(hb))


def linked_groups(records: Sequence[dict]) -> list:
    """Groups of repository ids that protocol 16 requires to share a family.

    Two repositories are linked when they are the same project, declare the same
    upstream or template (or one is the other's upstream), or share at least 50%
    of their migration-relevant files byte for byte. Links are transitive.
    """
    ids = [r["repo_id"] for r in records]
    parent = {i: i for i in ids}

    def find(x):
        while parent[x] != x:
            x = parent[x]
        return x

    def origins(r):
        ev = r.get("evidence") or {}
        urls = [(r.get("manifest") or {}).get("url"), *(ev.get("derived_from") or [])]
        return {_normal_url(u) for u in urls if u}

    for i, a in enumerate(records):
        for b in records[i + 1:]:
            files_a = (a.get("evidence") or {}).get("relevant_files") or {}
            files_b = (b.get("evidence") or {}).get("relevant_files") or {}
            if origins(a) & origins(b) or _overlap(files_a, files_b) >= FAMILY_OVERLAP:
                ra, rb = sorted((find(a["repo_id"]), find(b["repo_id"])))
                parent[rb] = ra
    groups = {}
    for i in ids:
        groups.setdefault(find(i), []).append(i)
    return [sorted(g) for _, g in sorted(groups.items())]


def family_issues(records: Sequence[dict]) -> list:
    """Linked repositories that were assigned to different families."""
    declared = {r["repo_id"]: r.get("family_id") for r in records}
    out = []
    for group in linked_groups(records):
        families = sorted({str(declared[i]) for i in group})
        if len(families) > 1:
            out.append(f"repositories {group} are linked but declare different families {families}")
    return out


# ---------------------------------------------------------------------------
# Split (protocol 16)
# ---------------------------------------------------------------------------


def dev_count(n_families: int) -> int:
    """``min(5, max(3, ceil(0.3 N)))`` in exact integer arithmetic."""
    return min(5, max(3, (3 * n_families + 9) // 10))


def split_families(migration_id: str, family_ids: Iterable[str], forced_development: Iterable[str] = (),
                   seed: int = SPLIT_SEED) -> dict:
    """Assign families to development and held-out.

    The first ``n_dev`` families in hash order go to development. A forced
    family outside that prefix is added to it, which increases ``n_dev``; the
    change is recorded. Raises if fewer than five families remain held out.
    """
    families = sorted(set(family_ids))
    forced = sorted(set(forced_development))
    unknown = [f for f in forced if f not in families]
    if unknown:
        raise DatasetError(f"{migration_id}: forced-development families {unknown} are not admitted")
    ordered = sorted(families, key=lambda f: order_key(seed, migration_id, f))
    base = dev_count(len(families))
    development = ordered[:base]
    added = [f for f in ordered[base:] if f in forced]
    development = [f for f in ordered if f in development or f in added]
    held_out = [f for f in ordered if f not in development]
    if len(held_out) < MIN_HELD_OUT:
        raise DatasetError(
            f"{migration_id}: {len(families)} families leave {len(held_out)} held out; at least {MIN_HELD_OUT} are required"
        )
    return {
        "seed": seed, "n_families": len(families), "n_dev_rule": base, "n_dev": len(development),
        "forced_development": forced, "n_dev_increased_by": added, "order": ordered,
        "development": development, "held_out": held_out,
    }


# ---------------------------------------------------------------------------
# Whole-dataset checks
# ---------------------------------------------------------------------------


def load_dataset(directory: Union[str, Path]) -> dict:
    directory = Path(directory)
    names = ("candidates", "exclusions", "repositories")
    return {n: read_jsonl(directory / f) for n, f in zip(names, DATA_FILES)}


def screening_report(data: dict, migration_id: str) -> dict:
    """The admission funnel and floor decision for one migration."""
    cands = sorted((c for c in data["candidates"] if c.get("migration_id") == migration_id),
                   key=lambda c: (c.get("screening_order") or 0, str(c.get("repo_id"))))
    admitted = [r for r in data["repositories"] if r.get("migration_id") == migration_id]
    excluded = [e for e in data["exclusions"] if e.get("migration_id") == migration_id]
    minutes = [c.get("screening_minutes") for c in cands]
    known = all(m is not None for m in minutes)
    within, spent = set(), 0.0
    for pos, c in enumerate(cands, 1):
        spent += c.get("screening_minutes") or 0
        if pos <= MAX_SCREENED and spent <= MAX_SCREENING_MINUTES:
            within.add(c["repo_id"])
    families = sorted({r["family_id"] for r in admitted if r["repo_id"] in within})
    reasons = {}
    for e in excluded:
        reasons[e.get("reason")] = reasons.get(e.get("reason"), 0) + 1
    problems = []
    if len(families) < MIN_FAMILIES:
        problems.append(f"{len(families)} families admitted within the screening ceiling; the floor is {MIN_FAMILIES}")
    if not known:
        problems.append("screening minutes are missing for some candidates, so the time ceiling cannot be checked")
    return {
        "migration_id": migration_id, "screened": len(cands), "admitted": len(admitted), "excluded": len(excluded),
        "exclusion_reasons": dict(sorted(reasons.items(), key=lambda kv: str(kv[0]))),
        "screening_minutes": sum(minutes) if known else None,
        "beyond_ceiling": sorted(r["repo_id"] for r in admitted if r["repo_id"] not in within),
        "admitted_families": families, "meets_floor": not problems, "floor_problems": problems,
    }


def dataset_issues(data: dict) -> list:
    """Every reason this dataset may not be frozen."""
    out = []
    for name, check in (("candidates", candidate_issues), ("exclusions", exclusion_issues),
                        ("repositories", admission_issues)):
        seen = set()
        for rec in data[name]:
            key = (rec.get("migration_id"), rec.get("repo_id"))
            if key in seen:
                out.append(f"{name}: duplicate entry for {key}")
            seen.add(key)
            out += [f"{name} {key}: {issue}" for issue in check(rec)]
    keys = {n: {(r.get("migration_id"), r.get("repo_id")) for r in data[n]} for n in data}
    for key in sorted(keys["repositories"] & keys["exclusions"], key=str):
        out.append(f"{key} is both admitted and excluded")
    for key in sorted((keys["repositories"] | keys["exclusions"]) - keys["candidates"], key=str):
        out.append(f"{key} has no candidate record")
    for key in sorted(keys["candidates"] - keys["repositories"] - keys["exclusions"], key=str):
        out.append(f"{key} was screened but neither admitted nor excluded")
    if out:
        return out  # the checks below assume well-formed records
    for mid in sorted({r["migration_id"] for r in data["repositories"]}):
        records = [r for r in data["repositories"] if r["migration_id"] == mid]
        out += [f"{mid}: {issue}" for issue in family_issues(records)]
        beyond = screening_report(data, mid)["beyond_ceiling"]
        if beyond:
            out.append(f"{mid}: {beyond} were admitted beyond the screening ceiling")
    return out


def _cross_migration_overlaps(records: Sequence[dict]) -> list:
    """Projects used by more than one migration: not independent samples."""
    by_url = {}
    for r in records:
        by_url.setdefault(_normal_url(r["manifest"]["url"]), set()).add(r["migration_id"])
    return [{"url": u, "migrations": sorted(m)} for u, m in sorted(by_url.items()) if len(m) > 1]


def uses_probe_files(manifest: dict) -> bool:
    return any(f"{PROBE_MOUNT}/" in arg for arg in manifest.get("probe_command") or ())


def probe_files(directory: Union[str, Path]) -> list:
    """Dataset-relative paths of every file that would be copied to ``/probe``."""
    root = Path(directory) / PROBE_DIR
    return sorted(p.relative_to(directory).as_posix() for p in root.rglob("*")
                  if p.is_file() and p.relative_to(root).parts[0] not in PROBE_EXCLUDED)


def _probe_issues(directory: Path, data: dict) -> list:
    """Probe files that a manifest needs and the freeze would not cover."""
    out = []
    for r in data["repositories"]:
        if not uses_probe_files(r["manifest"]):
            continue
        name = f"{r['migration_id']}/{r['repo_id']}"
        if not probe_files(directory):
            out.append(f"{name}: the probe command uses {PROBE_MOUNT} but {PROBE_DIR}/ has no files")
            continue
        for arg in r["manifest"]["probe_command"]:
            if arg.startswith(f"{PROBE_MOUNT}/") and not (directory / PROBE_DIR / arg[len(PROBE_MOUNT) + 1:]).exists():
                out.append(f"{name}: probe file {PROBE_DIR}{arg[len(PROBE_MOUNT):]} does not exist")
    return out


def _frozen_manifest(record: dict, partition: str) -> dict:
    return {**record["manifest"], "partition": partition}


def _assignments(data: dict, seed: int) -> dict:
    """Splits and per-repository partitions, computed only from curation records."""
    migrations, repositories = {}, []
    for mid in sorted({r["migration_id"] for r in data["repositories"]}):
        records = sorted((r for r in data["repositories"] if r["migration_id"] == mid), key=lambda r: r["repo_id"])
        families = {r["family_id"] for r in records}
        forced = {r["family_id"] for r in records if r.get("forced_development")}
        report = screening_report(data, mid)
        problems = list(report["floor_problems"])
        split = None
        if not problems:
            try:
                split = split_families(mid, families, forced, seed)
            except DatasetError as exc:
                problems = exc.issues
        if split is None:  # feasibility only: no held-out partition exists
            order = sorted(families, key=lambda f: order_key(seed, mid, f))
            split = {"seed": seed, "n_families": len(families), "forced_development": sorted(forced),
                     "order": order, "development": order, "held_out": []}
        migrations[mid] = {"scope": "feasibility_only" if problems else "main_study", "scope_reasons": problems,
                           "screening": report, "split": split}
        for r in records:
            partition = "held_out" if r["family_id"] in split["held_out"] else "development"
            declared = r["manifest"].get("partition")
            if declared not in (None, partition):
                raise DatasetError(f"{mid}/{r['repo_id']}: manifest declares partition {declared}, the split gives {partition}")
            repositories.append({
                "migration_id": mid, "repo_id": r["repo_id"], "family_id": r["family_id"], "partition": partition,
                "commit_sha": r["manifest"]["commit_sha"], "record_sha256": sha256_json(r),
                "manifest_sha256": sha256_json(_frozen_manifest(r, partition)),
            })
    return {"migrations": migrations, "repositories": repositories}


def build_dataset_freeze(directory: Union[str, Path], *, protocol_path: Union[str, Path], created_at: str,
                         extra_files: Sequence[str] = (), seed: int = SPLIT_SEED) -> dict:
    """Compute the freeze manifest. Everything under ``probes/`` is hashed.
    ``extra_files`` are dataset-relative paths of other files to hash."""
    directory = Path(directory)
    data = load_dataset(directory)
    issues = dataset_issues(data)
    if not data["repositories"]:
        issues.append("no repository is admitted")
    if not issues:
        issues = _probe_issues(directory, data)
    if issues:
        raise DatasetError(issues)
    body = _assignments(data, seed)
    main = [m for m, v in body["migrations"].items() if v["scope"] == "main_study"]
    freeze = {
        "schema": FREEZE_SCHEMA, "created_at": created_at, "seed": seed,
        "protocol_sha256": sha256_file(protocol_path),
        "study_scope": "main_study" if len(main) >= MIN_MAIN_STUDY_MIGRATIONS else "feasibility_pilot",
        "main_study_migrations": main, **body,
        "cross_migration_overlaps": _cross_migration_overlaps(data["repositories"]),
        "files": {f: sha256_file(directory / f) for f in sorted({*DATA_FILES, *extra_files, *probe_files(directory)}) if (directory / f).exists()},
    }
    absent = [f for f in extra_files if f not in freeze["files"]]
    if absent:
        raise DatasetError(f"extra files not found: {absent}")
    freeze["freeze_sha256"] = sha256_json(freeze)
    return freeze


def write_once(path: Union[str, Path], obj: dict) -> None:
    """Write a freeze manifest; an existing one is never overwritten."""
    with open(path, "x", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, sort_keys=True, ensure_ascii=False)
        fh.write("\n")


def freeze_dataset(directory: Union[str, Path], **kwargs) -> dict:
    freeze = build_dataset_freeze(directory, **kwargs)
    write_once(Path(directory) / FREEZE_NAME, freeze)
    return freeze


def self_hash_ok(manifest: dict) -> bool:
    body = {k: v for k, v in manifest.items() if k != "freeze_sha256"}
    return manifest.get("freeze_sha256") == sha256_json(body)


def dataset_freeze_issues(directory: Union[str, Path], protocol_path: Optional[Union[str, Path]] = None) -> list:
    """Re-verify a frozen dataset: file hashes, the manifest's own hash, and a
    recomputation of the split from the records."""
    directory = Path(directory)
    path = directory / FREEZE_NAME
    if not path.is_file():
        return [f"{FREEZE_NAME} does not exist: the dataset is not frozen"]
    try:
        freeze = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return [f"{FREEZE_NAME} is not valid JSON: {exc}"]
    if not isinstance(freeze, dict) or freeze.get("schema") != FREEZE_SCHEMA:
        return [f"{FREEZE_NAME} is not a {FREEZE_SCHEMA} manifest"]
    out = []
    if not self_hash_ok(freeze):
        out.append("the freeze manifest was modified after it was written")
    for name, digest in (freeze.get("files") or {}).items():
        if not (directory / name).is_file():
            out.append(f"{name} is missing")
        elif sha256_file(directory / name) != digest:
            out.append(f"{name} changed after the freeze")
    added = sorted(set(probe_files(directory)) - set(freeze.get("files") or {}))
    if added:  # a new module next to a probe could shadow one of its imports
        out.append(f"{added} were added after the freeze")
    if protocol_path is not None and sha256_file(protocol_path) != freeze.get("protocol_sha256"):
        out.append("the protocol changed after the freeze")
    if out:
        return out
    try:
        data = load_dataset(directory)
        out = dataset_issues(data)
        if not out:
            body = _assignments(data, freeze["seed"])
            if body["migrations"] != freeze["migrations"] or body["repositories"] != freeze["repositories"]:
                out.append("recomputing the split from the records gives a different assignment")
    except (DatasetError, ValueError) as exc:
        out.append(str(exc))
    return out


def load_frozen(directory: Union[str, Path]) -> tuple:
    """``(freeze, manifests)`` after re-verification. Manifests carry the split's partition."""
    issues = dataset_freeze_issues(directory)
    if issues:
        raise DatasetError(issues)
    directory = Path(directory)
    freeze = json.loads((directory / FREEZE_NAME).read_text(encoding="utf-8"))
    partition = {(r["migration_id"], r["repo_id"]): r["partition"] for r in freeze["repositories"]}
    records = load_dataset(directory)["repositories"]
    manifests = [_frozen_manifest(r, partition[(r["migration_id"], r["repo_id"])]) for r in records]
    return freeze, sorted(manifests, key=lambda m: (m["migration_id"], m["repo_id"]))
