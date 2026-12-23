"""End to end through the command lines, with a fake verifier and synthetic data."""

import json
from pathlib import Path

import pytest
from benchmark_support import MIGRATION, fake_verify, manifest, write_dataset, write_recipe, write_tree

from molt.baselines.direct_llm import DirectArm
from molt.benchmark import cli
from molt.benchmark.config import ConfigError, build_arms, load_config
from molt.benchmark.freeze import CONFIG_KEYS, FILE_ROLES
from molt.reporting.cli import main as report

ROOT = Path(__file__).parents[1]
PYJWT = "pyjwt-1-to-2"


@pytest.fixture
def root(tmp_path):
    (tmp_path / "src" / "molt").mkdir(parents=True)
    (tmp_path / "src/molt/engine.py").write_text("synthetic\n")
    write_recipe(tmp_path)
    (tmp_path / "protocol.md").write_text("synthetic\n")
    (tmp_path / "patterns.json").write_text(json.dumps({
        "schema": "molt.regex_patterns.v1", "migration_id": MIGRATION,
        "substitutions": [{"id": "a", "pattern": r"lib\.old", "replacement": "lib.new"}]}))
    (tmp_path / "expert.json").write_text(json.dumps({
        "schema": "molt.expert_config.v1", "migration_id": MIGRATION, "available": False, "reason": "synthetic", "evidence": "synthetic"}))
    config = {
        "schema": "molt.benchmark_config.v1", "run_seed": 7,
        "arms": {"E": {"replicates": 1, "patterns": {MIGRATION: "patterns.json"}}, "F": {"replicates": 1, "experts": {MIGRATION: "expert.json"}}},
        "method": {"files": {"regex_patterns": ["patterns.json"], "expert_configs": ["expert.json"]},
                   "omissions": {r: "synthetic" for r in FILE_ROLES if r not in ("regex_patterns", "expert_configs")},
                   "config": {k: "synthetic" for k in CONFIG_KEYS}},
    }
    (tmp_path / "config.json").write_text(json.dumps(config))
    return tmp_path


class Source:
    def checkout(self, manifest, dest):
        write_tree(None, dest)
        (dest / ".git").mkdir()


