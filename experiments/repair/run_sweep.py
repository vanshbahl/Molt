#!/usr/bin/env python3
"""M5 repair sweep on the wide PyJWT task, against the real container harness.

    # no model: replays two hand-written rules, to test the loop itself
    .venv/bin/python experiments/repair/run_sweep.py --source-root DIR --out-dir DIR --dry-run

A live sweep is refused until experiments/repair/sweep_approval.json says that a
person approved protocol section 5, the evidence packet, the safety fixtures and
the site labels, by hash. The source DIR holds one clean clone per repo_id, as
made by experiments/reuse/run_reuse.py.

The live sweep runs once: its start is recorded in sweep_started.json. If a plan
limit, an error or Ctrl-C stops it, the same command with --resume goes on from
the kept replies. No answered call is repeated, and all calls together stay
under the ceiling. Exit status 3 means "stopped, can be resumed".
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from molt.inference.claude_code import ClaudeCodeClient  # noqa: E402
from molt.inference.client import NoRequestMade, ReplayClient, load_model_config  # noqa: E402
from molt.inference.evidence import load_markdown_packet  # noqa: E402
from molt.inference.generate import write_immutable_json  # noqa: E402
from molt.inference.usage import UsageLedger  # noqa: E402
from molt.repair.controller import DevelopmentRepo, RepairConfig, RepairController, RepairError  # noqa: E402
from molt.repair.fixtures import load_safety_fixtures  # noqa: E402
from molt.repair.journal import JournalClient, JournalError, JournalVerifier, NewCallsLedger, SweepJournal  # noqa: E402
from molt.repair.labels import load_human_decisions  # noqa: E402
from molt.repair.sweep import run_sweep  # noqa: E402
from molt.verification import DockerBackend, GitSource, Verifier  # noqa: E402

HERE = Path(__file__).resolve().parent
EXPERIMENTS = HERE.parent
PACKET, FIXTURES, APPROVAL = HERE / "evidence_packet_wide.md", HERE / "pyjwt_safety_fixtures.json", HERE / "sweep_approval.json"
STARTED = HERE / "sweep_started.json"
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


def checkout_problem(source_root: Path, manifests: list) -> str:
    """The engine reads these folders, but the verifier checks out the pinned commit, so they must be the same."""
    for m in manifests:
        git = ["git", "-C", str(source_root / m["repo_id"])]
        head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True)
        changes = subprocess.run([*git, "status", "--porcelain", "--ignored"], capture_output=True, text=True)
        if head.stdout.strip() != m["commit_sha"] or changes.returncode or changes.stdout.strip():
            return f"the checkout of {m['repo_id']} is not a clean copy of its pinned commit"
    return ""


def start_problem(token: str, resume: bool, path: Path = STARTED) -> str:
    """Record the one live sweep, or say why this is not it."""
    if resume or path.exists():
        same = path.exists() and json.loads(path.read_text(encoding="utf-8"))["token"] == token
        return "" if same and resume else "another live sweep was already started; it must not be repeated"
    write_immutable_json(path, {"token": token, "note": "The live M5 sweep started with this token. It must not be started again."})
    return ""


def finished(out_dir: Path, replicate: int):
    """The complete trajectory of a replicate, if there is one. Incomplete ones stay on disk and are not used."""
    for path in sorted(out_dir.glob("trajectory_*/trajectory.json")):
        t = json.loads(path.read_text(encoding="utf-8"))
        if t["replicate"] == replicate and all(p["complete"] for p in t["prefixes"].values()):
            return t
    return None


def show(t: dict) -> None:
    for c in t["candidates"]:
        print(f"replicate {t['replicate']} proposal {c['proposal_index']}: {c['proposal']['outcome']}, eligible {c['eligible']}")
        for r in (c["evaluation"] or {}).get("repositories", []):
            print(f"  {r['repo_id']}: tests {r['verification']['status']}, abstained {r['sites_summary']['abstained']} "
                  f"({r['human_decisions']['excused_abstentions']} excused), counts as success {r['verified_success']}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True, help="trajectories and logs; outside this repository")
    parser.add_argument("--dry-run", action="store_true", help="replay hand-written rules; asks no model")
    parser.add_argument("--resume", action="store_true", help="go on with the interrupted sweep in --out-dir")
    parser.add_argument("--confirm-usage-credits-off", action="store_true")
    args = parser.parse_args(argv)

    def blocked(problem) -> int:
        print(f"[BLOCKED] {problem}", file=sys.stderr)
        return 2

    if args.out_dir.resolve().is_relative_to(ROOT):
        parser.error("--out-dir must be outside this repository")
    if (args.out_dir / "sweep.json").exists():
        return blocked("this sweep is finished; it must not be repeated")
    if not args.dry_run and (problem := approval_problem()):
        return blocked(problem)
    packet = load_markdown_packet(PACKET, EXPERIMENTS / "rule_schema_v3.json", migration_id="pyjwt-1-to-2")
    decisions = load_human_decisions(LABELS, "pyjwt-1-to-2")
    manifests = [json.loads(p.read_text()) for p in sorted(MANIFESTS.glob("*.json"))]
    if not args.dry_run and (problem := checkout_problem(args.source_root, manifests)):
        return blocked(problem)
    repos = [DevelopmentRepo(m, args.source_root / m["repo_id"], decisions[m["repo_id"]]) for m in manifests]
    model = load_model_config(EXPERIMENTS / "claude_config.json")
    client = None if args.dry_run else ClaudeCodeClient(model, usage_credits_off=args.confirm_usage_credits_off)
    replicates, proposals = (1, 2) if args.dry_run else (REPLICATES, 5)
    trajectories = []
    try:
        if client:
            client.check_gates()
        files = {f.name: sha256(f) for f in (EXPERIMENTS / "protocol.md", PACKET, FIXTURES, LABELS, EXPERIMENTS / "rule_schema_v3.json",
                                             EXPERIMENTS / "claude_config.json", *sorted(MANIFESTS.glob("*.json")))}
        journal = SweepJournal(args.out_dir / "journal", {
            "live": client is not None, "cli_version": getattr(client, "cli_version", None), **files}, resume=args.resume)
        if client:
            if problem := start_problem(journal.token, args.resume):
                return blocked(problem)
            client.requests_sent = journal.calls_started
        for replicate in range(1, replicates + 1):
            t = finished(args.out_dir, replicate) if args.resume else None
            if t is None:
                verifier = Verifier(DockerBackend(), GitSource(args.source_root), artifact_dir=args.out_dir / "verification")
                asked = JournalClient(client or scripted_client(), journal, replicate)
                t = RepairController(
                    client=asked, packet=packet, repos=repos, fixtures=load_safety_fixtures(FIXTURES),
                    verify=JournalVerifier(verifier, journal, replicate), verifier_label="docker harness", replicate=replicate,
                    config=RepairConfig(max_proposals=proposals),
                    ledger=NewCallsLedger(UsageLedger(args.out_dir / "usage.jsonl"), asked), out_dir=args.out_dir).run()
                t = json.loads(json.dumps(t))  # comparable with a replicate read back from its file
            show(t)
            if not all(p["complete"] for p in t["prefixes"].values()):
                print(f"[STOPPED] replicate {replicate}: {t['stop_reason']}: {t['stop_detail']}. {journal.calls_started} calls started. "
                      "Go on with --resume.", file=sys.stderr)
                return 3
            trajectories.append(t)
    except (NoRequestMade, JournalError) as exc:
        return blocked(exc)
    except RepairError as exc:
        print(f"[STOPPED] {exc}. Kept replies are not lost; go on with --resume.", file=sys.stderr)
        return 3
    if not args.dry_run:
        result = {**run_sweep(trajectories), "calls": journal.summary()}
        if client.limit_notice:
            result["notes"].append(f"reported after the last call: {client.limit_notice}")
        print(json.dumps({k: v for k, v in result.items() if k in ("selected_budget", "budgets", "calls", "notes")}, indent=2))
        write_immutable_json(args.out_dir / "sweep.json", result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
