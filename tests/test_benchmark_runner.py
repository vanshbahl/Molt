import json
import subprocess
from types import SimpleNamespace

import pytest
from benchmark_support import (
    FIXED, GOOD_PATCH, SOURCE, FakeArm, after_baseline, fake_verify, manifest, verification, write_dataset,
    write_recipe, write_tree,
)

from molt.baselines.base import ArmFailed, ArmPaused, ArmResult, make_patch
from molt.benchmark.dataset import DatasetError, freeze_dataset, load_frozen
from molt.benchmark.freeze import CONFIG_KEYS, FILE_ROLES, freeze_method, method_freeze_issues
from molt.benchmark.records import RecordError, read_jsonl, run_record_issues, sha256_json
from molt.benchmark.runner import BaselineError, BenchmarkRunner, FreezeError, PartitionError, RunPaused, checkout_from, plan

USAGE = {"calls": 3, "prompt_tokens": 10, "cached_prompt_tokens": 0, "output_tokens": 4, "thinking_tokens": 1}


def paid(patch=GOOD_PATCH, cost=0.25, **kw):
    return ArmResult(patch=patch, usage=dict(USAGE), cost_usd=cost, cost_basis="synthetic price", **kw)


def runner(tmp_path, arm=None, manifests=None, verify=fake_verify, letter="A", replicates=1, **kw):
    return BenchmarkRunner(
        arms={letter: arm or FakeArm()}, replicates={letter: replicates}, partition="development", seed=7, verify=after_baseline(verify),
        checkout=write_tree, out_dir=tmp_path / "out", manifests=manifests or [manifest()], now=lambda: "2000-01-01T00:00:00+00:00", **kw)


def records(tmp_path):
    return read_jsonl(tmp_path / "out" / "runs.jsonl")


def events(tmp_path):
    return [e["event"] for e in read_jsonl(tmp_path / "out" / "attempts.jsonl")]


# -- plan and outcomes -----------------------------------------------------


def test_plan_is_seeded_and_complete():
    ms = [manifest(f"synthetic-r{i}") for i in range(4)]
    a = plan(ms, ["A", "E"], {"A": 2, "E": 1}, 7)
    assert len(a) == 12 and a == plan(list(reversed(ms)), ["E", "A"], {"A": 2, "E": 1}, 7)
    assert [x.run_id for x in a] != [x.run_id for x in plan(ms, ["A", "E"], {"A": 2, "E": 1}, 8)]
    with pytest.raises(ValueError, match="duplicate"):
        plan([ms[0], ms[0]], ["A"], {"A": 1}, 7)


def test_success_is_recorded_with_its_patch(tmp_path):
    status = runner(tmp_path, FakeArm(paid(artifacts={"log.txt": "hello"}))).run()
    assert status == {"assigned": 1, "finished": 1, "pending": [], "complete": True, "terminal_statuses": {"success": 1}}
    rec = records(tmp_path)[0]
    assert run_record_issues(rec) == []
    assert (tmp_path / "out" / rec["patch_path"]).read_text() == GOOD_PATCH
    assert rec["usage"] == USAGE and rec["cost_usd"] == 0.25 and rec["infrastructure_retries"] == 0
    assert rec["provenance"]["attempt_errors"] == []
    (artifact,) = rec["provenance"]["artifacts"]
    assert (tmp_path / "out" / artifact).read_text() == "hello"


