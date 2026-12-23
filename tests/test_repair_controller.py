"""Repair state machine with synthetic responses, synthetic repositories and a fake verifier.

Nothing here measures repair quality; it checks the controller's rules.
"""

import copy
import hashlib
import json
from pathlib import Path

import pytest

from molt.inference.client import ReplayClient, ReplayError
from molt.inference.evidence import EvidencePacket, HeldOutAccessError
from molt.inference.usage import UsageLedger
from molt.repair import controller as rc
from molt.repair import feedback as feedback_module
from molt.repair.labels import lines_moved, load_human_decisions
from molt.repair.sweep import SweepError, run_sweep

REPO_ROOT = Path(__file__).resolve().parent.parent
RULE = json.loads((REPO_ROOT / "migrations" / "pyjwt-1-to-2" / "rule.json").read_text())
RENAME, MOVE = RULE["operations"][0], RULE["operations"][3]
UNSAFE = {"op": "add_argument", "id": "add-leeway", "target_call": "jwt.decode", "arg_name": "leeway",
          "value": {"type": "int", "value": 0}}
HARMLESS = {**RULE["operations"][2], "description": "touches nothing in these repositories"}

SOURCES = {
    "a": "import jwt\n\n\ndef f(t):\n    try:\n        return t\n    except jwt.ExpiredSignature:\n        return None\n",
    "b": "import jwt\n\n\ndef g(t, s):\n    return jwt.decode(t, s, algorithms=['HS256'], verify_expiration=False)\n",
}
NEEDS = {"a": "+    except jwt.ExpiredSignatureError:", "b": '+    return jwt.decode(t, s, algorithms=[\'HS256\'], options={"verify_exp"'}
SAFE_CALL = rc.SafetyFixture("already-migrated", "import jwt\njwt.decode(t, s, algorithms=['HS256'])\n",
                             partition="development")
PACKET = EvidencePacket("synthetic", "1.0.0", "pyjwt-1-to-2", "synthetic task", "{}")


def rule(*ops):
    return {**{k: v for k, v in RULE.items() if k != "provenance"}, "operations": list(ops)}


def say(value, finish="STOP"):
    text = value if isinstance(value, str) else json.dumps(value)
    return {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": finish}],
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5}}


GOOD, ONLY_A, ONLY_B = rule(RENAME, MOVE), rule(RENAME), rule(MOVE)
MALFORMED, REFUSED = say("{oops"), say("", finish="SAFETY")
TRUNCATED, BAD_OP = say("{", finish="MAX_TOKENS"), say(rule({"op": "exec", "id": "x"}))


def verification(manifest, patch, status, stages=(), environment="target"):
    return {"schema": "molt.verification.v1", "repo_id": manifest["repo_id"], "commit_sha": manifest["commit_sha"],
            "environment": environment, "patch_sha256": hashlib.sha256(patch.encode()).hexdigest() if patch else None,
            "status": status, "stages": list(stages), "installed": {}, "image": None, "platform": None,
            "started_at": "", "duration_s": None}


def stage_record(status="pass", baseline="compared", out=""):
    return {"name": "tests", "status": status, "exit_code": 0 if status == "pass" else 1, "duration_s": None,
            "stdout_tail": out, "stderr_tail": "", "detail": {"baseline": baseline}}


class FakeVerifier:
    """Succeeds when the patch contains the edit the repository needs. ``script`` overrides by call number.

    Old-version baselines succeed and are listed in ``baselines``, not in ``calls``.
    """

    def __init__(self, script=None):
        self.calls, self.script, self.baselines, self.manifests = [], script or {}, [], []

    def __call__(self, manifest, patch, environment="target"):
        self.manifests.append(copy.deepcopy(manifest))
        if environment == "old":
            self.baselines.append((manifest["repo_id"], patch))
            return verification(manifest, patch, "success", [stage_record(baseline="absent")], environment)
        self.calls.append((manifest["repo_id"], patch))
        forced = self.script.get(len(self.calls))
        if isinstance(forced, Exception):
            raise forced
        name = manifest["repo_id"]
        status = forced or ("success" if NEEDS[name] in patch else "test_failure")
        stage = stage_record("pass" if status == "success" else "fail", out="/work/repo/app.py:5: AttributeError")
        return verification(manifest, patch, status, [stage])


def manifest(name, **kw):
    return {"schema": "molt.repo_manifest.v1", "repo_id": name, "migration_id": "pyjwt-1-to-2", "family_id": f"fam-{name}",
            "partition": "development", "commit_sha": "0" * 40, "notes": "synthetic", **kw}


