import json
import os

import pytest
from benchmark_support import FIXED, GOOD_PATCH, MIGRATION, ScriptedClient, fake_verify, manifest, verification, write_tree

from molt.baselines.base import ArmFailed, ArmPaused
from molt.baselines.direct_llm import DirectArm, DirectBudget, DirectContext, RepositoryTools, ToolError, parse_actions, price_usage
from molt.baselines.exemplar import Exemplar
from molt.inference.client import ClientBlocked

EVIDENCE = "## Migration facts\n\nlib.old became lib.new.\n"
EDIT = {"tool": "edit_file", "path": "app/mod.py", "old": "lib.old()", "new": "lib.new()"}
FINISH = {"tool": "finish", "summary": "done"}
READ = {"tool": "read_file", "path": "app/mod.py"}


@pytest.fixture
def repo(tmp_path):
    dest = tmp_path / "repo"
    write_tree(None, dest)
    return dest


def direct(*replies, arm="A", budget=DirectBudget(), usage=(100, 0, 10, 0), **kw):
    client = ScriptedClient(*replies, usage=usage)
    context = DirectContext(EVIDENCE, Exemplar("EXEMPLAR TEXT") if arm == "B" else None)
    return DirectArm(arm, client, {MIGRATION: context}, budget=budget, **kw), client


def run(arm, repo, run_tests=None, m=None):
    m = m or manifest()
    return arm.run(m, repo, replicate=1, run_tests=run_tests or (lambda patch: fake_verify(m, patch)))


def last_turns(client):
    return client.requests[-1]["turns"]


def last(client):
    return client.requests[-1]["turns"][-1]["text"]


# -- the loop --------------------------------------------------------------


def test_inspect_edit_test_finish(repo):
    arm, client = direct({"tool": "list_files"}, {"tool": "search", "text": "lib.old"}, READ, {"actions": [EDIT, {"tool": "run_tests"}]}, FINISH)
    result = run(arm, repo)
    assert result.patch == GOOD_PATCH and result.terminal_status is None
    turns = client.requests[-1]["turns"]
    assert [t["role"] for t in turns] == ["user", "model"] * 4 + ["user"]
    assert "app/mod.py\ntests/test_app.py" in turns[2]["text"] and "app/mod.py:5:     return lib.old()" in turns[4]["text"]
    assert "status: success" in turns[8]["text"]
    assert result.usage == {"calls": 5, "prompt_tokens": 500, "cached_prompt_tokens": 0, "output_tokens": 50, "thinking_tokens": 0}
    p = result.provenance
    assert p["files_read"] == ["app/mod.py"] and p["test_runs"] == 1 and p["requests"] == 5 and p["summary"] == "done"
    assert len(json.loads(result.artifacts["transcript.json"])) == 5


def test_unpaired_surrogates_do_not_lose_a_finished_patch(repo):
    """Valid JSON can hold a lone surrogate. It must reach neither the log nor a source file."""
    from molt.benchmark.records import sha256_json

    bad = {**EDIT, "new": "lib.new('\ud800')"}
    arm, client = direct({"actions": [bad, {"tool": "read_file", "path": "no\ud800.py"}]}, {"text": "raw \ud800"},
                         {"actions": [EDIT, {**FINISH, "summary": "done \ud800"}]})
    result = run(arm, repo)
    assert result.patch == GOOD_PATCH and result.terminal_status is None and result.usage["calls"] == 3
    assert "must not contain unpaired surrogates" in client.requests[1]["turns"][-1]["text"]
    assert result.provenance["summary"] == "done ?"
    for text in [t["text"] for t in last_turns(client)] + [result.artifacts["transcript.json"]]:
        text.encode("utf-8")
    assert sha256_json(result.provenance)


def test_prompt_order_and_exemplar_only_for_b(repo):
    arm, client = direct(FINISH, arm="B")
    run(arm, repo)
    text = client.requests[0]["turns"][0]["text"]
    assert text.startswith(EVIDENCE.rstrip()) and text.index("EXEMPLAR TEXT") < text.index("## This repository")
    plain, other = direct(FINISH)
    run(plain, repo)
    assert "EXEMPLAR" not in other.requests[0]["turns"][0]["text"]
    assert other.requests[0]["system"] == client.requests[0]["system"]
    assert plain.fingerprint()["exemplar"] == {} and arm.fingerprint()["exemplar"]
    with pytest.raises(ValueError, match="exemplar"):
        DirectArm("A", None, {MIGRATION: DirectContext(EVIDENCE, Exemplar("x"))})
    with pytest.raises(ValueError, match="exemplar"):
        DirectArm("B", None, {MIGRATION: DirectContext(EVIDENCE)})