@pytest.mark.parametrize("result, verified, expected", [
    (ArmResult(patch=""), None, "abstained"),
    (ArmResult(terminal_status="invalid_rule"), None, "invalid_rule"),
    (ArmResult(terminal_status="not_available"), None, "not_available"),
    (ArmResult(patch=GOOD_PATCH, terminal_status="timeout"), None, "timeout"),
    (ArmResult(patch=GOOD_PATCH), "test_failure", "verification_failed"),
    (ArmResult(patch=GOOD_PATCH), "install_failure", "verification_failed"),
    (ArmResult(patch=GOOD_PATCH), "policy_violation", "forbidden_edit"),
    (ArmResult(patch=GOOD_PATCH), "timeout", "timeout"),
    (ArmResult(patch=GOOD_PATCH, terminal_status="budget_exhausted", verify_anyway=True), "success", "success"),
    (ArmResult(patch=GOOD_PATCH, terminal_status="budget_exhausted", verify_anyway=True), "test_failure", "budget_exhausted"),
])
def test_terminal_statuses(tmp_path, result, verified, expected):
    calls = []

    def verify(m, patch, environment):
        calls.append(patch)
        return verification(m["repo_id"], verified)

    runner(tmp_path, FakeArm(result), verify=verify).run()
    rec = records(tmp_path)[0]
    assert rec["terminal_status"] == expected and run_record_issues(rec) == []
    assert len(calls) == (verified is not None)
    assert (rec["verification"] is None) == (verified is None)


# -- the old-version baseline ----------------------------------------------


class PlainSource:
    """The one-file synthetic repository as a git checkout without a pinned commit."""

    def checkout(self, manifest, dest):
        write_tree(None, dest)
        for args in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false", "commit", "-qm", "x"]):
            subprocess.run(["git", *args], cwd=dest, check=True, capture_output=True)


def harness(target_summary, **kw):
    """The real verifier with scripted command output: 10 tests pass on the old version."""
    from molt.verification.environment import ExecResult, FakeBackend
    from molt.verification.runner import SYNTAX_SCRIPT, VERSION_SCRIPT, Verifier

    def handler(argv, session, stdin):
        pins = dict(r.split("==") for r in session.backend.specs[-1].requirements)
        if argv[-1] == VERSION_SCRIPT:
            out = json.dumps({"python": "3.9.1", "machine": "x", "duplicates": {}, "shadowed": [], "installed": pins})
        elif argv[-1] == SYNTAX_SCRIPT:
            out = json.dumps({"checked": 1, "errors": []})
        elif "pytest" in argv:
            out = f"collected 10 items\n==== {'10 passed' if pins['synthetic-lib'] == '1.0' else target_summary} in 0.1s ====\n"
        else:
            out = ""
        return ExecResult(tuple(argv), 0, out, "", 0.01)

    return Verifier(FakeBackend(handler), PlainSource(), **kw)


@pytest.mark.parametrize("summary, expected, status", [
    ("10 passed", "success", "success"), ("1 passed, 9 skipped", "verification_failed", "collection_changed")])
def test_tests_that_newly_skip_are_not_a_success(tmp_path, summary, expected, status):
    build = runner(tmp_path)
    build.verify = harness(summary)
    build.run()
    rec = records(tmp_path)[0]
    assert (rec["terminal_status"], rec["verification"]["status"]) == (expected, status)
    (baseline,) = read_jsonl(tmp_path / "out" / "baselines.jsonl")
    assert baseline["record"]["environment"] == "old" and rec["provenance"]["baseline_sha256"] == sha256_json(baseline["record"])


def recording(tmp_path, old_status="success", **kw):
    log = []

    def verify(m, patch, environment):
        log.append((m["repo_id"], environment, patch == ""))
        return verification(m["repo_id"], old_status, "old") if environment == "old" else fake_verify(m, patch, environment)

    arm = FakeArm()
    build = runner(tmp_path, arm, [manifest(f"synthetic-r{i}") for i in range(2)], replicates=2, **kw)
    build.verify = verify
    return build, arm, log


def test_each_repository_gets_one_baseline_before_any_arm(tmp_path):
    build, _, log = recording(tmp_path)
    build.run()
    assert sorted(log[:2]) == [("synthetic-r0", "old", True), ("synthetic-r1", "old", True)]
    assert [env for _, env, _ in log[2:]] == ["target"] * 4
    build.run()
    assert len(log) == 6  # nothing is pending, so nothing is repeated