@pytest.fixture
def repos(tmp_path):
    out = []
    for name, source in SOURCES.items():
        tree = tmp_path / "trees" / name
        tree.mkdir(parents=True)
        (tree / "app.py").write_text(source)
        out.append(rc.DevelopmentRepo(manifest(name), tree))
    return out


def controller(repos, responses, *, verify=None, budget=5, fixtures=(SAFE_CALL,), **kw):
    config = kw.pop("config", None) or rc.RepairConfig(max_proposals=budget)
    client = ReplayClient.from_responses([r if "candidates" in r or "error" in r else say(r) for r in responses])
    return rc.RepairController(client=client, packet=PACKET, repos=repos, fixtures=fixtures,
                               verify=verify or FakeVerifier(), verifier_label="fake", config=config, **kw)


def scores(record):
    return {int(b): p["verified_successes"] for b, p in record["prefixes"].items()}


# --- trajectories ----------------------------------------------------------


def test_repair_improves_and_every_candidate_is_checked_on_the_full_set(repos):
    verify = FakeVerifier()
    record = controller(repos, [ONLY_A, GOOD, GOOD], verify=verify).run()
    assert [c[0] for c in verify.calls] == ["a", "b", "a", "b"]  # the repeated rule is not re-verified
    assert record["stop_reason"] == "duplicate_rule_hash" and record["candidates"][2]["duplicate_of"] == 2
    assert scores(record) == {1: 1, 2: 2, 3: 2, 5: 2}
    assert all(p["complete"] for p in record["prefixes"].values())
    assert record["selected"]["proposal_index"] == 2 and record["selected"]["rule"] == GOOD
    assert record["initial_proposal"]["rule"] == ONLY_A  # Arm C keeps the unrepaired rule
    first, second, _ = record["candidates"]
    assert first["parent_rule_sha256"] is None and second["parent_rule_sha256"] == first["rule_sha256"]
    json.dumps(record)


def test_malformed_refused_truncated_and_invalid_outputs_exhaust_the_budget(repos):
    c = controller(repos, [MALFORMED, REFUSED, TRUNCATED, BAD_OP, say(rule(RENAME, RENAME)), GOOD])
    record = c.run()
    assert [x["proposal"]["outcome"] for x in record["candidates"]] == [
        "malformed_json", "refused", "truncated", "schema_invalid", "semantic_invalid"]
    assert record["stop_reason"] == "budget_reached" and record["terminal_status"] == "failed_rule"
    assert record["selected"] is None and scores(record) == {1: 0, 2: 0, 3: 0, 5: 0}
    assert c.verify.calls == [] and record["prefixes"]["5"]["proposals_used"] == 5
    assert {p["required_fixtures"] for p in record["prefixes"].values()} == {"not_run"}


def test_invalid_initial_stays_a_failed_rule_for_arm_c(repos, tmp_path):
    record = controller(repos, [MALFORMED, GOOD], budget=2, out_dir=tmp_path / "out").run()
    assert record["terminal_status"] == "rule_selected"
    assert record["initial_proposal"]["status"] == "failed_rule" and record["initial_proposal"]["rule"] is None
    assert record["initial_proposal"]["response_text"] == "{oops"
    [out] = (tmp_path / "out").iterdir()
    assert json.loads((out / "initial_proposal.json").read_text()) == record["initial_proposal"]
    assert json.loads((out / "trajectory.json").read_text()) == json.loads(json.dumps(record))
    assert len(list((out / "responses").iterdir())) == 2


@pytest.mark.parametrize("budget", [1, 2, 3, 5])
def test_each_cap_is_enforced(repos, budget):
    distinct = [rule({**HARMLESS, "description": str(i)}) for i in range(6)]
    c = controller(repos, distinct, budget=budget)
    record = c.run()
    assert len(record["candidates"]) == len(c.client.requests) == budget
    assert record["stop_reason"] == "budget_reached"


@pytest.mark.parametrize("budget", [0, 4, 6])
def test_unregistered_caps_are_refused(budget):
    with pytest.raises(ValueError):
        rc.RepairConfig(max_proposals=budget)


def test_smaller_budgets_are_true_prefixes(repos):
    responses = [ONLY_B, ONLY_A, GOOD, rule(HARMLESS), rule(MOVE, HARMLESS)]
    long = controller(repos, responses, budget=5)
    full = long.run()
    for budget in (1, 2, 3):
        short = controller(repos, responses, budget=budget)
        record = short.run()
        assert short.client.requests == long.client.requests[:budget]  # prompts do not reveal the cap
        assert record["prefixes"][str(budget)] == full["prefixes"][str(budget)]


