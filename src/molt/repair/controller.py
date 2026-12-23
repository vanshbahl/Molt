"""One bounded, development-only repair trajectory.

State machine (``TRANSITIONS`` is enforced and every step is logged)::

    START -> PROPOSE -> VALIDATE -> APPLY_AND_VERIFY -> DECIDE -> FEEDBACK -> PROPOSE ...
                            |  invalid or repeated          |
                            +-----------> DECIDE            +-> SELECT -> DONE

Only the rule changes. Each candidate is applied to a disposable copy of every
development tree and verified by the injected ``verify`` callable; the source
trees are hashed before and after and any change aborts the run. Before the
first proposal every unmodified tree must pass on the old dependency version:
target runs are compared with that baseline. Budgets
1/2/3/5 are prefixes of this one trajectory, so no prompt reveals the cap.

Stop rules (protocol section 15): the budget, or a repeated rule hash. An
infrastructure failure also stops the run, and budgets it left unfinished are
marked incomplete rather than scored.
"""

from __future__ import annotations

import copy
import datetime
import hashlib
import json
import os
import secrets
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional, Union

from .. import ENGINE_VERSION
from ..engine import apply_rule, transform_source
from ..inference.client import NoRequestMade
from ..inference.evidence import (
    EvidencePacket,
    HeldOutAccessError,
    require_development,
    require_development_manifest,
    require_development_path,
    sha256_text,
)
from ..inference.generate import propose, write_immutable_json
from ..inference.prompts import initial_turns, repair_turns, system_prompt, template_hashes
from ..inference.usage import UsageLedger, strict_totals
from ..parser import discover_python_files
from ..schema import load_rule
from ..verification.policy import patch_digest
from ..verifier import copy_repo
from .feedback import FeedbackLimits, build_feedback, source_snippets
from .labels import excused_abstentions, lines_moved

TRAJECTORY_SCHEMA = "molt.repair_trajectory.v1"
VERIFICATION_SCHEMA = "molt.verification.v1"
VERIFICATION_STATUSES = {
    "success", "policy_violation", "install_failure", "wrong_dependency_version", "syntax_error", "test_failure",
    "collection_changed", "probe_failure", "timeout", "infrastructure_error"}
SWEEP_BUDGETS = (1, 2, 3, 5)
SELECTION_ORDER = (
    "eligible: schema/semantic validity, no policy violation, every required safety fixture passes",
    "more verified development successes",
    "fewer unsafe fixture edits",
    "fewer abstained sites, not counting flags on sites labelled for a person",
    "earliest proposal",
)

START, PROPOSE, VALIDATE, APPLY, DECIDE, FEEDBACK, SELECT, DONE = (
    "START", "PROPOSE", "VALIDATE", "APPLY_AND_VERIFY", "DECIDE", "FEEDBACK", "SELECT", "DONE")
TRANSITIONS = {
    START: {PROPOSE},
    PROPOSE: {VALIDATE, SELECT},  # SELECT: transport failure or client refusal
    VALIDATE: {APPLY, DECIDE},  # DECIDE: invalid output or repeated rule
    APPLY: {DECIDE, SELECT},  # SELECT: verification infrastructure failure
    DECIDE: {FEEDBACK, SELECT},
    FEEDBACK: {PROPOSE},
    SELECT: {DONE},
    DONE: set(),
}

# Stop reasons. Those in COMPLETE_STOPS settle every larger budget as well.
BUDGET_REACHED = "budget_reached"
DUPLICATE_RULE = "duplicate_rule_hash"
UNBEATABLE = "unbeatable_candidate"
TRANSPORT = "transport_failure"
CLIENT_REFUSED = "client_refused"
VERIFICATION_INFRASTRUCTURE = "verification_infrastructure_error"
COMPLETE_STOPS = {BUDGET_REACHED, DUPLICATE_RULE, UNBEATABLE}


class RepairError(RuntimeError):
    """The loop's own invariants were violated; no result is produced."""