@pytest.mark.parametrize("status", ["test_failure", "infrastructure_error"])
def test_a_failed_baseline_stops_the_run_before_any_spending(tmp_path, status):
    build, arm, _ = recording(tmp_path, status)
    with pytest.raises(BaselineError, match=status):
        build.run()
    assert arm.calls == [] and records(tmp_path) == [] and events(tmp_path) == []


def test_a_success_without_a_baseline_comparison_is_rejected(tmp_path):
    def verify(m, patch, environment):
        record = fake_verify(m, patch, environment)
        next(s for s in record["stages"] if s["name"] == "tests")["detail"]["baseline"] = "absent"
        return record

    runner(tmp_path, verify=verify).run()
    rec = records(tmp_path)[0]
    assert rec["terminal_status"] == "infrastructure_error" and "not compared" in rec["provenance"]["attempt_errors"][0]


# -- isolation -------------------------------------------------------------


def test_arms_see_a_clean_tree_and_never_the_final_probe(tmp_path):
    seen = []

    def verify(m, patch, environment):
        seen.append(m["probe_command"])
        return fake_verify(m, patch, environment)

    class Tester(FakeArm):
        def run(self, manifest, repo, *, replicate, run_tests):
            (repo / "app" / "mod.py").write_text(FIXED)
            assert run_tests(GOOD_PATCH)["status"] == "success"
            return super().run(manifest, repo, replicate=replicate, run_tests=run_tests)

    arm = Tester()
    runner(tmp_path, arm, [manifest(probe_command=["python", "secret_probe.py"])], verify=verify, replicates=2).run()
    assert seen == [None, ["python", "secret_probe.py"]] * 2
    assert all(c["manifest"]["probe_command"] is None and c["manifest"]["notes"] is None for c in arm.calls)
    assert arm.calls[1]["files"] == ["mod.py", "test_app.py"]


def test_checkout_from_the_harness_source_drops_history(tmp_path):
    from molt.benchmark.records import verification_issues
    from molt.verification import FakeBackend, GitSource, Verifier

    upstream = tmp_path / "clones" / "synthetic-r1"
    write_tree(None, upstream)

    def git(*args):
        cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false", *args]
        return subprocess.run(cmd, cwd=upstream, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "pinned")
    pinned = git("rev-parse", "HEAD")
    (upstream / "app" / "mod.py").write_text(FIXED)
    git("commit", "-qam", "later upstream fix")
    source = GitSource(tmp_path / "clones")
    dest = tmp_path / "tree"
    checkout_from(source)(manifest(commit_sha=pinned), dest)
    assert (dest / "app" / "mod.py").read_text() == SOURCE and not (dest / ".git").exists()
    # A real harness record passes this package's checks.
    record = Verifier(FakeBackend(lambda *a, **k: None), GitSource(tmp_path / "none")).verify(manifest(), "")
    assert record["status"] == "infrastructure_error"
    assert verification_issues(record, repo_id="synthetic-r1", commit_sha="a" * 40) == []


# -- infrastructure retries, crashes and resume ----------------------------


def test_verifier_outage_is_retried_with_the_same_patch(tmp_path):
    outcomes = iter(["infrastructure_error", "infrastructure_error", "success"])
    arm = FakeArm(paid())
    runner(tmp_path, arm, verify=lambda m, p, e: verification(m["repo_id"], next(outcomes))).run()
    rec = records(tmp_path)[0]
    assert rec["terminal_status"] == "success" and rec["infrastructure_retries"] == 2
    assert len(arm.calls) == 1 and rec["usage"] == USAGE and rec["cost_usd"] == 0.25


def test_retries_stop_at_two(tmp_path):
    arm = FakeArm(paid())
    runner(tmp_path, arm, verify=lambda m, p, e: verification(m["repo_id"], "infrastructure_error")).run()
    rec = records(tmp_path)[0]
    assert rec["terminal_status"] == "infrastructure_error" and rec["infrastructure_retries"] == 2
    assert events(tmp_path).count("started") == 3 and rec["cost_usd"] == 0.25 and rec["patch_path"]