def test_cycle_stops_at_the_first_repeated_hash(repos):
    record = controller(repos, [ONLY_A, ONLY_B, ONLY_A, GOOD]).run()
    assert record["stop_reason"] == "duplicate_rule_hash" and len(record["candidates"]) == 3
    assert record["candidates"][2]["duplicate_of"] == 1
    assert record["prefixes"]["5"] == {**record["prefixes"]["3"], "budget": 5}


def test_regression_keeps_the_best_rule_and_is_reported_to_the_model(repos):
    c = controller(repos, [GOOD, ONLY_A, MALFORMED], budget=3)
    record = c.run()
    assert scores(record) == {1: 2, 2: 2, 3: 2} and record["selected"]["proposal_index"] == 1
    packet = record["candidates"][2]["feedback"]["packet"]
    assert packet["regression"] == {"compared_with_proposal": 1, "newly_failing": ["b"], "newly_passing": []}
    assert packet["reference_rule"] == GOOD and packet["previous_rule"] == ONLY_A
    assert record["candidates"][2]["reference_rule_sha256"] == record["candidates"][0]["rule_sha256"]


def test_invalid_output_after_an_ineligible_rule_still_returns_that_rule(repos):
    record = controller(repos, [rule(UNSAFE), MALFORMED, GOOD], budget=3).run()
    packet = record["candidates"][2]["feedback"]["packet"]
    assert packet["reference"]["eligible"] is False and packet["reference_rule"] == rule(UNSAFE)


def test_optional_unbeatable_stop_is_off_by_default(repos):
    assert rc.RepairConfig().stop_when_unbeatable is False
    record = controller(repos, [GOOD], config=rc.RepairConfig(stop_when_unbeatable=True)).run()
    assert record["stop_reason"] == "unbeatable_candidate" and record["prefixes"]["5"]["complete"]


def test_an_unparsable_file_that_uses_the_library_blocks_success(repos):
    (repos[0].tree / "legacy.py").write_text("import jwt\ntry:\n    pass\nexcept jwt.ExpiredSignature, e:\n    print 'x'\n")
    (repos[1].tree / "unrelated.py").write_text("print 'x'\n")
    record = controller(repos, [GOOD], budget=1).run()
    a, b = record["candidates"][0]["evaluation"]["repositories"]
    assert a["file_issues"] and b["file_issues"] and a["verification_success"] and not a["verified_success"] and b["verified_success"]


def test_trajectories_record_what_generated_them_and_the_sweep_compares_it(repos):
    def run(replicate, model="m-1", temperature=0.0, pin="2.10.1"):
        for r in repos:
            r.manifest["requirements_new"] = [f"PyJWT=={pin}"]
        c = controller(repos, [ONLY_A, GOOD, GOOD], replicate=replicate)
        c.client.model_requested, c.client.generation_config = model, {"temperature": temperature}
        return c.run()

    first = run(1)
    assert first["generation"]["model_requested"] == "m-1" and first["generation"]["generation_config"] == {"temperature": 0.0}
    assert len(first["generation"]["system_prompt_sha256"]) == 64 and first["engine_version"]
    assert run_sweep([first, run(2)])["generation"]["model_requested"] == "m-1"
    for other, field in ((run(2, model="m-2"), "model"), (run(2, temperature=1.0), "model"),
                         (run(2, pin="2.0.0"), "development set")):
        with pytest.raises(SweepError, match=f"differs from .* in: {field}"):
            run_sweep([first, other])


def test_real_trajectories_feed_the_sweep(repos):
    runs = [controller(repos, responses, replicate=i).run() for i, responses in enumerate(
        ([ONLY_A, GOOD, GOOD], [MALFORMED, ONLY_B, GOOD, GOOD]), 1)]
    result = run_sweep(json.loads(json.dumps(runs)))
    assert [r["verified_successes"] for r in result["budgets"]] == [1, 3, 4, 4]
    assert (result["n_dev_runs"], result["threshold"], result["selected_budget"]) == (4, 3, 2)
    assert result["budgets"][0]["replicates_without_safe_rule"] == [2] and result["responses_live"] is False
    unfinished = controller(repos, [GOOD, {"error": "HTTP 503"}], replicate=3).run()
    with pytest.raises(SweepError, match="no complete result"):
        run_sweep([*runs, unfinished])


# --- selection -------------------------------------------------------------


