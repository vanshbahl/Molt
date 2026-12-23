"""The committed evidence about arms A and B: CLI probe, usage estimate and trial configuration. Nothing is run here."""

import importlib.util
import json
from pathlib import Path

from molt.baselines.direct_llm import DirectArm
from molt.benchmark.config import build_arms, load_config
from molt.inference.claude_code import ZERO_COST_BASIS

ROOT = Path(__file__).resolve().parents[1]
DIRECT = ROOT / "experiments" / "direct"


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_the_recorded_cli_probe_passed_without_a_model():
    probe = load(ROOT / "experiments" / "probes" / "results" / "claude_conversation_20261223.json")
    assert probe["model_called"] is False and len(probe["checks"]) == 16 and all(v is True for v in probe["checks"].values())


def test_the_estimate_follows_from_the_measured_pilot():
    spec = importlib.util.spec_from_file_location("estimate_usage", DIRECT / "estimate_usage.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    saved = load(DIRECT / "usage_estimate.json")
    assert module.pilot_basis() == saved["basis"] and module.PRICES == saved["list_prices_usd_per_million_tokens"]
    assert saved["status"].startswith("estimate; no model was called") and len(saved["runs"]) == 16
    for style, total in saved["one_pass_over_the_development_repositories"].items():
        assert total["replies"] == sum(r["replies"] for r in saved["runs"] if r["player"] == style)


def test_the_trial_configuration_fits_the_registered_call_ceiling():
    config = load_config(DIRECT / "config.json")
    arms, replicates = build_arms(config, ROOT)
    limit = load(ROOT / "experiments" / "claude_config.json")["limits"]["max_calls_per_run"]
    assert sorted(arms) == ["A", "B"] and set(replicates.values()) == {1}
    assert all(isinstance(a, DirectArm) and a.budget.max_requests <= limit for a in arms.values())
    assert config["price_schedule"]["basis"] == ZERO_COST_BASIS
    assert config["model_config"] == "experiments/claude_config.json"