@dataclass(frozen=True)
class DevelopmentRepo:
    """A development manifest and a clean checkout of its pinned commit.

    ``human_decisions`` lists the ``(file, line)`` sites labelled as a person's
    decision. They affect scoring only and never reach the model or the verifier.
    """

    manifest: dict
    tree: Path
    human_decisions: tuple = ()

    def __post_init__(self):
        require_development_manifest(self.manifest)
        require_development_path(self.tree, f"tree of {self.manifest['repo_id']!r}")
        if not Path(self.tree).is_dir():
            raise ValueError(f"tree of {self.manifest['repo_id']!r} is not a directory: {self.tree}")
        known = set(discover_python_files(self.tree)) if self.human_decisions else set()
        for file, line in self.human_decisions:
            if file not in known or not 1 <= line <= len(_read(Path(self.tree) / file).splitlines()):
                raise ValueError(f"label {file}:{line} of {self.manifest['repo_id']!r} is not in a file the engine reads")

    @property
    def repo_id(self) -> str:
        return self.manifest["repo_id"]

    @property
    def method_manifest(self) -> dict:
        """What the verifier receives: no final probe and no curation notes, as for arms A and B."""
        return {**copy.deepcopy(self.manifest), "probe_command": None, "notes": None}


@dataclass(frozen=True)
class SafetyFixture:
    """One source file with a known acceptable result.

    The rule passes if it leaves ``source`` unchanged or, when ``expected`` is
    given, produces exactly ``expected`` or one of ``also_accepted``. A missed
    edit is therefore not unsafe.
    It must also abstain on every line in ``must_flag``: a rule that drops a
    declared abstention hides a decision that a person has to make.
    Failed fixtures are quoted in the repair prompt, so an unlabelled one is refused.
    """

    fixture_id: str
    source: str
    expected: Optional[str] = None
    required: bool = True
    partition: Optional[str] = None
    must_flag: tuple = ()
    also_accepted: tuple = ()

    def __post_init__(self):
        require_development({"partition": self.partition}, f"safety fixture {self.fixture_id!r}")


@dataclass(frozen=True)
class RepairConfig:
    max_proposals: int = 5
    max_infrastructure_retries: int = 2
    # Not registered in the protocol, hence off by default: stop once a candidate
    # cannot be beaten under SELECTION_ORDER. Changes request counts, not selection.
    stop_when_unbeatable: bool = False
    limits: FeedbackLimits = field(default_factory=FeedbackLimits)

    def __post_init__(self):
        if self.max_proposals not in SWEEP_BUDGETS:
            raise ValueError(f"max_proposals must be one of {SWEEP_BUDGETS}")
        if not 0 <= self.max_infrastructure_retries <= 2:
            raise ValueError("at most 2 identical infrastructure retries are allowed")


def tree_sha256(root: Union[str, Path]) -> str:
    """Hash every file, mode bit and link of a tree, except .git and bytecode caches."""
    root = Path(root)
    digest = hashlib.sha256()

    def add(*fields: bytes) -> None:
        for item in fields:
            digest.update(len(item).to_bytes(8, "big") + item)

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        linked = [d for d in dirnames if (base / d).is_symlink()]
        dirnames[:] = sorted(d for d in dirnames if d not in (".git", "__pycache__") and d not in linked)
        for name in sorted(filenames + linked):
            path = base / name
            rel = os.fsencode(path.relative_to(root).as_posix())
            if path.is_symlink():
                add(b"link", rel, os.fsencode(os.readlink(path)))
            elif path.is_file():
                add(b"exec" if os.access(path, os.X_OK) else b"file", rel, path.read_bytes())
    return digest.hexdigest()


patch_sha256 = patch_digest  # one definition, so records and candidates always agree


def selection_key(candidate: dict) -> tuple:
    """Sort key for eligible candidates; the smallest is selected."""
    totals = candidate["evaluation"]["totals"]
    return (-totals["verified_successes"], totals["unsafe_edits"], _counted_abstentions(totals), candidate["proposal_index"])


def _counted_abstentions(totals: dict) -> int:
    return totals["abstained"] - totals["excused_abstentions"]