def test_unsafe_rule_is_never_selected_even_with_more_successes(repos):
    verify = FakeVerifier({1: "success", 2: "success"})
    record = controller(repos, [rule(RENAME, MOVE, UNSAFE), ONLY_A], verify=verify, budget=2).run()
    unsafe = record["candidates"][0]
    assert unsafe["evaluation"]["totals"]["verified_successes"] == 2
    assert unsafe["evaluation"]["totals"]["unsafe_edits"] == 1 and not unsafe["eligible"]
    assert record["selected"]["proposal_index"] == 2 and scores(record) == {1: 0, 2: 1}


def test_policy_violation_is_ineligible(repos):
    record = controller(repos, [GOOD], verify=FakeVerifier({1: "policy_violation"}), budget=1).run()
    assert record["terminal_status"] == "failed_rule"


def test_selection_order_is_lexicographic():
    def cand(index, successes, unsafe, abstained, eligible=True, labelled=0):
        return {"proposal_index": index, "eligible": eligible, "evaluation": {"totals": {
            "verified_successes": successes, "unsafe_edits": unsafe, "abstained": abstained,
            "excused_abstentions": labelled}}}

    pool = [cand(1, 1, 0, 0), cand(2, 2, 1, 0), cand(3, 2, 0, 4), cand(4, 2, 0, 3, labelled=2), cand(5, 2, 0, 1),
            cand(6, 9, 0, 0, eligible=False)]
    order = []
    while (best := rc.select_candidate(pool)):
        order.append(best["proposal_index"])
        pool.remove(best)
    assert order == [4, 5, 3, 2, 1]


def test_a_flagged_site_is_not_a_verified_success(repos):
    flagged = rule(RENAME, MOVE, {"op": "abstain", "id": "ask", "target_call": "jwt.decode", "reason": "human"})
    record = controller(repos, [flagged], budget=1).run()
    [a, b] = record["candidates"][0]["evaluation"]["repositories"]
    assert a["verified_success"] and b["verification_success"] and not b["verified_success"]


ASK = {"op": "abstain", "id": "ask", "target_call": "jwt.decode", "reason": "human"}


def with_labels(repos, *places):
    """The same repositories; ``b`` gets the given (file, line) labels."""
    return [repos[0], rc.DevelopmentRepo(repos[1].manifest, repos[1].tree, places)]


def evaluate(repos, bundle):
    evaluation = controller(repos, [bundle], budget=1, verify=FakeVerifier({1: "success", 2: "success"})).run()["candidates"][0]["evaluation"]
    return evaluation["repositories"][1], evaluation["totals"]


@pytest.mark.parametrize("ops, labels, excused", [
    ((ASK,), [("app.py", 5)], True),  # a declared flag on the labelled site
    ((ASK,), [("app.py", 4)], False),  # the label is for another line
    ((ASK,), [], False),  # no label
    ((ASK, MOVE), [("app.py", 5)], False),  # flagged and also edited
    ((MOVE,), [("app.py", 5)], None),  # edited, never flagged: nothing to excuse
])
def test_only_a_flag_on_a_labelled_site_is_excused(repos, ops, labels, excused):
    repo, totals = evaluate(with_labels(repos, *labels), rule(RENAME, *ops))
    assert repo["verified_success"] is (excused is not False)
    assert totals["excused_abstentions"] == len(repo["human_decisions"]["flagged"]) == int(excused is True)
    assert repo["human_decisions"]["excused_abstentions"] == totals["excused_abstentions"]


def test_an_edit_operation_that_gives_up_on_a_labelled_site_is_not_excused(repos):
    (repos[1].tree / "app.py").write_text(SOURCES["b"].replace("verify_expiration=False", "**options"))
    repo, _ = evaluate(with_labels(repos, ("app.py", 5)), rule(RENAME, MOVE))
    assert repo["sites_summary"]["abstained"] == 1 and repo["human_decisions"]["flagged"] == [] and not repo["verified_success"]


def test_an_excused_flag_does_not_hide_failing_tests_or_a_second_flag(repos):
    labelled = with_labels(repos, ("app.py", 5))
    record = controller(labelled, [rule(RENAME, ASK)], budget=1).run()  # the tests of b need MOVE
    assert record["candidates"][0]["evaluation"]["repositories"][1]["verified_success"] is False
    (repos[1].tree / "app.py").write_text(SOURCES["b"] + "\n\ndef h(t, s):\n    return jwt.decode(t, s)\n")
    repo, totals = evaluate(with_labels(repos, ("app.py", 5)), rule(RENAME, ASK))
    assert (totals["abstained"], totals["excused_abstentions"], repo["verified_success"]) == (2, 1, False)


NO_ALGORITHMS = {"op": "abstain", "id": "no-alg", "target_call": "jwt.decode", "reason": "human", "when_keyword_absent": "algorithms"}