def ticking(monkeypatch):
    """A clock that moves only when a test moves it."""
    now = [0.0]
    monkeypatch.setattr("molt.benchmark.runner.time", SimpleNamespace(perf_counter=lambda: now[0]))
    return now


def test_verifier_time_of_failed_attempts_is_kept(tmp_path, monkeypatch):
    now, outcomes = ticking(monkeypatch), iter(["infrastructure_error", None, "success"])

    def verify(m, patch, environment):
        now[0] += 0.25
        status = next(outcomes)
        if status is None:
            raise RuntimeError("daemon died")
        return verification(m["repo_id"], status)

    runner(tmp_path, FakeArm(paid()), verify=verify).run()
    rec = records(tmp_path)[0]
    assert rec["terminal_status"] == "success" and rec["infrastructure_retries"] == 2 and rec["runtime_s"]["verification"] == 0.75


def test_test_runs_of_a_failed_generation_count_as_verifier_time(tmp_path, monkeypatch):
    now = ticking(monkeypatch)

    class Flaky(FakeArm):
        def run(self, manifest, repo, *, replicate, run_tests):
            run_tests("")
            return super().run(manifest, repo, replicate=replicate, run_tests=run_tests)

    def verify(m, patch, environment):
        now[0] += 1
        return fake_verify(m, patch, environment)

    runner(tmp_path, Flaky(ArmFailed("down", dict(USAGE), 0.5), ArmResult()), verify=verify).run()
    rec = records(tmp_path)[0]
    # The second attempt's own test run is reported by the arm itself, not here.
    assert rec["terminal_status"] == "abstained" and rec["verification"] is None and rec["runtime_s"]["verification"] == 1


def test_verifier_time_of_an_interrupted_attempt_is_unknown(tmp_path):
    with pytest.raises(KeyboardInterrupt):
        runner(tmp_path, FakeArm(paid()), verify=lambda *a: (_ for _ in ()).throw(KeyboardInterrupt())).run()
    runner(tmp_path, FakeArm(paid())).run()
    assert records(tmp_path)[0]["runtime_s"]["verification"] is None


def test_the_cost_basis_survives_when_every_attempt_fails(tmp_path):
    from molt.reporting.aggregate import cost_label

    failed = ArmFailed("service down", dict(USAGE), 0.0, "operator_assertion: free tier")
    runner(tmp_path, FakeArm(failed, uses_model=True)).run()
    rec = records(tmp_path)[0]
    assert rec["terminal_status"] == "infrastructure_error" and rec["cost_usd"] == 0.0
    assert cost_label(rec["cost_basis"], rec["cost_usd"]) == "operator assertion"


def test_failed_generation_attempts_are_charged(tmp_path):
    arm = FakeArm(ArmFailed("service down", dict(USAGE), 0.5), paid(), uses_model=True)
    runner(tmp_path, arm).run()
    rec = records(tmp_path)[0]
    assert rec["terminal_status"] == "success" and rec["infrastructure_retries"] == 1
    assert rec["cost_usd"] == 0.75 and rec["usage"]["calls"] == 6
    assert "includes failed attempts" in rec["cost_basis"] and rec["provenance"]["attempt_errors"] == ["service down"]


def test_unknown_usage_of_a_crashed_model_attempt_stays_unknown(tmp_path):
    runner(tmp_path, FakeArm(RuntimeError("boom"), paid(), uses_model=True)).run()
    rec = records(tmp_path)[0]
    assert rec["terminal_status"] == "success" and rec["usage"] is None and rec["cost_usd"] is None
    assert "unavailable" in rec["cost_basis"]
    runner(tmp_path / "b", FakeArm(RuntimeError("boom"), ArmResult(patch=GOOD_PATCH))).run()
    assert records(tmp_path / "b")[0]["cost_usd"] == 0.0


