"""Run arms over frozen repositories and record every assigned run.

The output directory holds

    run_header.json   the fixed plan: assignments, order, seeds and freeze hashes
    baselines.jsonl   append-only, every old-version run made before the arms
    attempts.jsonl    append-only log of every attempt
    runs.jsonl        append-only, one terminal molt.run_record.v1 per assignment
    patches/, artifacts/

Interrupting and restarting is safe. A patch that was already produced is never
generated again, and an interrupted attempt counts as an infrastructure retry.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import shutil
import tempfile
import time
import traceback
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, Sequence, Union

from ..baselines.base import NO_MODEL_COST_BASIS, ArmFailed, ArmPaused, ArmResult
from ..verification.environment import tar_directory
from ..verification.manifest import parse_manifest
from .dataset import FREEZE_NAME, PROBE_DIR, PROBE_EXCLUDED, baseline_differences, load_dataset, load_frozen, uses_probe_files
from .freeze import method_freeze_issues
from .records import (
    ARMS,
    INFRASTRUCTURE_ERROR,
    NO_MODEL_CALLS,
    PARTITIONS,
    RUN_RECORD_SCHEMA,
    RecordError,
    add_known,
    append_jsonl,
    check_run_records,
    order_key,
    read_jsonl,
    recover_torn_tail,
    run_record_issues,
    sha256_json,
    sha256_text,
    stage_field,
    sum_usage,
    verification_issues,
)

HEADER_SCHEMA = "molt.run_header.v1"
MAX_INFRASTRUCTURE_RETRIES = 2

TERMINAL_FROM_VERIFICATION = {"success": "success", "policy_violation": "forbidden_edit", "timeout": "timeout"}


class PartitionError(ValueError):
    """A run would cross the development/held-out boundary."""


class FreezeError(RuntimeError):
    """A held-out run lacks valid dataset and method freezes."""

    def __init__(self, issues):
        self.issues = list(issues)
        super().__init__("; ".join(self.issues))


class BaselineError(RuntimeError):
    """A repository's old-version run did not succeed, so no arm can be judged on it."""


class RunPaused(RuntimeError):
    """A quota or permission gate closed. Restart the runner to continue."""


@dataclass(frozen=True)
class Assignment:
    run_id: str
    migration_id: str
    repo_id: str
    arm: str
    replicate: int


def plan(manifests: Iterable[Mapping], arms: Iterable[str], replicates: Mapping[str, int], seed: int) -> list:
    """Every arm x repository x replicate, in an order fixed by the seed."""
    out = []
    for m in manifests:
        for arm in arms:
            for r in range(1, replicates[arm] + 1):
                run_id = f"{m['migration_id']}--{m['repo_id']}--{arm}--r{r}"
                out.append(Assignment(run_id, m["migration_id"], m["repo_id"], arm, r))
    if len({a.run_id for a in out}) != len(out):
        raise ValueError("duplicate assignments: a repository appears twice in one migration")
    return sorted(out, key=lambda a: (order_key(seed, a.run_id), a.run_id))


def public_manifest(manifest: Mapping) -> dict:
    """What a method may know: the final probe and curation notes are removed."""
    return {**manifest, "probe_command": None, "notes": None}


def checkout_from(source) -> Callable[[Mapping, Path], None]:
    """Clean trees for the arms from a verification ``Source`` (e.g. ``GitSource``).

    ``.git`` is removed, so no method can read history beyond the pinned commit.
    """
    def checkout(manifest: Mapping, dest: Path) -> None:
        source.checkout(parse_manifest(manifest), dest)
        shutil.rmtree(dest / ".git", ignore_errors=False)

    return checkout


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


@dataclass
class _State:
    """What the attempt log already says about one assignment."""

    started: int = 0  # earlier attempts, all of which failed or were interrupted
    open_attempt: bool = False  # started, then no outcome was logged
    generated: Optional[dict] = None
    spend: tuple = ()  # (usage, cost, basis) of every attempt that produced no patch
    verifier_s: tuple = ()  # verifier seconds of every failed attempt; None when unknown
    errors: tuple = ()
    pauses: int = 0