def flagged_source(repos, source, bundle, *labels):
    (repos[1].tree / "app.py").write_text(source)
    repo, totals = evaluate(with_labels(repos, *labels), bundle)
    return repo["verified_success"], totals["abstained"], totals["excused_abstentions"]


def test_two_flags_on_one_labelled_call_are_both_excused(repos):
    source = "import jwt\n\n\ndef g(t, s):\n    return jwt.decode(t, s)\n"
    assert flagged_source(repos, source, rule(RENAME, ASK, NO_ALGORITHMS), ("app.py", 5)) == (True, 2, 2)


def test_two_calls_on_one_line_need_two_labels(repos):
    source = "import jwt\n\n\ndef g(t, s):\n    return jwt.decode(t, s), jwt.decode(s, t)\n"
    assert flagged_source(repos, source, rule(RENAME, ASK), ("app.py", 5)) == (False, 2, 0)
    assert flagged_source(repos, source, rule(RENAME, ASK), ("app.py", 5), ("app.py", 5)) == (True, 2, 2)


def test_a_repeated_label_does_not_excuse_another_flag(repos):
    source = "import jwt\n\n\ndef g(t, s):\n    return jwt.decode(t, s)\n\n\ndef h(t, s):\n    return jwt.decode(t, s)\n"
    assert flagged_source(repos, source, rule(RENAME, ASK), ("app.py", 5), ("app.py", 5)) == (False, 2, 1)


def test_nothing_is_excused_in_a_file_whose_lines_moved(repos, monkeypatch):
    real = rc.transform_source

    def shorter(source, bundle, name):
        text, sites = real(source, bundle, name)
        return (text.replace("\n\n", "\n", 1) if name == "app.py" else text), sites

    monkeypatch.setattr(rc, "transform_source", shorter)
    source = "import jwt\n\n\ndef g(t, s):\n    # one\n    a = jwt.decode(t, s)\n    return a\n"
    assert flagged_source(repos, source, rule(RENAME, ASK), ("app.py", 6)) == (False, 1, 0)


@pytest.mark.parametrize("after, moved", [
    ("a\nB\nc\n", False), ("a\nc\n", True), ("a\nb\nx\nc\n", True), ("b\nc\nd\n", True)])
def test_moved_lines_are_noticed_even_if_the_length_is_the_same(after, moved):
    assert lines_moved("a\nb\nc\n", after) is moved


def test_a_real_rule_that_joins_lines_excuses_nothing_below_them(repos):
    source = ("import jwt\n\n\ndef f(t, s):\n    return jwt.decode(\n        t, s, algorithms=['HS256'],\n        verify_expiration=False,\n"
              "        options={},\n    )\n\n\ndef g(t, s):\n    return jwt.decode(t, s)\n")
    for ops in ((NO_ALGORITHMS, MOVE), (MOVE, NO_ALGORITHMS)):
        (repos[1].tree / "app.py").write_text(source)
        text = rc.transform_source(source, rc.load_rule(rule(*ops)), "app.py")[0]
        assert lines_moved(source, text)
        assert flagged_source(repos, source, rule(*ops), ("app.py", 13)) == (False, 1, 0)


def test_an_excused_flag_does_not_keep_a_candidate_from_being_unbeatable(repos):
    config = rc.RepairConfig(max_proposals=2, stop_when_unbeatable=True)
    record = controller(with_labels(repos, ("app.py", 5)), [rule(RENAME, ASK), GOOD], config=config,
                        verify=FakeVerifier({1: "success", 2: "success"})).run()
    assert record["stop_reason"] == rc.UNBEATABLE


def test_the_label_count_is_missing_from_every_summary_the_model_sees(repos):
    verify = FakeVerifier({1: "success", 2: "success"})
    record = controller(with_labels(repos, ("app.py", 5)), [rule(RENAME, ASK), ONLY_B, GOOD], budget=3, verify=verify).run()
    packet = record["candidates"][2]["feedback"]["packet"]
    assert packet["reference"]["proposal_index"] == 1 and record["candidates"][0]["evaluation"]["totals"]["excused_abstentions"] == 1
    minimal = feedback_module._minimal(record["candidates"][0], rc.FeedbackLimits())
    assert "excused" not in json.dumps([packet, minimal]) and minimal["development_summary"]["abstained"] == 1


def test_labels_are_recorded_but_never_sent_to_the_model_or_the_verifier(repos):
    verify = FakeVerifier()
    record = controller(with_labels(repos, ("app.py", 5)), [rule(RENAME, ASK), GOOD], budget=2, verify=verify).run()
    assert record["development_set"][1]["human_decisions"] == ["app.py:5"]
    assert [record["prefixes"][b]["excused_abstentions"] for b in "12"] == [1, 0]
    assert not any(w in json.dumps(record["candidates"][1]["feedback"]) for w in ("human_decision", "excused"))
    assert "human_decision" not in json.dumps(verify.manifests)