def test_every_run_starts_with_a_fresh_context(tmp_path):
    arm, client = direct({"actions": [READ]}, FINISH, FINISH)
    for name in ("one", "two"):
        write_tree(None, tmp_path / name)
        run(arm, tmp_path / name, m=manifest(f"synthetic-{name}"))
    assert len(client.requests[2]["turns"]) == 1
    assert client.requests[2]["turns"][0] == client.requests[0]["turns"][0]


def test_malformed_replies_use_the_budget(repo):
    arm, client = direct("not json", {"text": "{", "truncated": True}, '{"actions": []}', budget=DirectBudget(max_requests=3))
    result = run(arm, repo)
    assert result.terminal_status == "budget_exhausted" and not result.verify_anyway and result.patch == ""
    assert result.provenance["malformed_replies"] == 3 and result.usage["calls"] == 3
    assert "error:" in last(client)


def test_an_exhausted_budget_still_submits_the_work(repo):
    arm, _ = direct({"actions": [EDIT]}, budget=DirectBudget(max_requests=1))
    result = run(arm, repo)
    assert result.terminal_status == "budget_exhausted" and result.verify_anyway and result.patch == GOOD_PATCH


def test_time_and_token_limits(repo):
    times = iter([0, 1, 5000, 5000, 5000])
    arm, client = direct(READ, READ, clock=lambda: next(times))
    assert run(arm, repo).terminal_status == "timeout" and len(client.requests) == 1
    arm, client = direct(READ, READ, READ, budget=DirectBudget(max_total_tokens=200))
    assert run(arm, repo).terminal_status == "budget_exhausted" and len(client.requests) == 2
    arm, _ = direct(READ, READ, budget=DirectBudget(max_total_tokens=200), usage=(None, None, None, None))
    with pytest.raises(ArmFailed, match="did not report usage"):
        run(arm, repo)


def test_long_conversations_drop_the_oldest_results(repo):
    (repo / "app" / "big.py").write_text("x = 1  # padding\n" * 400)
    big = {"tool": "read_file", "path": "app/big.py"}
    arm, client = direct(big, big, big, FINISH, budget=DirectBudget(max_context_chars=18000))
    run(arm, repo)
    turns = client.requests[-1]["turns"]
    assert "removed" in turns[2]["text"] and "padding" in turns[-1]["text"] and turns[0]["text"].startswith("## Migration facts")


# -- failures outside the method -------------------------------------------


def test_transport_failure_carries_usage(repo):
    arm, _ = direct(READ, {"error": "503", "attempts": [{"http_status": 503}], "usage": {}}, price_schedule=None)
    with pytest.raises(ArmFailed) as info:
        run(arm, repo)
    assert not isinstance(info.value, ArmPaused) and info.value.usage["calls"] == 2 and info.value.usage["prompt_tokens"] is None


@pytest.mark.parametrize("reply", [ClientBlocked("no key"), {"error": "quota", "attempts": [{"http_status": 429}]}])
def test_closed_gates_pause_the_run(repo, reply):
    arm, _ = direct(READ, reply)
    with pytest.raises(ArmPaused):
        run(arm, repo)


def test_verifier_outage_is_not_blamed_on_the_model(repo):
    arm, _ = direct({"tool": "run_tests"})
    with pytest.raises(ArmFailed, match="verifier") as info:
        run(arm, repo, lambda patch: verification(status="infrastructure_error"))
    assert info.value.usage["calls"] == 1


# -- confinement -----------------------------------------------------------


@pytest.fixture
def tools(repo, tmp_path):
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "secret.py").write_text("SECRET")
    os.symlink(tmp_path / "other", repo / "app" / "link")
    os.symlink(tmp_path / "other" / "secret.py", repo / "app" / "s.py")
    (repo / ".git").mkdir()
    (repo / ".git" / "config").write_text("SECRET")
    return RepositoryTools(repo, manifest(), lambda p: verification(status="test_failure"), DirectBudget(max_test_runs=1))