@pytest.mark.parametrize("record", [
    None, {"status": "success"}, verification("other-repo"), verification(stages={"tests": "not_run"}), verification(commit_sha="b" * 40),
])
def test_unusable_verification_records_are_never_a_pass(tmp_path, record):
    runner(tmp_path, verify=lambda m, p, e: record).run()
    assert records(tmp_path)[0]["terminal_status"] == "infrastructure_error"


def test_success_requires_the_declared_probe(tmp_path):
    runner(tmp_path, manifests=[manifest(probe_command=["p"])], verify=lambda m, p, e: verification(m["repo_id"])).run()
    assert records(tmp_path)[0]["terminal_status"] == "infrastructure_error"


def test_resume_skips_finished_runs_and_reuses_a_generated_patch(tmp_path):
    ms = [manifest(f"synthetic-r{i}") for i in range(3)]
    arm = FakeArm(paid())
    assert len(runner(tmp_path, arm, ms).run(limit=1)["pending"]) == 2

    def die(m, p, e):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        runner(tmp_path, arm, ms, verify=die).run(limit=1)
    assert len(arm.calls) == 2 and len(records(tmp_path)) == 1
    before = (tmp_path / "out" / "runs.jsonl").read_bytes()
    with open(tmp_path / "out" / "attempts.jsonl", "ab") as fh:
        fh.write(b'{"event": "sta')  # the crash also tore the log
    assert runner(tmp_path, arm, ms).run()["complete"]
    assert len(arm.calls) == 3  # the interrupted run was not generated again
    assert (tmp_path / "out" / "runs.jsonl").read_bytes().startswith(before)
    second = records(tmp_path)[1]
    assert second["infrastructure_retries"] == 1 and second["cost_usd"] == 0.25
    assert "interrupted" in second["provenance"]["attempt_errors"][0]


def test_crashing_every_time_still_ends_in_a_record(tmp_path):
    arm = FakeArm(KeyboardInterrupt(), uses_model=True)
    for _ in range(3):
        with pytest.raises(KeyboardInterrupt):
            runner(tmp_path, arm).run()
    assert runner(tmp_path, arm).run()["terminal_statuses"] == {"infrastructure_error": 1}
    assert len(arm.calls) == 3 and records(tmp_path)[0]["usage"] is None


def test_a_closed_gate_pauses_without_using_a_retry(tmp_path):
    arm = FakeArm(ArmPaused("quota", dict(USAGE), 0.1), ArmPaused("quota", dict(USAGE), 0.1),
                  ArmPaused("quota", dict(USAGE), 0.1), paid(), uses_model=True)
    for _ in range(3):
        with pytest.raises(RunPaused, match="quota"):
            runner(tmp_path, arm).run()
    runner(tmp_path, arm).run()
    rec = records(tmp_path)[0]
    assert rec["terminal_status"] == "success" and rec["infrastructure_retries"] == 0
    assert rec["provenance"]["pauses"] == 3 and rec["cost_usd"] == pytest.approx(0.55) and rec["usage"]["calls"] == 12


def test_every_stopped_attempt_keeps_its_transcript(tmp_path):
    said = lambda text: {"transcript.json": text}
    arm = FakeArm(ArmPaused("quota", dict(USAGE), 0.1, None, said("first")), ArmFailed("down", dict(USAGE), 0.1, None, said("second")),
                  ArmPaused("quota", dict(USAGE), 0.1, None, said("third")), paid(), uses_model=True)
    for _ in range(2):
        with pytest.raises(RunPaused):
            runner(tmp_path, arm).run()
    assert runner(tmp_path, arm).run()["complete"]
    kept = sorted((tmp_path / "out" / "artifacts").glob("*.stopped-*"))
    assert [p.read_text() for p in kept] == ["first", "second", "third"]
    logged = [e["artifacts"] for e in read_jsonl(tmp_path / "out" / "attempts.jsonl") if e["event"] in ("paused", "infrastructure_error")]
    assert [list(a) for a in logged] == [[f"artifacts/{p.name}"] for p in kept]