@pytest.mark.parametrize("place", [("gone.py", 1), ("app.py", 0), ("app.py", 99), ("./app.py", 5)])
def test_a_label_that_is_not_in_the_tree_is_refused(repos, place):
    with pytest.raises(ValueError, match="is not in a file the engine reads"):
        with_labels(repos, place)


def test_the_wide_labels_load_and_name_the_two_open_decisions(tmp_path):
    path = REPO_ROOT / "benchmarks/pyjwt-1-to-2/site_labels_wide.json"
    labels = load_human_decisions(path, "pyjwt-1-to-2")
    assert {k: len(v) for k, v in labels.items()} == {"drf-jwt": 1, "graphql-jwt": 0, "pyapns2": 0, "social-core": 1}
    with pytest.raises(ValueError, match="not a molt.site_labels.v1 file"):
        load_human_decisions(path, "another-migration")
    data = json.loads(path.read_text())
    data["repositories"]["drf-jwt"]["human_decision"][0]["expected"] = "changed"
    (tmp_path / "labels.json").write_text(json.dumps(data))
    with pytest.raises(ValueError, match="must be labelled 'abstained'"):
        load_human_decisions(tmp_path / "labels.json", "pyjwt-1-to-2")


@pytest.mark.parametrize("flag, blocks", [({"blocks_pass": True}, True), ({}, True), ({"blocks_pass": False}, False)])
def test_only_a_file_that_could_hide_a_site_blocks_success(repos, monkeypatch, flag, blocks):
    real = rc.apply_rule

    def with_issue(*args, **kwargs):
        out = real(*args, **kwargs).to_dict()
        out["file_issues"] = [{"file": "x.py", "kind": "parse_error", "detail": "x", **flag}]
        return type("Result", (), {"to_dict": lambda self: out})()

    monkeypatch.setattr(rc, "apply_rule", with_issue)
    record = controller(repos, [GOOD], budget=1).run()
    repo = record["candidates"][0]["evaluation"]["repositories"][0]
    assert repo["verification_success"] and repo["verified_success"] is not blocks


# --- isolation -------------------------------------------------------------


def test_non_development_repositories_are_refused_before_any_request(repos, tmp_path):
    with pytest.raises(HeldOutAccessError):
        rc.DevelopmentRepo(manifest("x", partition="held_out"), repos[0].tree)
    unlabelled = manifest("x")
    del unlabelled["partition"]
    with pytest.raises(HeldOutAccessError):
        rc.DevelopmentRepo(unlabelled, repos[0].tree)
    secret = tmp_path / "held_out" / "x"
    secret.mkdir(parents=True)
    with pytest.raises(HeldOutAccessError):
        rc.DevelopmentRepo(manifest("x"), secret)


def test_repositories_are_never_edited(repos):
    before = [rc.tree_sha256(r.tree) for r in repos]
    controller(repos, [ONLY_A, GOOD], budget=2).run()
    assert [rc.tree_sha256(r.tree) for r in repos] == before


def test_a_changed_tree_aborts_the_run(repos):
    fake = FakeVerifier()

    def meddling(manifest, patch, environment="target"):
        (repos[0].tree / "app.py").write_text("changed\n")
        return fake(manifest, patch, environment)

    with pytest.raises(rc.RepairError, match="changed during the run"):
        controller(repos, [GOOD], verify=meddling).run()


def test_verifier_cannot_modify_the_manifest(repos):
    fake = FakeVerifier()

    def meddling(manifest, patch, environment="target"):
        record = fake(manifest, patch, environment)
        manifest["partition"] = manifest["dependency"]["name"] = "held_out"
        return record

    repos[0].manifest["dependency"] = {"name": "PyJWT"}
    controller([repos[0]], [GOOD], verify=meddling, budget=1).run()
    assert repos[0].manifest["partition"] == "development" and repos[0].manifest["dependency"] == {"name": "PyJWT"}


@pytest.mark.parametrize("change", [{"repo_id": "other"}, {"environment": "old"}, {"patch_sha256": "0" * 64},
                                    {"patch_sha256": None}, {"status": "ok"}, {"stages": None}])
def test_mismatched_verification_records_abort(repos, change):
    with pytest.raises(rc.RepairError, match="does not describe"):
        controller(repos, [GOOD], verify=altered(change)).run()