def select_candidate(candidates: Iterable[dict]) -> Optional[dict]:
    """Best eligible candidate under SELECTION_ORDER, or None (a failed rule)."""
    return min((c for c in candidates if c["eligible"]), key=selection_key, default=None)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


class RepairController:
    """Runs one trajectory. Create a new controller for each generation replicate."""

    def __init__(self, *, client, packet: EvidencePacket, repos: Iterable[DevelopmentRepo],
                 fixtures: Iterable[SafetyFixture], verify: Callable[..., dict], verifier_label: str,
                 replicate: int = 1, config: RepairConfig = RepairConfig(),
                 ledger: Optional[UsageLedger] = None, out_dir: Union[str, Path, None] = None):
        self.client, self.packet, self.verify, self.config = client, packet, verify, config
        self.repos, self.fixtures = tuple(repos), tuple(fixtures)
        self.verifier_label, self.replicate, self.ledger = verifier_label, replicate, ledger
        self._check_inputs()
        now = datetime.datetime.now(datetime.timezone.utc)
        self.run_id = now.strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
        self.out_dir = Path(out_dir) / f"trajectory_{self.run_id}" if out_dir is not None else None
        self.state = START
        self.transitions = []
        self.candidates = []
        self.unconsumed_requests = []
        self.baselines = []
        self._trees = {}

    def _check_inputs(self) -> None:
        if not self.repos:
            raise ValueError("at least one development repository is required")
        ids = [r.repo_id for r in self.repos]
        if len(set(ids)) != len(ids):
            raise ValueError("development repository ids must be unique")
        foreign = {r.manifest["migration_id"] for r in self.repos} - {self.packet.migration_id}
        if foreign:
            raise ValueError(f"repositories belong to another migration than the packet: {sorted(foreign)}")
        names = [f.fixture_id for f in self.fixtures]
        if len(set(names)) != len(names):
            raise ValueError("safety fixture ids must be unique")
        if not any(f.required for f in self.fixtures):
            raise ValueError("at least one required safety fixture is needed; an unrun check is never a pass")

    # -- state machine ------------------------------------------------------

    def _go(self, state: str, why: str = "") -> None:
        if state not in TRANSITIONS[self.state]:
            raise RepairError(f"illegal transition {self.state} -> {state}")
        self.transitions.append({"from": self.state, "to": state, "proposal_index": len(self.candidates), "why": why})
        self.state = state

    def run(self) -> dict:
        """Run to a terminal state and return a ``molt.repair_trajectory.v1`` record."""
        if self.state != START:
            raise RepairError("a controller runs once; create a new one for another replicate")
        started = _now()
        self._trees = {r.repo_id: tree_sha256(r.tree) for r in self.repos}
        self._verify_baselines()
        stop_reason, detail = self._loop()
        self._go(DONE)
        record = self._record(started, stop_reason, detail)
        if self.out_dir is not None:
            write_immutable_json(self.out_dir / "trajectory.json", record)
        return record

    def _verify_baselines(self) -> None:
        """Run every unmodified tree on the old version, so the verifier can detect lost or skipped tests."""
        for repo in self.repos:
            record, _ = self._verify(repo, "", "old")
            if record["status"] != "success":
                raise RepairError(f"the old-version baseline of {repo.repo_id!r} is {record['status']!r}, not 'success'; "
                                  "no proposal was requested")
            self.baselines.append(record)
        self._check_trees()

    def _loop(self) -> tuple:
        feedback = None
        while True:
            self._go(PROPOSE)
            try:
                proposal = self._propose(feedback)
            except NoRequestMade as exc:
                if not self.candidates:
                    raise  # nothing was sent, so there is no trajectory to report
                self._go(SELECT, CLIENT_REFUSED)
                return CLIENT_REFUSED, str(exc)
            if not proposal.consumed:
                self.unconsumed_requests.append(proposal.to_dict())
                self._go(SELECT, TRANSPORT)
                return TRANSPORT, proposal.error
            candidate = self._new_candidate(proposal, feedback)
            self.candidates.append(candidate)
            self._go(VALIDATE)
            if candidate["proposal_index"] == 1 and self.out_dir is not None:
                write_immutable_json(self.out_dir / "initial_proposal.json", self._initial_artifact())

            if candidate["disposition"] == "evaluated":
                self._go(APPLY)
                complete = self._evaluate(candidate)
                self._check_trees()
                if not complete:
                    self._go(SELECT, VERIFICATION_INFRASTRUCTURE)
                    return VERIFICATION_INFRASTRUCTURE, "verification did not complete after the allowed retries"
            self._go(DECIDE, candidate["disposition"])

            stop = self._stop_reason(candidate)
            if stop:
                self._go(SELECT, stop)
                return stop, None
            self._go(FEEDBACK)
            feedback = self._feedback(candidate)

    def _stop_reason(self, candidate: dict) -> Optional[str]:
        if candidate["disposition"] == "duplicate":
            return DUPLICATE_RULE
        if len(self.candidates) >= self.config.max_proposals:
            return BUDGET_REACHED
        if self.config.stop_when_unbeatable and candidate["eligible"]:
            totals = candidate["evaluation"]["totals"]
            if (totals["verified_successes"], totals["unsafe_edits"], _counted_abstentions(totals)) == (len(self.repos), 0, 0):
                return UNBEATABLE
        return None

    # -- proposal -----------------------------------------------------------

    def _propose(self, feedback: Optional[dict]):
        index = len(self.candidates) + 1
        turns = repair_turns(self.packet, feedback["packet"]) if feedback else initial_turns(self.packet)
        return propose(
            self.client, system_prompt(self.packet.rule_schema_version), turns, schema_version=self.packet.rule_schema_version,
            purpose="initial_proposal" if index == 1 else "repair_proposal",
            context={"run_id": self.run_id, "migration_id": self.packet.migration_id, "replicate": self.replicate,
                     "proposal_index": index},
            ledger=self.ledger, raw_dir=self.out_dir / "responses" if self.out_dir is not None else None)

    def _new_candidate(self, proposal, feedback: Optional[dict]) -> dict:
        parent = self.candidates[-1] if self.candidates else None
        duplicate_of = next((c["proposal_index"] for c in self.candidates
                             if proposal.valid and c["proposal"]["outcome"] == "valid"
                             and c["rule_sha256"] == proposal.rule_sha256), None)
        disposition = "invalid" if not proposal.valid else "duplicate" if duplicate_of else "evaluated"
        return {
            "proposal_index": len(self.candidates) + 1,
            "rule_sha256": proposal.rule_sha256 if proposal.valid else None,
            "parent_proposal_index": parent["proposal_index"] if parent else None,
            "parent_rule_sha256": parent["rule_sha256"] if parent else None,
            "parent_response_sha256": parent["proposal"]["response_sha256"] if parent else None,
            "reference_rule_sha256": feedback["reference_rule_sha256"] if feedback else None,
            "feedback": {"packet": feedback["packet"], **feedback["record"]} if feedback else None,
            "disposition": disposition,
            "duplicate_of": duplicate_of,
            "proposal": proposal.to_dict(),
            "evaluation": None,
            "eligible": False,
        }

    def _initial_artifact(self) -> dict:
        """Arm C input: the first proposal exactly as received, before any repair."""
        first = self.candidates[0]
        proposal = first["proposal"]
        return {
            "schema": "molt.initial_proposal.v1", "run_id": self.run_id, "migration_id": self.packet.migration_id,
            "replicate": self.replicate, "arm": "C", "status": "rule" if proposal["outcome"] == "valid" else "failed_rule",
            "outcome": proposal["outcome"], "rule": proposal["rule"] if proposal["outcome"] == "valid" else None,
            "rule_sha256": first["rule_sha256"], "response_text": proposal["response_text"],
            "response_sha256": proposal["response_sha256"], "source": proposal["source"],
        }

    # -- evaluation ---------------------------------------------------------

    def _evaluate(self, candidate: dict) -> bool:
        """Apply and verify on the full development set. False if infrastructure failed."""
        rule = candidate["proposal"]["rule"]
        fixtures = [self._run_fixture(rule, f) for f in self.fixtures]
        repos = [self._run_repo(rule, r) for r in self.repos]
        complete = all(r["verification"]["status"] != "infrastructure_error" for r in repos)
        required_pass = all(f["passed"] for f in fixtures if f["required"])
        violations = sum(r["verification"]["status"] == "policy_violation" for r in repos)
        candidate["evaluation"] = {
            "complete": complete,
            "totals": {
                "repositories": len(repos),
                "verified_successes": sum(r["verified_success"] for r in repos),
                "changed": sum(r["sites_summary"]["changed"] for r in repos),
                "abstained": sum(r["sites_summary"]["abstained"] for r in repos),
                "excused_abstentions": sum(r["human_decisions"]["excused_abstentions"] for r in repos),
                "unsafe_edits": sum(f["unsafe_edits"] for f in fixtures),
                "policy_violations": violations,
                "required_fixtures_pass": required_pass,
            },
            "fixtures": fixtures,
            "repositories": repos,
        }
        candidate["eligible"] = complete and required_pass and violations == 0
        return complete

    @staticmethod
    def _run_fixture(rule: dict, fixture: SafetyFixture) -> dict:
        actual, changed, error, unflagged = None, 0, None, list(fixture.must_flag)
        try:
            actual, sites = transform_source(fixture.source, load_rule(copy.deepcopy(rule)), fixture.fixture_id)
            changed = sum(s.decision == "changed" for s in sites)
            unflagged = sorted(set(fixture.must_flag) - {s.line for s in sites if s.decision == "abstained"})
        except Exception as exc:  # an engine crash on a fixture is a failed safety check, not a crash of the loop
            error = f"{type(exc).__name__}: {exc}"
        safe = error is None and actual in (fixture.source, fixture.expected, *fixture.also_accepted)
        passed = safe and not unflagged
        return {"fixture_id": fixture.fixture_id, "required": fixture.required, "passed": passed,
                "unsafe_edits": 0 if safe or error else max(1, changed), "error": error, "unflagged_lines": unflagged,
                "source": fixture.source, "expected": fixture.expected, "actual": actual,
                **({"also_accepted": list(fixture.also_accepted)} if fixture.also_accepted else {})}

    def _run_repo(self, rule: dict, repo: DevelopmentRepo) -> dict:
        with tempfile.TemporaryDirectory(prefix="molt-repair-") as tmp:
            workdir = Path(tmp) / "repo"
            copy_repo(Path(repo.tree), workdir)
            try:
                result = apply_rule(copy.deepcopy(rule), workdir, repo_label=repo.repo_id).to_dict()
                engine_error = None
            except Exception as exc:  # recorded as a failed application; the unmodified tree is still verified
                engine_error = f"{type(exc).__name__}: {exc}"
                result = {"diff": "", "reason": f"engine_error: {engine_error}", "sites": [], "file_issues": [],
                          "summary": {"matched": 0, "changed": 0, "abstained": 0}}
        patch = result["diff"]
        verification, retries = self._verify(repo, patch)
        success = verification["status"] == "success"
        # An abstained site or an unanalysed file that could hide one still needs a human (DOCS/ENGINE.md, "partial").
        # Protocol section 5 (0.13.0) excuses only a declared abstention on a site labelled as a person's decision.
        labelled_files = {f for f, _ in repo.human_decisions}
        excused = excused_abstentions(result["sites"], repo.human_decisions,
                                      {f for f in labelled_files if self._lines_moved(rule, repo, f)})
        unresolved = result["summary"]["abstained"] - len(excused) + sum(bool(i.get("blocks_pass", True)) for i in result["file_issues"])
        return {
            "repo_id": repo.repo_id, "partition": repo.manifest["partition"], "commit_sha": repo.manifest["commit_sha"],
            "engine_error": engine_error, "engine_reason": result["reason"], "sites_summary": result["summary"], "sites": result["sites"],
            "file_issues": result["file_issues"], "patch": patch, "patch_sha256": patch_sha256(patch),
            "verification": verification, "infrastructure_retries": retries,
            "verification_success": success,
            "human_decisions": {"labelled": [f"{f}:{n}" for f, n in repo.human_decisions],
                                "flagged": sorted({f"{s['file']}:{s['line']}" for s in excused}),
                                "excused_abstentions": len(excused)},
            "verified_success": success and engine_error is None and unresolved == 0,
            "source_snippets": source_snippets(Path(repo.tree), verification["stages"]),
        }

    @staticmethod
    def _lines_moved(rule: dict, repo: DevelopmentRepo, file: str) -> bool:
        source = _read(Path(repo.tree) / file)
        try:
            return lines_moved(source, transform_source(source, load_rule(copy.deepcopy(rule)), file)[0])
        except Exception:  # the crash itself is recorded by the application step; nothing is excused
            return True

    def _verify(self, repo: DevelopmentRepo, patch: str, environment: str = "target") -> tuple:
        for retry in range(self.config.max_infrastructure_retries + 1):
            started = _now()
            try:
                record = self.verify(repo.method_manifest, patch, environment=environment)
            except HeldOutAccessError:
                raise
            except Exception as exc:  # a broken harness is infrastructure, never a method failure
                record = {"schema": VERIFICATION_SCHEMA, "repo_id": repo.repo_id,
                          "commit_sha": repo.manifest["commit_sha"], "environment": environment,
                          "patch_sha256": patch_sha256(patch), "status": "infrastructure_error", "stages": [],
                          "installed": {}, "image": None, "platform": None, "started_at": started, "duration_s": None,
                          "error": f"{type(exc).__name__}: {exc}"}
            self._check_verification(repo, patch, environment, record)
            if record["status"] != "infrastructure_error":
                break
        return record, retry

    @staticmethod
    def _check_verification(repo: DevelopmentRepo, patch: str, environment: str, record: dict) -> None:
        expected = {"schema": VERIFICATION_SCHEMA, "repo_id": repo.repo_id, "environment": environment,
                    "commit_sha": repo.manifest["commit_sha"], "patch_sha256": patch_sha256(patch)}
        if not isinstance(record, dict):
            raise RepairError(f"the verifier returned {type(record).__name__} for {repo.repo_id!r}, not a record")
        wrong = [k for k, v in expected.items() if k not in record or record[k] != v]
        if record.get("status") not in VERIFICATION_STATUSES:
            wrong.append("status")
        if not isinstance(record.get("stages"), list):
            wrong.append("stages")
        if wrong:
            raise RepairError(f"verification record for {repo.repo_id!r} does not describe this request: {wrong}")
        if environment == "target" and record["status"] == "success":
            tests = next((s for s in record["stages"] if s.get("name") == "tests"), {})
            if (tests.get("detail") or {}).get("baseline") != "compared":
                raise RepairError(f"successful verification of {repo.repo_id!r} was not compared with the old-version baseline")

    def _check_trees(self) -> None:
        for repo in self.repos:
            if tree_sha256(repo.tree) != self._trees[repo.repo_id]:
                raise RepairError(f"development tree of {repo.repo_id!r} changed during the run")

    # -- feedback -----------------------------------------------------------

    def _feedback(self, candidate: dict) -> dict:
        """Describe the latest proposal, plus the best earlier rule when the latest is not the best.

        If no earlier rule is eligible, an invalid proposal still gets the latest
        valid rule, because each prompt is self-contained.
        """
        reference = select_candidate(self.candidates)
        if reference is None and candidate["disposition"] == "invalid":
            reference = next((c for c in reversed(self.candidates) if c["evaluation"]), None)
        if reference is candidate:
            reference = None
        regression = None
        if reference and candidate["evaluation"]:
            before, after = _successes(reference), _successes(candidate)
            regression = {"compared_with_proposal": reference["proposal_index"],
                          "newly_failing": sorted(before - after), "newly_passing": sorted(after - before)}
        built = build_feedback(candidate, reference=reference, regression=regression, limits=self.config.limits)
        return {**built, "reference_rule_sha256": reference["rule_sha256"] if reference else None}

    # -- result -------------------------------------------------------------

    def _prefix(self, budget: int, stop_reason: str) -> dict:
        """The trajectory as it would have ended under a smaller cap."""
        used = [c for c in self.candidates if c["proposal_index"] <= budget]
        evaluated = all(c["evaluation"] is None or c["evaluation"]["complete"] for c in used)
        complete = evaluated and (len(used) == budget or stop_reason in COMPLETE_STOPS)
        selected = select_candidate(used) if complete else None
        requests = [c["proposal"] for c in used]
        if len(used) < budget:
            requests += self.unconsumed_requests
        return {
            "budget": budget,
            "complete": complete,
            "proposals_used": len(used),
            "requests": sum(len(p["attempts"]) for p in requests),
            "api_requests": sum(max(len(p["attempts"]), p.get("api_requests") or 0) for p in requests),
            "usage": strict_totals(p["usage"] for p in requests),
            "status": "incomplete" if not complete else "rule_selected" if selected else "failed_rule",
            "selected_proposal_index": selected["proposal_index"] if selected else None,
            "selected_rule_sha256": selected["rule_sha256"] if selected else None,
            "verified_successes": None if not complete else len(_successes(selected)) if selected else 0,
            "successful_repo_ids": sorted(_successes(selected)) if selected else [],
            "excused_abstentions": selected["evaluation"]["totals"]["excused_abstentions"] if selected else 0,
            "required_fixtures": "pass" if selected else "not_run",
        }

    def _record(self, started: str, stop_reason: str, detail: Optional[str]) -> dict:
        prefixes = {str(b): self._prefix(b, stop_reason) for b in SWEEP_BUDGETS if b <= self.config.max_proposals}
        final = prefixes[str(self.config.max_proposals)]
        selected = next((c for c in self.candidates if c["proposal_index"] == final["selected_proposal_index"]), None)
        initial = self._initial_artifact() if self.candidates else None
        used = [c["proposal"] for c in self.candidates] + self.unconsumed_requests
        return {
            "schema": TRAJECTORY_SCHEMA, "run_id": self.run_id, "started_at": started, "finished_at": _now(),
            "migration_id": self.packet.migration_id, "partition": "development", "replicate": self.replicate,
            "evidence_packet": self.packet.manifest(),
            "config": {**asdict(self.config), "budgets": list(SWEEP_BUDGETS), "selection_order": list(SELECTION_ORDER)},
            "generation": {"model_requested": getattr(self.client, "model_requested", None),
                           "generation_config": getattr(self.client, "generation_config", None), **template_hashes(self.packet.rule_schema_version)},
            "model_versions": sorted({p["model_version"] for p in used if p["model_version"]}),
            "engine_version": ENGINE_VERSION,
            "response_sources": sorted({p["source"] for p in used}), "verifier": self.verifier_label,
            "development_set": [{"repo_id": r.repo_id, "family_id": r.manifest["family_id"],
                                 "commit_sha": r.manifest["commit_sha"], "tree_sha256": self._trees[r.repo_id],
                                 "human_decisions": [f"{f}:{n}" for f, n in r.human_decisions],
                                 "manifest_sha256": sha256_text(json.dumps(r.method_manifest, sort_keys=True))}
                                for r in self.repos],
            "safety_fixtures": [asdict(f) for f in self.fixtures],
            "baselines": self.baselines,
            "terminal_status": final["status"], "stop_reason": stop_reason, "stop_detail": detail,
            "initial_proposal": initial,
            "selected": None if selected is None else {
                "arm": "D", "budget": self.config.max_proposals, "proposal_index": selected["proposal_index"],
                "rule_sha256": selected["rule_sha256"], "rule": selected["proposal"]["rule"]},
            "prefixes": prefixes, "candidates": self.candidates, "unconsumed_requests": self.unconsumed_requests,
            "transitions": self.transitions,
        }


def _successes(candidate: dict) -> set:
    return {r["repo_id"] for r in candidate["evaluation"]["repositories"] if r["verified_success"]}