def test_freeze_run_audit_and_report(root, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_verifier", lambda args: (fake_verify, Source()))
    data, protocol = str(write_dataset(root / "data")), ["--protocol", str(root / "protocol.md")]
    assert cli.main(["check", data]) == 0 and "meets the admission floor" in capsys.readouterr().out
    run = ["run", "--config", str(root / "config.json"), "--partition", "held_out", "--out", str(root / "out"), "--clones", "unused",
           "--dataset", data, "--method-freeze", str(root / "method.json"), "--root", str(root), *protocol]
    assert cli.main(run) == 1 and "not frozen" in capsys.readouterr().out
    assert cli.main(["freeze-dataset", data, *protocol]) == 0
    assert cli.main(["freeze-dataset", data, *protocol]) == 1  # never overwritten
    assert cli.main(["verify-dataset", data, *protocol]) == 0
    assert cli.main(["freeze-method", data, "--config", str(root / "config.json"), "--out", str(root / "method.json"),
                     "--engine-commit", "c" * 40, "--root", str(root), *protocol]) == 0
    assert cli.main([*run, "--limit", "5"]) == 3
    assert cli.main(run) == 0
    capsys.readouterr()
    assert cli.main(["audit-sample", str(root / "out"), "--out", str(root / "audit")]) == 0
    blind = json.loads((root / "audit" / "review_items.json").read_text())
    assert len(blind["items"]) == 12 and "key" not in blind
    assert report([str(root / "out"), "--out", str(root / "report"), "--audit-sample", str(root / "audit/audit_sample.json"),
                   "--dataset-freeze", str(root / "data/dataset_freeze.json"), "--iterations", "50"]) == 0
    result = json.loads((root / "report" / "report.json").read_text())
    by_arm = {g["arm"]: g for g in result["groups"]}
    assert by_arm["E"]["success"]["replicates"]["1"]["successes"] == 6 and not by_arm["F"]["available"]
    assert result["completeness"]["missing"] == [] and result["study_scope"] == "feasibility_pilot"
    (root / "patterns.json").write_text((root / "patterns.json").read_text() + "\n")
    assert cli.main(run) == 1 and "patterns.json changed" in capsys.readouterr().out


def test_the_frozen_probe_directory_is_the_default(tmp_path):
    from argparse import Namespace

    given = lambda **k: cli._verifier(Namespace(**{"clones": "x", "dataset": str(tmp_path), "probe_dir": None, **k}))[0].probe_dir
    assert given() is None
    (tmp_path / "probes").mkdir()
    assert given() == tmp_path / "probes" and given(probe_dir="other") == Path("other") and given(dataset=None) is None


def test_model_arms_need_the_operator_gate(root, monkeypatch, capsys):
    """With no key and MOLT_NO_NETWORK set, a run with arm A stops before any request."""
    monkeypatch.setattr(cli, "_verifier", lambda args: pytest.fail("the client gate must come first"))
    config = json.loads((root / "config.json").read_text())
    config.update(arms={"A": {"replicates": 1, "evidence": {MIGRATION: "packet.md"}}}, model_config="model.json")
    (root / "config.json").write_text(json.dumps(config))
    (root / "model.json").write_text((ROOT / "experiments" / "pilot_config.json").read_text())
    (root / "m.json").write_text(json.dumps(manifest()))
    argv = ["run", "--config", str(root / "config.json"), "--partition", "development", "--out", str(root / "out"), "--clones", "x",
            "--manifest", str(root / "m.json"), "--root", str(root), "--confirm-free-tier"]
    assert cli.main(argv) == 1 and "MOLT_NO_NETWORK" in capsys.readouterr().err and not (root / "out").exists()


def claude_config(**extra):
    return json.dumps({**json.loads((ROOT / "experiments" / "claude_config.json").read_text()), **extra})


@pytest.mark.parametrize("registered, requests, message", [
    (None, 5, "registers no model for arms A and B"),
    ("synthetic", 30, "may need 30 model calls"),
    ("synthetic", 5, "MOLT_NO_NETWORK"),
])
def test_the_claude_client_is_gated_before_any_container(root, monkeypatch, capsys, registered, requests, message):
    monkeypatch.setattr(cli, "_verifier", lambda args: pytest.fail("the client gate must come first"))
    config = json.loads((root / "config.json").read_text())
    config.update(arms={"A": {"replicates": 1, "evidence": {MIGRATION: "packet.md"}, "budget": {"max_requests": requests}}}, model_config="model.json")
    (root / "config.json").write_text(json.dumps(config))
    (root / "model.json").write_text(claude_config(**({"direct_arms_registered_in": registered} if registered else {})))
    argv = ["run", "--config", str(root / "config.json"), "--partition", "development", "--out", str(root / "out"), "--clones", "x",
            "--root", str(root), "--confirm-usage-credits-off"]
    assert cli.main(argv) == 1 and message in capsys.readouterr().err and not (root / "out").exists()


def test_the_claude_client_needs_the_credit_assertion(root, monkeypatch):
    from argparse import Namespace

    from molt.inference.client import ClientBlocked

    monkeypatch.delenv("MOLT_NO_NETWORK")
    (root / "model.json").write_text(claude_config(direct_arms_registered_in="synthetic"))
    with pytest.raises(ClientBlocked, match="usage credits are off"):
        cli._client({"model_config": "model.json", "arms": {"A": {"budget": {"max_requests": 5}}}},
                    Namespace(root=str(root), confirm_usage_credits_off=False))


def test_pyjwt_configuration_builds_every_arm(tmp_path):
    packet, rule = "experiments/pilot_evidence_packet.md", f"migrations/{PYJWT}/rule.json"
    data = "src/molt/baselines/data/" + PYJWT
    config = {
        "schema": "molt.benchmark_config.v1", "run_seed": 1, "model_config": "experiments/pilot_config.json",
        "arms": {
            "A": {"replicates": 2, "evidence": {PYJWT: packet}, "budget": {"max_requests": 5}},
            "B": {"replicates": 2, "evidence": {PYJWT: packet}, "exemplar": {PYJWT: "packet"}},
            "C": {"replicates": 2, "rules": {PYJWT: {"1": rule, "2": {"missing": "synthetic"}}}},
            "D": {"replicates": 1, "rules": {PYJWT: {"1": rule}}},
            "E": {"replicates": 1, "patterns": {PYJWT: data + ".regex.json"}},
            "F": {"replicates": 1, "experts": {PYJWT: data + ".expert.json"}},
        },
    }
    path = tmp_path / "c.json"
    path.write_text(json.dumps(config))
    arms, replicates = build_arms(load_config(path), ROOT)
    assert sorted(arms) == list("ABCDEF") and replicates["C"] == 2 and isinstance(arms["A"], DirectArm)
    a, b = arms["A"].contexts[PYJWT], arms["B"].contexts[PYJWT]
    assert a.evidence == b.evidence and "def decode_token" in b.exemplar.text and "def decode_token" not in a.evidence
    del config["arms"]["C"]["rules"][PYJWT]["2"]
    with pytest.raises(ConfigError, match="replicate 2 has no rule"):
        build_arms(config, ROOT)
    del config["arms"]["E"]["patterns"], config["arms"]["C"]
    with pytest.raises(ConfigError, match="missing key"):
        build_arms(config, ROOT)