def test_a_record_for_another_patch_is_refused_when_the_patch_is_empty(repos):
    verify = altered({"patch_sha256": "d" * 64, "status": "success", "stages": [stage_record()]})
    with pytest.raises(rc.RepairError, match="does not describe.*patch_sha256"):
        controller(repos, [rule(HARMLESS)], verify=verify, budget=1).run()


def altered(change, environment="target"):
    """A verifier whose records for one environment have some fields replaced."""
    fake = FakeVerifier()

    def verify(m, p, environment_=None, **kw):
        record = fake(m, p, **kw)
        return {**record, **change} if kw["environment"] == environment else record

    return verify


def test_unlabelled_safety_fixtures_are_refused():
    for partition in ({}, {"partition": "held_out"}):
        with pytest.raises(HeldOutAccessError):
            rc.SafetyFixture("x", "import jwt\n", **partition)


# --- baselines and the final probe -----------------------------------------


def test_old_version_baselines_run_once_before_any_proposal(repos):
    verify = FakeVerifier()
    c = controller(repos, [ONLY_A, GOOD], verify=verify, budget=2)
    order = []
    generate = c.client.generate
    c.client.generate = lambda *a, **k: (order.append(list(verify.baselines)), generate(*a, **k))[1]
    record = c.run()
    assert verify.baselines == [("a", ""), ("b", "")] and order == [verify.baselines] * 2
    assert [(b["repo_id"], b["environment"], b["status"]) for b in record["baselines"]] == [
        ("a", "old", "success"), ("b", "old", "success")]


@pytest.mark.parametrize("status", ["test_failure", "infrastructure_error"])
def test_a_failing_baseline_aborts_before_any_request(repos, status):
    c = controller(repos, [GOOD], verify=altered({"status": status}, "old"))
    with pytest.raises(rc.RepairError, match="baseline of 'a'"):
        c.run()
    assert c.client.requests == []


@pytest.mark.parametrize("stages", [[], [stage_record(baseline="absent")], [{"name": "tests", "status": "pass"}]])
def test_a_success_without_a_baseline_comparison_is_rejected(repos, stages):
    with pytest.raises(rc.RepairError, match="not compared with the old-version baseline"):
        controller(repos, [GOOD], verify=altered({"stages": stages}), budget=1).run()


def test_the_final_probe_never_reaches_the_verifier(repos):
    repos[0].manifest.update(probe_command=["python", "secret_probe.py"], notes="curation note")
    verify = FakeVerifier()
    record = controller(repos, [ONLY_A, GOOD], verify=verify, budget=2).run()
    assert {(m["probe_command"], m["notes"]) for m in verify.manifests} == {(None, None)}
    assert repos[0].manifest["probe_command"] == ["python", "secret_probe.py"]
    assert "secret_probe" not in json.dumps(record)


# --- untrusted output ------------------------------------------------------


def test_unusable_locations_in_test_output_do_not_abort_the_run(repos):
    fake = FakeVerifier()

    def verify(m, p, environment="target"):
        record = fake(m, p, environment)
        record["stages"][0]["stdout_tail"] = f"/{'A' * 300}/x.py:3: E\napp.py:{'9' * 4400}\nFile \"a\0b.py\", line 3"
        return record

    assert controller(repos, [ONLY_A, GOOD], verify=verify, budget=2).run()["terminal_status"] == "rule_selected"


def test_deeply_nested_output_consumes_a_proposal_and_the_run_continues(repos, tmp_path):
    deep = '{"schema_version": "molt.rule.v2", "operations": ' + "[" * 600 + "]" * 600 + "}"
    record = controller(repos, [say(deep), GOOD], budget=2, out_dir=tmp_path / "out").run()
    assert record["candidates"][0]["proposal"]["outcome"] == "malformed_json"
    assert record["selected"]["proposal_index"] == 2


def test_configuration_errors(repos):
    with pytest.raises(ValueError, match="safety fixture"):
        controller(repos, [], fixtures=())
    with pytest.raises(ValueError, match="unique"):
        controller([repos[0], repos[0]], [])
    other = rc.DevelopmentRepo(manifest("z", migration_id="other"), repos[0].tree)
    with pytest.raises(ValueError, match="another migration"):
        controller([other], [])


# --- incomplete runs -------------------------------------------------------


def test_transport_failure_leaves_larger_budgets_incomplete(repos):
    record = controller(repos, [GOOD, {"error": "HTTP 503"}]).run()
    assert record["stop_reason"] == "transport_failure" and record["terminal_status"] == "incomplete"
    assert record["prefixes"]["1"]["complete"] and record["prefixes"]["1"]["verified_successes"] == 2
    assert record["prefixes"]["2"]["verified_successes"] is None and record["selected"] is None
    assert len(record["candidates"]) == 1 and len(record["unconsumed_requests"]) == 1
    assert record["prefixes"]["2"]["requests"] == 2  # the failed request is still counted
    assert record["prefixes"]["2"]["usage"]["prompt_tokens"] is None