def test_a_tampered_patch_file_is_not_verified(tmp_path):
    ms = [manifest()]
    with pytest.raises(KeyboardInterrupt):
        runner(tmp_path, FakeArm(paid()), ms, verify=lambda *a: (_ for _ in ()).throw(KeyboardInterrupt())).run()
    next((tmp_path / "out" / "patches").iterdir()).write_text(make_patch({}, {"app/x.py": b"x\n"}))
    runner(tmp_path, FakeArm(paid()), ms).run()
    rec = records(tmp_path)[0]
    assert rec["terminal_status"] == "infrastructure_error" and "recorded hash" in rec["provenance"]["attempt_errors"][-1]


def test_output_directory_is_bound_to_one_plan(tmp_path):
    runner(tmp_path).run()
    with pytest.raises(FreezeError, match="different plan"):
        runner(tmp_path, FakeArm(name="changed")).run()
    with open(tmp_path / "out" / "runs.jsonl", "a") as fh:
        fh.write(json.dumps({**records(tmp_path)[0], "run_id": "stranger"}) + "\n")
    with pytest.raises(RecordError, match="not in the plan"):
        runner(tmp_path).run()


# -- partition and freeze guards -------------------------------------------


def test_development_runs_refuse_held_out_manifests(tmp_path):
    with pytest.raises(PartitionError):
        runner(tmp_path, manifests=[manifest(partition="held_out")])
    with pytest.raises(PartitionError):
        BenchmarkRunner(arms={"A": FakeArm()}, replicates={"A": 1}, partition="test", seed=1, verify=fake_verify,
                        checkout=write_tree, out_dir=tmp_path, manifests=[manifest()])


@pytest.fixture
def frozen(tmp_path):
    """A frozen synthetic dataset and method in a small stand-in repository."""
    root = tmp_path / "root"
    (root / "src" / "molt" / "reporting").mkdir(parents=True)
    for name in ("src/molt/engine.py", "src/molt/reporting/html.py", "protocol.md", "patterns.json"):
        (root / name).write_text("synthetic\n")
    write_recipe(root)
    data = write_dataset(root / "data", families=9)
    freeze_dataset(data, protocol_path=root / "protocol.md", created_at="2000-01-01")
    arm = FakeArm(name="frozen")
    settings = dict(repo_root=root, dataset_dir=data, protocol_path=root / "protocol.md", arms={"E": arm}, replicates={"E": 1}, run_seed=7)
    build = dict(settings, engine_commit="c" * 40, files={"regex_patterns": ["patterns.json"]},
                 omissions={r: "not used by this synthetic test" for r in FILE_ROLES if r != "regex_patterns"},
                 config={k: "synthetic" for k in CONFIG_KEYS}, created_at="2000-01-01")
    freeze_method(root / "method.json", **build)
    return root, settings, build


def held_out(tmp_path, frozen, arm=None, **changes):
    root, settings, _ = frozen
    kw = dict(arms={"E": arm or settings["arms"]["E"]}, replicates={"E": 1}, partition="held_out", seed=7, verify=fake_verify,
              checkout=write_tree, out_dir=tmp_path / "out", dataset_dir=settings["dataset_dir"], method_freeze=root / "method.json",
              repo_root=root, protocol_path=root / "protocol.md")
    return BenchmarkRunner(**{**kw, **changes})


def test_held_out_runs_need_both_freezes(tmp_path, frozen):
    with pytest.raises(FreezeError, match="method_freeze"):
        held_out(tmp_path, frozen, method_freeze=None)
    with pytest.raises(FreezeError, match="does not exist"):
        held_out(tmp_path, frozen, method_freeze=tmp_path / "none.json")
    with pytest.raises(FreezeError, match="not frozen"):
        held_out(tmp_path, frozen, dataset_dir=tmp_path)
    with pytest.raises(PartitionError, match="do not pass manifests"):
        held_out(tmp_path, frozen, manifests=[manifest()])


