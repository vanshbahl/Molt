"""Build the arms from one JSON file (``molt.benchmark_config.v1``).

Every path is relative to the repository root. The file holds::

    {
      "schema": "molt.benchmark_config.v1",
      "run_seed": 20260924,
      "arms": {
        "A": {"replicates": 2, "evidence": {"<migration>": "packet.md"}, "budget": {...}},
        "B": {"replicates": 2, "evidence": {...}, "exemplar": {"<migration>": "packet" | "exemplar.patch"}, "budget": {...}},
        "C": {"replicates": 2, "rules": {"<migration>": {"1": "rule.json", "2": {"missing": "reason"}}}},
        "D": {"replicates": 2, "rules": {...}},
        "E": {"replicates": 1, "patterns": {"<migration>": "patterns.json"}},
        "F": {"replicates": 1, "experts": {"<migration>": "expert.json"}}
      },
      "model_config": "experiments/pilot_config.json",
      "price_schedule": {"input": 0, "cached_input": 0, "output": 0, "basis": "operator_assertion: ..."} | null,
      "method": {"files": {...}, "omissions": {...}, "config": {...}}
    }

``"exemplar": "packet"`` uses the interim exemplar inside the evidence packet
(protocol section 18). ``method`` is used only by ``freeze-method``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional, Union

from ..baselines.direct_llm import DirectArm, DirectBudget, DirectContext
from ..baselines.exemplar import Exemplar, split_packet
from ..baselines.expert import ExpertArm
from ..baselines.molt_arm import MoltArm, RuleSlot
from ..baselines.regex import RegexArm
from .records import ARMS, sha256_file

CONFIG_SCHEMA = "molt.benchmark_config.v1"


class ConfigError(ValueError):
    pass


def load_config(path: Union[str, Path]) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("schema") != CONFIG_SCHEMA or not isinstance(data.get("arms"), dict) or not data["arms"]:
        raise ConfigError(f"not a {CONFIG_SCHEMA} file with arms")
    if set(data["arms"]) - set(ARMS):
        raise ConfigError(f"unknown arms {sorted(set(data['arms']) - set(ARMS))}")
    if not isinstance(data.get("run_seed"), int):
        raise ConfigError("run_seed must be an integer")
    for arm, spec in data["arms"].items():
        if not isinstance(spec.get("replicates"), int) or spec["replicates"] < 1:
            raise ConfigError(f"arm {arm}: replicates must be a positive integer")
    return data


def _direct(arm: str, spec: dict, data: dict, root: Path, client) -> DirectArm:
    contexts = {}
    for mid, rel in spec["evidence"].items():
        shared, packet_exemplar = split_packet((root / rel).read_text(encoding="utf-8"))
        exemplar = None
        if arm == "B":
            choice = (spec.get("exemplar") or {}).get(mid)
            if not choice:
                raise ConfigError(f"arm B: no exemplar for {mid}")
            exemplar = Exemplar(packet_exemplar, {"source": rel, "note": "interim exemplar from the evidence packet"}) \
                if choice == "packet" else Exemplar((root / choice).read_text(encoding="utf-8"), {"source": choice})
        contexts[mid] = DirectContext(shared, exemplar)
    if not data.get("model_config"):
        raise ConfigError(f"arm {arm}: model_config is required")
    return DirectArm(arm, client, contexts, budget=DirectBudget(**(spec.get("budget") or {})),
                     model_config={"file": data["model_config"], "sha256": sha256_file(root / data["model_config"])},
                     price_schedule=data.get("price_schedule"))


def _molt(arm: str, spec: dict, root: Path) -> MoltArm:
    slots = {}
    for mid, by_replicate in spec["rules"].items():
        for rep in range(1, spec["replicates"] + 1):
            entry = by_replicate.get(str(rep))
            if entry is None:
                raise ConfigError(f"arm {arm}: {mid} replicate {rep} has no rule; use {{\"missing\": reason}} if generation failed")
            slots[(mid, rep)] = RuleSlot(reason=entry["missing"]) if isinstance(entry, dict) else RuleSlot(root / entry)
    return MoltArm(arm, slots)


def build_arms(data: dict, root: Union[str, Path], client: Optional[object] = None) -> tuple:
    """``(arms, replicates)``. ``client`` is needed only to run arms A and B."""
    root, arms = Path(root), {}
    for arm, spec in data["arms"].items():
        try:
            if arm in ("A", "B"):
                arms[arm] = _direct(arm, spec, data, root, client)
            elif arm in ("C", "D"):
                arms[arm] = _molt(arm, spec, root)
            elif arm == "E":
                arms[arm] = RegexArm({m: root / p for m, p in spec["patterns"].items()})
            else:
                arms[arm] = ExpertArm({m: root / p for m, p in spec["experts"].items()})
        except KeyError as exc:
            raise ConfigError(f"arm {arm}: missing key {exc}") from exc
    return arms, {a: s["replicates"] for a, s in data["arms"].items()}