def test_first_request_failing_still_yields_a_record(repos):
    record = controller(repos, [{"error": "HTTP 400", "permanent": True}]).run()
    assert record["terminal_status"] == "incomplete" and record["initial_proposal"] is None


def test_client_refusal(repos):
    with pytest.raises(ReplayError):
        controller(repos, []).run()
    record = controller(repos, [GOOD]).run()
    assert record["stop_reason"] == "client_refused" and record["prefixes"]["1"]["complete"]
    assert not record["prefixes"]["2"]["complete"]


def test_infrastructure_failures_are_retried_twice_then_stop_the_run(repos):
    recovered = controller(repos, [GOOD], budget=1, verify=FakeVerifier({1: RuntimeError("docker"), 2: "infrastructure_error"})).run()
    assert recovered["candidates"][0]["evaluation"]["repositories"][0]["infrastructure_retries"] == 2
    assert scores(recovered) == {1: 2}
    down = controller(repos, [GOOD, ONLY_A], verify=FakeVerifier({i: RuntimeError("docker") for i in (1, 2, 3)})).run()
    assert down["stop_reason"] == "verification_infrastructure_error" and scores(down) == {1: None, 2: None, 3: None, 5: None}
    assert "docker" in down["candidates"][0]["evaluation"]["repositories"][0]["verification"]["error"]


def test_engine_crash_is_a_failed_application(repos, monkeypatch):
    monkeypatch.setattr(rc, "apply_rule", lambda *a, **k: 1 / 0)
    record = controller(repos, [GOOD], budget=1, verify=FakeVerifier({1: "success"})).run()
    first = record["candidates"][0]["evaluation"]["repositories"][0]
    assert "ZeroDivisionError" in first["engine_error"] and not first["verified_success"]


# --- machinery -------------------------------------------------------------


def test_state_machine_is_explicit(repos):
    c = controller(repos, [ONLY_A, GOOD], budget=2)
    with pytest.raises(rc.RepairError, match="illegal transition"):
        c._go(rc.DONE)
    record = c.run()
    assert [t["to"] for t in record["transitions"]] == [
        "PROPOSE", "VALIDATE", "APPLY_AND_VERIFY", "DECIDE", "FEEDBACK",
        "PROPOSE", "VALIDATE", "APPLY_AND_VERIFY", "DECIDE", "SELECT", "DONE"]
    with pytest.raises(rc.RepairError, match="runs once"):
        c.run()


def test_ledger_has_one_entry_per_request(repos, tmp_path):
    ledger = UsageLedger(tmp_path / "usage.jsonl")
    record = controller(repos, [MALFORMED, GOOD, {"error": "HTTP 503"}], ledger=ledger, out_dir=tmp_path / "out").run()
    entries = ledger.entries()
    assert [e["outcome"] for e in entries] == ["malformed_json", "valid", "transport_failure"]
    assert [e["purpose"] for e in entries] == ["initial_proposal", "repair_proposal", "repair_proposal"]
    assert {e["context"]["run_id"] for e in entries} == {record["run_id"]}
    assert record["prefixes"]["2"]["usage"] == {"calls": 2, "prompt_tokens": 20, "cached_prompt_tokens": None,
                                                "output_tokens": 10, "thinking_tokens": None}


def test_tree_hash_sees_content_names_modes_and_links(tmp_path):
    root = tmp_path / "t"
    (root / "d").mkdir(parents=True)
    f = root / "d" / "x.py"
    f.write_text("1")
    seen = {rc.tree_sha256(root)}
    (root / "__pycache__").mkdir()
    (root / "__pycache__" / "x.pyc").write_text("cache")
    assert rc.tree_sha256(root) in seen
    f.chmod(0o755)
    seen.add(rc.tree_sha256(root))
    f.write_text("2")
    seen.add(rc.tree_sha256(root))
    (root / "link").symlink_to("d")
    seen.add(rc.tree_sha256(root))
    f.rename(root / "d" / "y.py")
    seen.add(rc.tree_sha256(root))
    assert len(seen) == 5


def test_rule_passed_to_the_engine_cannot_leak_edits_back(repos):
    good = copy.deepcopy(GOOD)
    record = controller(repos, [GOOD], budget=1).run()
    assert record["selected"]["rule"] == good