def _needs_verification(stored: Mapping) -> bool:
    return stored["patch_sha256"] is not None and (stored["terminal_status"] is None or stored["verify_anyway"])


class BenchmarkRunner:
    """Execute a fixed plan.

    ``verify`` is the injected contract callable. ``checkout(manifest, dest)``
    creates a clean tree of the pinned commit at ``dest``.
    """

    def __init__(self, *, arms: Mapping[str, object], replicates: Mapping[str, int], partition: str, seed: int,
                 verify: Callable, checkout: Callable[[Mapping, Path], None], out_dir: Union[str, Path],
                 manifests: Optional[Sequence[Mapping]] = None, dataset_dir: Union[str, Path, None] = None,
                 method_freeze: Union[str, Path, None] = None, repo_root: Union[str, Path, None] = None,
                 protocol_path: Union[str, Path, None] = None, now: Callable[[], str] = utc_now):
        if partition not in PARTITIONS:
            raise PartitionError(f"unknown partition {partition!r}")
        if not arms or set(arms) - set(ARMS) or set(arms) != set(replicates):
            raise ValueError("arms must be a non-empty subset of A-F with a replicate count for each")
        if any(not isinstance(n, int) or n < 1 for n in replicates.values()):
            raise ValueError("replicate counts must be positive integers")
        self.arms = {a: arms[a] for a in sorted(arms)}
        self.replicates, self.partition, self.seed = dict(replicates), partition, seed
        self.verify, self.checkout, self.now = verify, checkout, now
        self.out = Path(out_dir)
        self.dataset_dir, self.method_freeze = dataset_dir, method_freeze
        self.repo_root, self.protocol_path = repo_root, protocol_path
        if partition == "held_out":
            if manifests is not None:
                raise PartitionError("held-out repositories come only from the frozen dataset; do not pass manifests")
            self._check_freezes()
            frozen, all_manifests = load_frozen(dataset_dir)
            main = set(frozen["main_study_migrations"])
            chosen = [m for m in all_manifests if m["partition"] == "held_out" and m["migration_id"] in main]
            self._admitted = {(r["migration_id"], r["repo_id"]): r for r in load_dataset(dataset_dir)["repositories"]}
            if not chosen:
                raise PartitionError("the frozen dataset has no held-out repository")
        else:
            chosen = self._development_manifests(manifests)
        self.manifests = {(m["migration_id"], m["repo_id"]): dict(m) for m in chosen}
        self.assignments = plan(chosen, self.arms, self.replicates, seed)
        self._declared_freezes = self._freeze_hashes()
        self._baselines = {}  # (migration, repository) -> hash of the old-version record made by this process
        self._verifier_s = 0.0  # verifier seconds of the current attempt

    # -- guards ------------------------------------------------------------

    def _check_freezes(self) -> None:
        missing = [n for n in ("dataset_dir", "method_freeze", "repo_root", "protocol_path") if getattr(self, n) is None]
        if missing:
            raise FreezeError([f"held-out runs need {', '.join(missing)}"])
        issues = method_freeze_issues(
            self.method_freeze, repo_root=self.repo_root, dataset_dir=self.dataset_dir, protocol_path=self.protocol_path,
            arms=self.arms, replicates=self.replicates, run_seed=self.seed)
        if issues:
            raise FreezeError(issues)

    def _development_manifests(self, manifests) -> list:
        """With a frozen dataset only its own development manifests pass, unchanged:
        an edited label must not be able to open the held-out partition."""
        frozen = None
        if self.dataset_dir is not None and (Path(self.dataset_dir) / FREEZE_NAME).is_file():
            frozen = [m for m in load_frozen(self.dataset_dir)[1] if m["partition"] == "development"]
        manifests = list(frozen or [] if manifests is None else manifests)
        if not manifests:
            raise ValueError("no development manifest was given")
        wrong = [m.get("repo_id") for m in manifests
                 if m.get("partition") != "development" or (frozen is not None and m not in frozen)]
        if wrong:
            raise PartitionError(f"a development run may not touch {wrong}: "
                                 "not marked development, or not a development manifest of the frozen dataset")
        return manifests

    def _freeze_hashes(self) -> dict:
        def digest(path):
            path = Path(path) if path is not None else None
            return json.loads(path.read_text(encoding="utf-8"))["freeze_sha256"] if path and path.is_file() else None
        return {
            "dataset_freeze_sha256": digest(Path(self.dataset_dir) / FREEZE_NAME if self.dataset_dir else None),
            "method_freeze_sha256": digest(self.method_freeze) if self.partition == "held_out" else None,
        }

    def header(self) -> dict:
        return {
            "schema": HEADER_SCHEMA, "partition": self.partition, "seed": self.seed, "replicates": self.replicates,
            **self._declared_freezes,
            "arms": {a: sha256_json(arm.fingerprint()) for a, arm in self.arms.items()},
            "manifests": {f"{m}/{r}": sha256_json(v) for (m, r), v in sorted(self.manifests.items())},
            "assignments": [asdict(a) for a in self.assignments],
        }

    # -- persistent state --------------------------------------------------

    @property
    def runs_path(self) -> Path:
        return self.out / "runs.jsonl"

    @property
    def attempts_path(self) -> Path:
        return self.out / "attempts.jsonl"

    @property
    def baselines_path(self) -> Path:
        return self.out / "baselines.jsonl"

    def _open(self) -> dict:
        """Create or validate the output directory; return finished records by run id."""
        self.out.mkdir(parents=True, exist_ok=True)
        header = self.header()
        path = self.out / "run_header.json"
        if path.exists():
            if json.loads(path.read_text(encoding="utf-8")) != header:
                raise FreezeError(["the output directory belongs to a different plan or configuration; use a new directory"])
        else:
            if self.runs_path.exists() or self.attempts_path.exists():
                raise RecordError("the output directory has run data but no run_header.json")
            tmp = path.with_name("run_header.json.tmp")
            tmp.write_text(json.dumps(header, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            os.replace(tmp, path)
        for name in ("patches", "artifacts"):
            (self.out / name).mkdir(exist_ok=True)
        for path in (self.runs_path, self.attempts_path, self.baselines_path):
            recover_torn_tail(path)
        done = {r["run_id"]: r for r in check_run_records(read_jsonl(self.runs_path))}
        foreign = sorted(set(done) - {a.run_id for a in self.assignments})
        if foreign:
            raise RecordError(f"runs.jsonl holds records that are not in the plan: {foreign}")
        return done

    def _log(self, event: str, assignment: Assignment, **fields) -> dict:
        entry = {"event": event, "run_id": assignment.run_id, "at": self.now(), **fields}
        append_jsonl(self.attempts_path, entry)
        return entry

    def _state(self, run_id: str, uses_model: bool) -> _State:
        """Replay the log. An interrupted model attempt has unknown usage."""
        s = _State()
        spend, errors, seconds = [], [], []
        lost = (None, None, None) if uses_model else self._no_new_spend()

        def interrupted():
            errors.append("the previous attempt was interrupted")
            if s.generated is None:
                spend.append(lost)
                seconds.append(None if uses_model else 0.0)  # only a model arm runs tests while it works
            else:
                seconds.append(None if _needs_verification(s.generated) else 0.0)

        for e in read_jsonl(self.attempts_path):
            if e["run_id"] != run_id:
                continue
            kind = e["event"]
            if kind == "started":
                if s.open_attempt:
                    interrupted()
                s.started += 1
                s.open_attempt = True
            elif kind == "generated":
                s.generated = e
            elif kind == "infrastructure_error":
                s.open_attempt = False
                errors.append(e["error"])
                seconds.append(e.get("verifier_s"))
                if s.generated is None:
                    spend.append((e.get("usage"), e.get("cost_usd"), e.get("cost_basis")))
            elif kind == "paused":
                s.open_attempt = False
                s.started -= 1
                s.pauses += 1
                seconds.append(e.get("verifier_s"))
                if s.generated is None:
                    spend.append((e.get("usage"), e.get("cost_usd"), e.get("cost_basis")))
        if s.open_attempt:
            interrupted()
        s.spend, s.errors, s.verifier_s = tuple(spend), tuple(errors), tuple(seconds)
        return s

    # -- execution ---------------------------------------------------------

    def run(self, limit: Optional[int] = None) -> dict:
        """Run pending assignments (at most ``limit``) and return a status summary."""
        done = self._open()
        pending = [a for a in self.assignments if a.run_id not in done][:limit]
        self._establish_baselines(pending)
        for assignment in pending:
            if self.partition == "held_out":
                self._check_freezes()  # inputs are re-verified before every single run
            record = self._execute(assignment)
            issues = run_record_issues(record)
            if issues:
                raise RecordError(f"{assignment.run_id}: {'; '.join(issues)}")
            append_jsonl(self.runs_path, record)
        return self.status()

    def status(self) -> dict:
        records = {r["run_id"]: r for r in read_jsonl(self.runs_path)}
        counts = {}
        for r in records.values():
            counts[r["terminal_status"]] = counts.get(r["terminal_status"], 0) + 1
        pending = [a.run_id for a in self.assignments if a.run_id not in records]
        return {"assigned": len(self.assignments), "finished": len(records), "pending": pending,
                "complete": not pending, "terminal_statuses": dict(sorted(counts.items()))}

    def _establish_baselines(self, pending: Sequence[Assignment]) -> None:
        """Run the old version of every pending repository before any arm spends anything.

        The verifier remembers each success and compares later runs with it, which
        is how lost and newly skipped tests are found. A held-out baseline must also
        repeat a run that was frozen at admission.
        """
        for a in pending:
            key = (a.migration_id, a.repo_id)
            if key in self._baselines:
                continue
            if self.partition == "held_out":
                self._check_freezes()
            manifest = self.manifests[key]
            record = self.verify(manifest, "", "old")
            issues = verification_issues(record, repo_id=a.repo_id, commit_sha=manifest["commit_sha"],
                                         require_probe=manifest.get("probe_command") is not None)
            if not issues:
                append_jsonl(self.baselines_path, {"migration_id": a.migration_id, "at": self.now(), "record": record})
                if (record["status"], record.get("environment")) != ("success", "old"):
                    issues = [f"status is {record['status']} in environment {record.get('environment')!r}"]
            if issues:
                raise BaselineError(f"{a.migration_id}/{a.repo_id}: no successful old-version baseline: {'; '.join(issues)}")
            if self.partition == "held_out":
                self._check_probe(manifest, record)
                changed = baseline_differences(record, self._admitted[key])
                if changed:
                    raise FreezeError([f"{a.migration_id}/{a.repo_id}: the old-version run differs from the admission record in {changed}"])
            self._baselines[key] = sha256_json(record)

    def _check_probe(self, manifest: Mapping, record: Mapping) -> None:
        """A held-out record whose probe ran must have used the frozen probe files."""
        if not uses_probe_files(manifest) or stage_field(record, "probe", "status") not in ("pass", "fail", "timeout"):
            return
        frozen = hashlib.sha256(tar_directory(Path(self.dataset_dir) / PROBE_DIR, exclude=PROBE_EXCLUDED)).hexdigest()
        if (stage_field(record, "probe", "detail") or {}).get("probe_archive_sha256") != frozen:
            raise FreezeError([f"{manifest['repo_id']}: the verifier did not use the frozen probe directory "
                               f"{Path(self.dataset_dir) / PROBE_DIR} itself (a copy has other timestamps)"])

    def _call_verifier(self, manifest: Mapping, patch: str) -> dict:
        start = time.perf_counter()
        try:
            return self.verify(manifest, patch, "target")
        finally:
            self._verifier_s += time.perf_counter() - start

    def _tests_for(self, manifest: Mapping) -> Callable[[str], dict]:
        """The only verifier access an arm gets: its own repository, without the final probe."""
        visible = public_manifest(manifest)
        return lambda patch: self._call_verifier(visible, patch)

    def _produce(self, assignment: Assignment, manifest: Mapping) -> ArmResult:
        with tempfile.TemporaryDirectory(prefix="molt-bench-") as tmp:
            repo = Path(tmp) / "repo"
            self.checkout(manifest, repo)
            return self.arms[assignment.arm].run(
                public_manifest(manifest), repo, replicate=assignment.replicate, run_tests=self._tests_for(manifest))

    def _execute(self, a: Assignment) -> dict:
        manifest = self.manifests[(a.migration_id, a.repo_id)]
        uses_model = bool(getattr(self.arms[a.arm], "uses_model", True))
        while True:
            state = self._state(a.run_id, uses_model)
            if state.started > MAX_INFRASTRUCTURE_RETRIES:
                return self._finish(a, manifest, state, INFRASTRUCTURE_ERROR, None, None)
            self._log("started", a, attempt=state.started + 1)
            self._verifier_s = 0.0
            try:
                if state.generated is None:
                    result = self._produce(a, manifest)
                    if result.terminal_status == INFRASTRUCTURE_ERROR:
                        raise ArmFailed("the arm reported an infrastructure error", result.usage, result.cost_usd, result.cost_basis)
                    state.generated = self._store(a, result)
                    self._verifier_s = 0.0  # the arm's own test runs are in its provenance
                stored = state.generated
                if not _needs_verification(stored):
                    # The admitted repository is known to fail unmodified, so no edit cannot be a success.
                    status, verification, seconds = stored["terminal_status"] or "abstained", None, None
                else:
                    verification = self._verify(a, manifest, stored)
                    seconds = self._verifier_s
                    status = TERMINAL_FROM_VERIFICATION.get(verification["status"], "verification_failed")
                    if stored["terminal_status"] is not None and status != "success":
                        status = stored["terminal_status"]
            except ArmPaused as exc:
                self._log("paused", a, **self._failure(exc), artifacts=self._keep(a, state, exc))
                raise RunPaused(f"{a.run_id}: {exc}") from exc
            except FreezeError as exc:  # the operator's setup is wrong, not the run: keep its retries
                self._log("paused", a, **self._failure(ArmFailed(str(exc), *self._no_new_spend())))
                raise
            except ArmFailed as exc:
                self._log("infrastructure_error", a, **self._failure(exc), artifacts=self._keep(a, state, exc))
                continue
            except Exception as exc:  # a crash must end in a recorded status, not a missing run
                failed = ArmFailed(f"{type(exc).__name__}: {exc}", *(() if uses_model else self._no_new_spend()))
                self._log("infrastructure_error", a, **self._failure(failed), traceback=traceback.format_exc()[-4000:])
                continue
            return self._finish(a, manifest, state, status, verification, seconds)

    def _failure(self, exc: ArmFailed) -> dict:
        return {"error": str(exc), "usage": exc.usage, "cost_usd": exc.cost_usd, "cost_basis": exc.cost_basis,
                "verifier_s": round(self._verifier_s, 6)}

    def _store(self, a: Assignment, result: ArmResult) -> dict:
        """Persist the produced patch before anything can fail after it."""
        patch_path = None
        if result.patch:
            patch_path = f"patches/{a.run_id}.patch"
            (self.out / patch_path).write_bytes(result.patch.encode("utf-8", "surrogateescape"))
        artifacts = self._write_artifacts(a.run_id, result.artifacts)
        fields = {k: getattr(result, k) for k in (
            "terminal_status", "verify_anyway", "sites", "usage", "cost_usd", "cost_basis", "generation_s",
            "application_s", "rule_sha256", "provenance")}
        return self._log("generated", a, patch_path=patch_path, patch_sha256=sha256_text(result.patch) if result.patch else None,
                         artifacts=artifacts, **fields)

    def _write_artifacts(self, stem: str, files: Mapping) -> dict:
        out = {}
        for name, text in sorted(files.items()):
            rel = f"artifacts/{stem}.{Path(name).name}"
            (self.out / rel).write_text(text, encoding="utf-8")
            out[rel] = sha256_text(text)
        return out

    def _keep(self, a: Assignment, state: _State, exc: ArmFailed) -> dict:
        """What a failed or paused attempt had said so far, under a name that no other attempt uses."""
        return self._write_artifacts(f"{a.run_id}.stopped-{state.started + state.pauses + 1}", exc.artifacts)

    def _verify(self, a: Assignment, manifest: Mapping, stored: Mapping) -> dict:
        raw = (self.out / stored["patch_path"]).read_bytes()
        patch = raw.decode("utf-8", "surrogateescape")
        if sha256_text(patch) != stored["patch_sha256"]:
            raise ArmFailed("the stored patch no longer matches its recorded hash", *self._no_new_spend())
        record = self._call_verifier(manifest, patch)
        issues = verification_issues(record, repo_id=a.repo_id, commit_sha=manifest["commit_sha"],
                                     require_probe=manifest.get("probe_command") is not None, require_baseline=True)
        if issues:
            raise ArmFailed(f"unusable verification record: {'; '.join(issues)}", *self._no_new_spend())
        if record["status"] == "infrastructure_error":
            raise ArmFailed("the verifier reported an infrastructure error", *self._no_new_spend())
        if self.partition == "held_out":
            self._check_probe(manifest, record)
        return record

    @staticmethod
    def _no_new_spend() -> tuple:
        return dict(NO_MODEL_CALLS), 0.0, NO_MODEL_COST_BASIS

    def _finish(self, a, manifest, state: _State, status, verification, seconds) -> dict:
        stored = state.generated or {}
        spend = list(state.spend)
        if stored:
            spend.insert(0, (stored["usage"], stored["cost_usd"], stored["cost_basis"]))
        cost = add_known(c for _, c, _ in spend)
        # What each amount rests on is kept: an asserted price must not read as a measured one.
        basis = "; ".join(dict.fromkeys(b for _, _, b in spend if b))
        if not stored:
            basis = "; ".join(filter(None, [basis, "no patch was produced; cost is the sum of failed attempts"])) \
                if cost is not None else "unavailable: usage of a failed attempt is unknown"
        if stored and state.spend:
            basis += "; includes failed attempts" if cost is not None else "; unavailable because a failed attempt has unknown usage"
        # Failed attempts used compute too, so their verifier time counts.
        verifier = [*state.verifier_s, *([] if seconds is None else [round(seconds, 6)])]
        provenance = {
            **(stored.get("provenance") or {}), "manifest_sha256": sha256_json(manifest),
            "finished_at": self.now(), "artifacts": stored.get("artifacts") or {}, "attempt_errors": list(state.errors),
            "pauses": state.pauses, "baseline_sha256": self._baselines.get((a.migration_id, a.repo_id)),
        }
        return {
            "schema": RUN_RECORD_SCHEMA, "run_id": a.run_id, "migration_id": a.migration_id, "repo_id": a.repo_id,
            "family_id": manifest["family_id"], "partition": self.partition, "arm": a.arm, "replicate": a.replicate,
            "terminal_status": status, "patch_sha256": stored.get("patch_sha256"), "patch_path": stored.get("patch_path"),
            "verification": verification, "sites": stored.get("sites"),
            "usage": sum_usage(u for u, _, _ in spend), "cost_usd": cost, "cost_basis": basis,
            "runtime_s": {"generation": stored.get("generation_s"), "application": stored.get("application_s"),
                          "verification": add_known(verifier) if verifier else None},
            "rule_sha256": stored.get("rule_sha256"),
            "infrastructure_retries": min(MAX_INFRASTRUCTURE_RETRIES, state.started),
            "provenance": provenance,
        }
