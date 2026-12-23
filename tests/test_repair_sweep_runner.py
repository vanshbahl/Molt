"""The sweep runner refuses a live run without approval, and the wide packet asks for v3."""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from molt.inference.evidence import load_markdown_packet
from molt.inference.generate import SCHEMA_INVALID, VALID, classify_response
from molt.inference.prompts import SYSTEM_PROMPT, system_prompt

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("run_sweep", ROOT / "experiments/repair/run_sweep.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
WIDE = (ROOT / "migrations/pyjwt-1-to-2/rule_wide.json").read_text()
BOUNDED = (ROOT / "migrations/pyjwt-1-to-2/rule.json").read_text()


def approval(**changes):
    return {"approved_by": "someone", "protocol_sha256": runner.sha256(ROOT / "experiments/protocol.md"),
            "packet_sha256": runner.sha256(runner.PACKET), "fixtures_sha256": runner.sha256(runner.FIXTURES),
            "labels_sha256": runner.sha256(runner.LABELS), **changes}


@pytest.mark.parametrize("changes, problem", [
    ({}, ""), ({"approved_by": " "}, "names no approver"), ({"protocol_sha256": "0"}, "protocol.md is not the version"),
    ({"packet_sha256": None}, "evidence_packet_wide.md is not"), ({"fixtures_sha256": "0"}, "pyjwt_safety_fixtures.json is not"),
    ({"labels_sha256": None}, "site_labels_wide.json is not")])
def test_approval_names_a_person_and_the_exact_files(tmp_path, changes, problem):
    path = tmp_path / "sweep_approval.json"
    path.write_text(json.dumps(approval(**changes)))
    found = runner.approval_problem(path)
    assert (problem in found) if problem else found == ""


def test_a_live_run_without_approval_is_blocked_before_anything_starts(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runner, "APPROVAL", tmp_path / "none.json")
    monkeypatch.setattr(runner, "approval_problem", lambda: "no approval")
    monkeypatch.setattr(runner, "ClaudeCodeClient", lambda *a, **k: pytest.fail("a client was created"))
    assert runner.main(["--source-root", str(tmp_path), "--out-dir", str(tmp_path / "out"), "--confirm-usage-credits-off"]) == 2
    assert "no approval" in capsys.readouterr().err and not (tmp_path / "out").exists()


def test_the_wide_packet_asks_for_v3_and_the_pilot_packet_still_for_v2():
    wide = load_markdown_packet(runner.PACKET, ROOT / "experiments/rule_schema_v3.json", migration_id="pyjwt-1-to-2")
    pilot = load_markdown_packet(ROOT / "experiments/pilot_evidence_packet.md", ROOT / "experiments/rule_schema.json", migration_id="pyjwt-1-to-2")
    assert (wide.rule_schema_version, pilot.rule_schema_version) == ("molt.rule.v3", "molt.rule.v2")
    assert "molt.rule.v2" not in wide.body
    assert system_prompt("molt.rule.v2") == SYSTEM_PROMPT and "move_flag_into_dict" in system_prompt("molt.rule.v3")


def test_the_protocol_registers_the_exact_text_of_the_wide_packet():
    wide = load_markdown_packet(runner.PACKET, ROOT / "experiments/rule_schema_v3.json", migration_id="pyjwt-1-to-2")
    assert hashlib.sha256(wide.body.encode()).hexdigest() in (ROOT / "experiments/protocol.md").read_text(encoding="utf-8")


def test_the_wide_packet_names_no_development_repository():
    text = runner.PACKET.read_text().lower()
    assert not [w for w in ("drf", "graphql", "social", "apns", "froggy") if w in text]


@pytest.mark.parametrize("text, version, outcome", [
    (WIDE, "molt.rule.v3", VALID), (WIDE, "molt.rule.v2", SCHEMA_INVALID), (BOUNDED, "molt.rule.v2", VALID), (BOUNDED, "molt.rule.v3", SCHEMA_INVALID)])
def test_an_answer_in_the_other_version_is_invalid(text, version, outcome):
    assert classify_response({"text": text}, version).outcome == outcome


def test_the_recorded_dry_run_shows_the_amended_ceiling():
    first, second = json.loads((ROOT / "experiments/repair/dry_run.json").read_text())["candidates"]
    assert not any(r["verified_success"] for r in first["repositories"])
    assert {r["repo_id"]: r["verified_success"] for r in second["repositories"]} == {
        "drf-jwt": True, "graphql-jwt": False, "pyapns2": True, "social-core": True}
    assert all(r["abstained"] == len(r["human_decisions_flagged"]) for r in second["repositories"])


def test_the_runner_hands_the_wide_labels_to_the_scoring(tmp_path, monkeypatch):
    seen = {}

    def repo(manifest, tree, human_decisions=()):
        seen[manifest["repo_id"]] = human_decisions

    def stop(**kwargs):
        raise runner.NoRequestMade("far enough")

    monkeypatch.setattr(runner, "DevelopmentRepo", repo)
    monkeypatch.setattr(runner, "RepairController", stop)
    assert runner.main(["--source-root", str(tmp_path), "--out-dir", str(tmp_path / "out"), "--dry-run"]) == 2
    assert {k: len(v) for k, v in seen.items()} == {"drf-jwt": 1, "graphql-jwt": 0, "pyapns2": 0, "social-core": 1}
