#!/usr/bin/env python3
"""PyJWT rule-generation pilot with the pinned Claude model (initial proposals only).

Sends the frozen evidence packet and rule schema through the Claude Code CLI
once per replicate and validates each answer. It uses the operator's Claude
subscription, never an API key. Every run writes one read-only summary, the
raw responses and a usage ledger under experiments/measured_runs/.

Usage:
    .venv/bin/python experiments/run_claude_pilot.py --check
    .venv/bin/python experiments/run_claude_pilot.py --confirm-usage-credits-off

``--check`` tests the CLI version and sign-in without asking the model.
"""

from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import secrets
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
EXPERIMENTS = REPO_ROOT / "experiments"
sys.path.insert(0, str(REPO_ROOT / "src"))

from molt.inference.claude_code import ClaudeCodeClient  # noqa: E402
from molt.inference.client import NoRequestMade, load_model_config  # noqa: E402
from molt.inference.evidence import load_markdown_packet  # noqa: E402
from molt.inference.generate import propose, write_immutable_json  # noqa: E402
from molt.inference.prompts import SYSTEM_PROMPT, initial_turns, prompt_hashes  # noqa: E402
from molt.inference.usage import UsageLedger, strict_totals  # noqa: E402

EXIT_OK, EXIT_INCOMPLETE, EXIT_BLOCKED = 0, 1, 2


def run(client, config: dict, out_dir: pathlib.Path) -> tuple:
    """Return (summary record, path). Raises NoRequestMade if the first call was refused."""
    packet = load_markdown_packet(EXPERIMENTS / "pilot_evidence_packet.md", EXPERIMENTS / "rule_schema.json",
                                  migration_id="pyjwt-1-to-2")
    now = datetime.datetime.now(datetime.timezone.utc)
    run_id = now.strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
    details = out_dir / f"claude_{run_id}"
    turns, proposals, stopped = initial_turns(packet), [], None
    for index in range(1, config["generation_replicates_pyjwt_pilot"] + 1):
        try:
            proposals.append(propose(client, SYSTEM_PROMPT, turns, purpose="pilot-initial-proposal",
                                     context={"run_id": run_id, "replicate": index, "partition": "development"},
                                     ledger=UsageLedger(details / "usage.jsonl"), raw_dir=details / "raw"))
        except NoRequestMade as exc:
            if not proposals:
                raise
            stopped = str(exc)
            break
        if proposals[-1].permanent_error:
            stopped = "permanent error; remaining replicates not attempted"
            break
    record = {
        "status": "measured, actual model responses",
        "run_id": run_id, "started_at": now.isoformat(),
        "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "provider": config["provider"], "model_requested": client.model_requested,
        "generation_config": client.generation_config,
        "scope": "initial proposals only (Arm C); repair sweep not executed (M5)",
        "usage_credits_off_asserted_by_operator": client.usage_credits_off,
        "prompt": prompt_hashes(SYSTEM_PROMPT, turns), "evidence": packet.hashes(),
        "replicates_requested": config["generation_replicates_pyjwt_pilot"], "stopped_early": stopped,
        "replicates": [{**p.to_dict(), "replicate": i, "raw_path": str(pathlib.Path(p.raw_path).relative_to(out_dir))}
                       for i, p in enumerate(proposals, 1)],
        "summary": {"replicates_completed": sum(p.consumed for p in proposals),
                    "valid_proposals": sum(p.valid for p in proposals), "usage": strict_totals(p.usage for p in proposals)},
    }
    return record, write_immutable_json(out_dir / f"pyjwt_claude_pilot_{run_id}.json", record)


def main(argv=None, *, client=None, out_dir: pathlib.Path = EXPERIMENTS / "measured_runs") -> int:
    parser = argparse.ArgumentParser(description="Molt PyJWT pilot with Claude, through Claude Code.")
    parser.add_argument("--check", action="store_true", help="test the CLI version and sign-in; asks the model nothing")
    parser.add_argument("--confirm-usage-credits-off", action="store_true",
                        help="assert that usage credits are off in the Claude account (required for live calls)")
    args = parser.parse_args(argv)
    config = load_model_config(EXPERIMENTS / "claude_config.json")
    client = client or ClaudeCodeClient(config, usage_credits_off=args.confirm_usage_credits_off or args.check,
                                        max_calls=config["generation_replicates_pyjwt_pilot"])
    try:
        client.check_gates()  # before any file is created
        if args.check:
            print(f"Ready: Claude Code {client.cli_version}, signed in with a claude.ai subscription. No model call was made.")
            return EXIT_OK
        record, path = run(client, config, out_dir)
    except NoRequestMade as exc:
        print(f"[BLOCKED] {exc}", file=sys.stderr)
        return EXIT_BLOCKED
    print(f"Run {record['run_id']} -> {path}")
    for r in record["replicates"]:
        print(f"  replicate {r['replicate']}: {r['outcome']}, {r['latency_ms']} ms, {json.dumps(r['usage'])}")
        for issue in [r["error"]] if r["error"] else r["issues"]:
            print(f"    {issue}")
    if record["stopped_early"]:
        print(f"  stopped early: {record['stopped_early']}")
    done = record["summary"]["replicates_completed"] == record["replicates_requested"]
    return EXIT_OK if done else EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())