def test_held_out_run_covers_exactly_the_frozen_repositories(tmp_path, frozen):
    status = held_out(tmp_path, frozen).run()
    _, manifests = load_frozen(frozen[1]["dataset_dir"])
    expected = {m["repo_id"] for m in manifests if m["partition"] == "held_out"}
    recs = records(tmp_path)
    assert status["complete"] and len(expected) == 6 and {r["repo_id"] for r in recs} == expected
    assert {r["partition"] for r in recs} == {"held_out"}
    header = json.loads((tmp_path / "out" / "run_header.json").read_text())
    assert header["dataset_freeze_sha256"] and header["method_freeze_sha256"]


@pytest.mark.parametrize("change, message", [
    (lambda root: (root / "src/molt/engine.py").write_text("edited\n"), "source changed"),
    (lambda root: (root / "src/molt/new.py").write_text("x\n"), "source changed"),
    (lambda root: (root / "containers/Dockerfile").write_text("edited\n"), "source changed"),
    (lambda root: (root / "containers/run_setup.py").unlink(), "source changed"),
    (lambda root: (root / "patterns.json").write_text("edited\n"), "patterns.json changed"),
    (lambda root: (root / "patterns.json").unlink(), "patterns.json is missing"),
    (lambda root: (root / "protocol.md").write_text("edited\n"), "protocol"),
    (lambda root: (root / "data/candidates.jsonl").write_text(""), "candidates.jsonl changed"),
    (lambda root: (root / "method.json").write_text((root / "method.json").read_text().replace("cccc", "dddd")), "modified after"),
])
def test_changes_after_the_freeze_stop_held_out_runs(tmp_path, frozen, change, message):
    active = held_out(tmp_path, frozen)
    assert active.run(limit=1)["finished"] == 1
    change(frozen[0])
    with pytest.raises(FreezeError, match=message):  # a runner that was already open
        active.run()
    with pytest.raises((FreezeError, DatasetError), match=message):  # and a restart
        held_out(tmp_path, frozen)
    assert len(records(tmp_path)) == 1


def test_a_held_out_baseline_must_repeat_the_admission_record(tmp_path, frozen):
    def drifted(m, patch, environment):
        record = fake_verify(m, patch, environment)
        return {**record, "installed": {**record["installed"], "helper": "9"}}

    arm = FakeArm(name="frozen")
    with pytest.raises(FreezeError, match="differs from the admission record in .'installed'"):
        held_out(tmp_path, frozen, arm, verify=drifted).run()
    assert arm.calls == []


