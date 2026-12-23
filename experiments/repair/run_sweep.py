#!/usr/bin/env python3
"""M5 repair sweep on the wide PyJWT task, against the real container harness.

    # no model: replays two hand-written rules, to test the loop itself
    .venv/bin/python experiments/repair/run_sweep.py --source-root DIR --out-dir DIR --dry-run

A live sweep is refused until experiments/repair/sweep_approval.json says that a
person approved protocol section 5, the evidence packet, the safety fixtures and
the site labels, by hash. DIR holds
one clean clone per repo_id, as made by experiments/reuse/run_reuse.py.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from molt.inference.claude_code import ClaudeCodeClient  # noqa: E402
from molt.inference.client import NoRequestMade, ReplayClient, load_model_config  # noqa: E402
from molt.inference.evidence import load_markdown_packet  # noqa: E402
from molt.inference.generate import write_immutable_json  # noqa: E402
from molt.inference.usage import UsageLedger  # noqa: E402
from molt.repair.controller import DevelopmentRepo, RepairConfig, RepairController  # noqa: E402
from molt.repair.fixtures import load_safety_fixtures  # noqa: E402
from molt.repair.labels import load_human_decisions  # noqa: E402
from molt.repair.sweep import run_sweep  # noqa: E402
from molt.verification import DockerBackend, GitSource, Verifier  # noqa: E402

HERE = Path(__file__).resolve().parent
EXPERIMENTS = HERE.parent
PACKET, FIXTURES, APPROVAL = HERE / "evidence_packet_wide.md", HERE / "pyjwt_safety_fixtures.json", HERE / "sweep_approval.json"
MANIFESTS = ROOT / "benchmarks" / "pyjwt-1-to-2" / "manifests"
LABELS = MANIFESTS.parent / "site_labels_wide.json"
RULES = ROOT / "migrations" / "pyjwt-1-to-2"
REPLICATES = 2


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def approval_problem(path: Path = APPROVAL) -> str:
    """Why a live sweep may not start, or an empty string."""
    if not path.exists():
        return f"{path.name} does not exist: a person must first review protocol section 5 and the evidence packet"
    data = json.loads(path.read_text(encoding="utf-8"))
    if not str(data.get("approved_by") or "").strip():
        return f"{path.name} names no approver"
    for key, file in (("protocol_sha256", EXPERIMENTS / "protocol.md"), ("packet_sha256", PACKET), ("fixtures_sha256", FIXTURES),
                      ("labels_sha256", LABELS)):
        if data.get(key) != sha256(file):
            return f"{file.name} is not the version that was approved"
    return ""


def scripted_client() -> ReplayClient:
    """The bounded rule as a first proposal and the manual wide rule as its repair."""
    bounded, wide = (json.loads((RULES / name).read_text()) for name in ("rule.json", "rule_wide.json"))
    bodies = [{"candidates": [{"content": {"parts": [{"text": json.dumps(rule)}]}, "finishReason": "STOP"}]}
              for rule in ({**bounded, "schema_version": "molt.rule.v3"}, wide)]
    return ReplayClient.from_responses(bodies)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True, help="trajectories and logs; outside this repository")
    parser.add_argument("--dry-run", action="store_true", help="replay hand-written rules; asks no model")
    parser.add_argument("--confirm-usage-credits-off", action="store_true")
    args = parser.parse_args(argv)
    if args.out_dir.resolve().is_relative_to(ROOT):
        parser.error("--out-dir must be outside this repository")
    if not args.dry_run and (problem := approval_problem()):
        print(f"[BLOCKED] {problem}", file=sys.stderr)
        return 2
    packet = load_markdown_packet(PACKET, EXPERIMENTS / "rule_schema_v3.json", migration_id="pyjwt-1-to-2")
    decisions = load_human_decisions(LABELS, "pyjwt-1-to-2")
    repos = [DevelopmentRepo(json.loads(p.read_text()), args.source_root / p.stem, decisions[p.stem])
             for p in sorted(MANIFESTS.glob("*.json"))]
    model = load_model_config(EXPERIMENTS / "claude_config.json")
    client = None if args.dry_run else ClaudeCodeClient(model, usage_credits_off=args.confirm_usage_credits_off)
    trajectories = []
    try:
        if client:
            client.check_gates()
        for replicate in range(1, 2 if args.dry_run else REPLICATES + 1):
            verifier = Verifier(DockerBackend(), GitSource(args.source_root), artifact_dir=args.out_dir / "verification")
            trajectories.append(RepairController(
                client=client or scripted_client(), packet=packet, repos=repos, fixtures=load_safety_fixtures(FIXTURES),
                verify=verifier, verifier_label="docker harness", replicate=replicate,
                config=RepairConfig(max_proposals=2 if args.dry_run else 5),
                ledger=UsageLedger(args.out_dir / "usage.jsonl"), out_dir=args.out_dir).run())
    except NoRequestMade as exc:
        print(f"[BLOCKED] {exc}", file=sys.stderr)
        return 2
    for t in trajectories:
        for c in t["candidates"]:
            e = c["evaluation"] or {}
            print(f"replicate {t['replicate']} proposal {c['proposal_index']}: {c['proposal']['outcome']}, eligible {c['eligible']}")
            for r in e.get("repositories", []):
                print(f"  {r['repo_id']}: tests {r['verification']['status']}, abstained {r['sites_summary']['abstained']} "
                      f"({r['human_decisions']['excused_abstentions']} excused), "
                      f"counts as success {r['verified_success']}")
    if not args.dry_run:
        result = run_sweep(trajectories)
        write_immutable_json(args.out_dir / "sweep.json", result)
        print(json.dumps({k: v for k, v in result.items() if k in ("selected_budget", "notes")}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