@pytest.mark.parametrize("path", [
    "../other/secret.py", "/etc/hosts", "app/../../other/secret.py", "app/link/secret.py", "app/s.py", "~/x", ".git/config", ".GIT/config",
    "app\\mod.py", "", None, 3, "app", "app/missing.py", "a\x00b",
])
def test_paths_cannot_leave_the_repository(tools, path):
    with pytest.raises(ToolError):
        tools.read_file(path)
    with pytest.raises(ToolError):
        tools.edit_file(path, "S", "x")


def test_listing_and_search_skip_links_and_history(tools):
    assert tools.list_files() == "app/mod.py\ntests/test_app.py"
    assert tools.search("SECRET") == "(no matches)"
    for bad in ("..", "/", "app/link"):
        with pytest.raises(ToolError):
            tools.list_files(bad)


def test_edits_stay_in_production_source(tools, repo):
    before = (repo / "tests/test_app.py").read_text()
    with pytest.raises(ToolError, match="outside the editable"):
        tools.edit_file("tests/test_app.py", "assert True", "pass")
    assert (repo / "tests/test_app.py").read_text() == before and tools.refused_edits == 1 and tools.patch() == ""


def test_edits_need_one_exact_match(tools, repo):
    for old in ("lib", "absent", ""):
        with pytest.raises(ToolError):
            tools.edit_file("app/mod.py", old, "x")
    tools.edit_file("app/mod.py", "lib.old()", "lib.new()")
    assert (repo / "app/mod.py").read_text() == FIXED
    (repo / "app/crlf.py").write_bytes(b"a\r\nb\r\n")
    tools.edit_file("app/crlf.py", "a\nb", "c\nd")
    assert (repo / "app/crlf.py").read_bytes() == b"c\r\nd\r\n"


def test_test_runs_are_limited_and_hide_the_probe(repo):
    record = verification(status="probe_failure")
    record["stages"][-1]["stdout_tail"] = "PRIVATE"
    record["stages"][0]["stdout_tail"] = "ok"
    t = RepositoryTools(repo, manifest(), lambda p: record, DirectBudget(max_test_runs=1))
    out = t.run_tests()
    assert "PRIVATE" not in out and "tests: pass" in out and "\nprobe:" not in out
    with pytest.raises(ToolError, match="budget"):
        t.run_tests()


def test_unknown_tools_and_arguments_are_refused(tools):
    for action in ({"tool": "shell"}, {"tool": "_walk"}, "x", {"tool": "read_file", "file": "a"}, {"tool": "read_file", "path": "app/mod.py", "start_line": 0}):
        with pytest.raises(ToolError):
            tools.call(action)


def test_results_are_clipped(repo):
    (repo / "app/big.py").write_text("y" * 500)
    t = RepositoryTools(repo, manifest(), None, DirectBudget(max_result_chars=100))
    assert "truncated" in t.read_file("app/big.py")


# -- parsing and price -----------------------------------------------------


def test_parse_actions():
    assert parse_actions('```json\n{"tool": "run_tests"}\n```', 1) == [{"tool": "run_tests"}]
    for text in ("", "[]", '{"actions": {}}', '{"actions": [1], "x": 1}', '{"actions": [1, 2]}'):
        with pytest.raises(ToolError):
            parse_actions(text, 1)


def test_price_usage_keeps_unknowns():
    usage = {"calls": 1, "prompt_tokens": 1_000_000, "cached_prompt_tokens": 500_000, "output_tokens": 100_000, "thinking_tokens": 100_000}
    prices = {"input": 2.0, "cached_input": 0.5, "output": 10.0, "basis": "synthetic price"}
    assert price_usage(usage, prices) == (3.25, "synthetic price")
    cost, basis = price_usage({**usage, "cached_prompt_tokens": None}, prices)
    assert cost == 4.0 and "upper bound" in basis
    assert price_usage({**usage, "thinking_tokens": None}, prices)[0] is None
    assert price_usage(None, prices)[0] is None and price_usage(usage, None)[0] is None
    free = {"input": 0, "cached_input": 0, "output": 0, "basis": "operator_assertion: free tier"}
    assert price_usage(None, free) == (0.0, "operator_assertion: free tier")