def test_held_out_runs_use_the_frozen_probe_files(tmp_path):
    """With the real verifier: the archive it copies in must be the frozen directory's."""
    data, verify = tmp_path / "root" / "data", harness("10 passed", probe_dir=tmp_path / "root" / "data" / "probes")
    (data / "probes").mkdir(parents=True)
    (data / "probes" / "check.py").write_text("strict")
    command = ["python", "/probe/check.py"]
    old = verify(manifest(probe_command=command), "", "old")
    assert old["status"] == "success"

    def edit(record):
        record["manifest"]["probe_command"] = command
        record["evidence"]["old_baseline"] = [{**old, "repo_id": record["repo_id"]}] * 3
        return record

    root = tmp_path / "root"
    (root / "protocol.md").write_text("synthetic\n")
    write_recipe(root)
    write_dataset(data, edit=edit)
    freeze_dataset(data, protocol_path=root / "protocol.md", created_at="2000-01-01")
    arm = FakeArm(name="frozen")
    settings = dict(repo_root=root, dataset_dir=data, protocol_path=root / "protocol.md")
    freeze_method(root / "method.json", **settings, arms={"E": arm}, replicates={"E": 1}, run_seed=7, engine_commit="c" * 40, files={},
                  omissions={r: "synthetic" for r in FILE_ROLES}, config={k: "synthetic" for k in CONFIG_KEYS}, created_at="2000-01-01")
    frozen = (root, dict(settings, arms={"E": arm}), None)
    assert held_out(tmp_path, frozen, verify=verify).run(limit=1)["terminal_statuses"] == {"success": 1}

    weaker = tmp_path / "weaker"
    weaker.mkdir()
    (weaker / "check.py").write_text("pass")
    used = len(arm.calls)
    with pytest.raises(FreezeError, match="frozen probe directory"):
        held_out(tmp_path, frozen, verify=harness("10 passed", probe_dir=weaker)).run(limit=1)
    assert len(arm.calls) == used

    class Swapper(FakeArm):
        def run(self, *args, **kw):
            verify.probe_dir = weaker
            return super().run(*args, **kw)

    with pytest.raises(FreezeError, match="frozen probe directory"):
        held_out(tmp_path, frozen, Swapper(name="frozen"), verify=verify).run(limit=1)
    assert len(records(tmp_path)) == 1 and events(tmp_path)[-1] == "paused"  # no retry was used
    verify.probe_dir = data / "probes"
    held_out(tmp_path, frozen, verify=verify).run(limit=1)
    assert [(r["terminal_status"], r["infrastructure_retries"]) for r in records(tmp_path)] == [("success", 0)] * 2


def test_the_report_renderer_may_change_after_the_freeze(tmp_path, frozen):
    (frozen[0] / "src/molt/reporting/html.py").write_text("edited\n")
    assert held_out(tmp_path, frozen).run()["complete"]


def test_arm_configuration_must_match_the_freeze(tmp_path, frozen):
    root, settings, _ = frozen
    assert method_freeze_issues(root / "method.json", **settings) == []
    with pytest.raises(FreezeError, match="configuration differs"):
        held_out(tmp_path, frozen, FakeArm(name="tuned"))
    with pytest.raises(FreezeError, match="replicate counts"):
        held_out(tmp_path, frozen, replicates={"E": 2})
    with pytest.raises(FreezeError, match="seed"):
        held_out(tmp_path, frozen, seed=8)
    with pytest.raises(FreezeError, match="differ from the frozen arms"):
        held_out(tmp_path, frozen, arms={"E": settings["arms"]["E"], "F": FakeArm()}, replicates={"E": 1, "F": 1})


def test_development_runs_cannot_reach_frozen_held_out_families(tmp_path, frozen):
    data = frozen[1]["dataset_dir"]
    _, manifests = load_frozen(data)
    disguised = {**next(m for m in manifests if m["partition"] == "held_out"), "partition": "development"}
    with pytest.raises(PartitionError):
        runner(tmp_path, manifests=[disguised], dataset_dir=data)
    for change in ({"family_id": "typo"}, {"family_id": "typo", "repo_id": "renamed"}):
        with pytest.raises(PartitionError):  # the commit is held out whatever the labels say
            runner(tmp_path, manifests=[{**disguised, **change}], dataset_dir=data)
    dev = runner(tmp_path, dataset_dir=data, manifests=[m for m in manifests if m["partition"] == "development"])
    assert len(dev.assignments) == 3


def test_method_freeze_refuses_gaps(tmp_path, frozen):
    _, _, build = frozen
    for change, message in [
        ({"omissions": {}}, "initial_rules: give the files"),
        ({"config": {}}, "config.model is not set"),
        ({"engine_commit": ""}, "engine_commit"),
        ({"repo_root": tmp_path}, "container recipe is missing"),
        ({"files": {"regex_patterns": ["none.json"]}}, "does not exist"),
        ({"replicates": {}}, "replicates"),
    ]:
        with pytest.raises(DatasetError, match=message):
            freeze_method(tmp_path / "m2.json", **{**build, **change})
    assert not (tmp_path / "m2.json").exists()
