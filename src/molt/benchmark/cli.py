"""``python -m molt.benchmark``: check and freeze a dataset, freeze the method, run, sample for audit."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ..baselines.direct_llm import DirectBudget
from .audit import audit_sample
from .config import build_arms, load_config
from .dataset import PROBE_DIR, DatasetError, dataset_freeze_issues, dataset_issues, freeze_dataset, load_dataset, screening_report
from .freeze import freeze_method
from .records import read_jsonl
from .runner import BenchmarkRunner, FreezeError, RunPaused, checkout_from, utc_now


def _print_issues(issues) -> int:
    for issue in issues:
        print(f"  {issue}")
    print("OK" if not issues else f"{len(issues)} problem(s)")
    return 1 if issues else 0


def _cmd_check(args) -> int:
    data = load_dataset(args.dataset)
    print(f"{len(data['candidates'])} candidates, {len(data['exclusions'])} excluded, {len(data['repositories'])} admitted")
    issues = dataset_issues(data)
    if not issues:
        for mid in sorted({c["migration_id"] for c in data["candidates"]}):
            r = screening_report(data, mid)
            verdict = "meets the admission floor" if r["meets_floor"] else "feasibility only: " + "; ".join(r["floor_problems"])
            print(f"{mid}: screened {r['screened']}, admitted {r['admitted']} ({len(r['admitted_families'])} families), {verdict}")
    return _print_issues(issues)


def _cmd_freeze_dataset(args) -> int:
    freeze = freeze_dataset(args.dataset, protocol_path=args.protocol, created_at=utc_now(), extra_files=args.include)
    print(f"frozen {freeze['freeze_sha256']} ({freeze['study_scope']})")
    return 0


def _cmd_verify_dataset(args) -> int:
    return _print_issues(dataset_freeze_issues(args.dataset, args.protocol))


def _cmd_freeze_method(args) -> int:
    config = load_config(args.config)
    arms, replicates = build_arms(config, args.root)
    method = config.get("method") or {}
    freeze = freeze_method(
        args.out, repo_root=args.root, dataset_dir=args.dataset, protocol_path=args.protocol, engine_commit=args.engine_commit,
        arms=arms, replicates=replicates, run_seed=config["run_seed"], files=method.get("files") or {},
        omissions=method.get("omissions") or {}, config=method.get("config") or {}, created_at=utc_now())
    print(f"frozen {freeze['freeze_sha256']}")
    return 0


def _client(config: dict, args):
    """The gated live client. It sends nothing without the operator's assertion that calls cost no money."""
    from ..inference.claude_conversation import ClaudeConversationClient
    from ..inference.client import GeminiClient

    model = json.loads((Path(args.root) / config["model_config"]).read_text(encoding="utf-8"))
    if model.get("client") == "claude_code":
        if not model.get("direct_arms_registered_in"):
            raise ValueError(f"the protocol registers no model for arms A and B yet (section 9); the amendment that does so must "
                             f"also set direct_arms_registered_in in {config['model_config']}")
        client = ClaudeConversationClient(model, usage_credits_off=args.confirm_usage_credits_off)
        for arm in sorted({"A", "B"} & set(config["arms"])):
            needed = DirectBudget(**(config["arms"][arm].get("budget") or {})).max_requests
            if needed > client.max_calls:
                raise ValueError(f"arm {arm} may need {needed} model calls for one repository, but {config['model_config']} "
                                 f"allows {client.max_calls} per run (protocol section 13)")
        client.check_gates()
        return client
    return GeminiClient.from_env(model, env_file=args.env_file, free_tier_confirmed=args.confirm_free_tier)


def _verifier(args):
    from ..verification import DockerBackend, GitSource, Verifier

    probe_dir = args.probe_dir
    if probe_dir is None and args.dataset and (Path(args.dataset) / PROBE_DIR).is_dir():
        probe_dir = Path(args.dataset) / PROBE_DIR
    source = GitSource(Path(args.clones))
    return Verifier(DockerBackend(), source, probe_dir=probe_dir), source


def _cmd_run(args) -> int:
    config = load_config(args.config)
    client = _client(config, args) if set(config["arms"]) & {"A", "B"} else None
    arms, replicates = build_arms(config, args.root, client)
    verify, source = _verifier(args)
    manifests = [json.loads(Path(m).read_text(encoding="utf-8")) for m in args.manifest] or None
    runner = BenchmarkRunner(
        arms=arms, replicates=replicates, partition=args.partition, seed=config["run_seed"], verify=verify,
        checkout=checkout_from(source), out_dir=args.out, manifests=manifests, dataset_dir=args.dataset,
        method_freeze=args.method_freeze, repo_root=args.root, protocol_path=args.protocol)
    status = runner.run(args.limit)
    print(json.dumps(status, indent=2))
    return 0 if status["complete"] else 3


def _cmd_audit_sample(args) -> int:
    runs = Path(args.runs)
    root = runs.resolve()

    def read_patch(rel: str) -> str:
        path = (root / rel).resolve()
        if root not in path.parents:
            raise ValueError(f"patch path leaves the run directory: {rel}")
        return path.read_bytes().decode("utf-8", "surrogateescape")

    sample = audit_sample(read_jsonl(runs / "runs.jsonl"), read_patch, read_jsonl(args.inventory) if args.inventory else ())
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    blind = {"schema": "molt.audit_review.v1", "items": sample["items"], "second_review": sample["second_review"]}
    for name, obj in (("audit_sample.json", sample), ("review_items.json", blind)):
        (out / name).write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"{len(sample['items'])} items; give reviewers review_items.json only (audit_sample.json names the arms)")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m molt.benchmark", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    def command(name, func, text, dataset=True):
        c = sub.add_parser(name, help=text)
        c.set_defaults(func=func)
        if dataset:
            c.add_argument("dataset", help="directory with candidates, exclusions and repositories JSONL")
        return c

    command("check", _cmd_check, "check curation records and the admission floor")
    c = command("freeze-dataset", _cmd_freeze_dataset, "split families and write dataset_freeze.json (once)")
    c.add_argument("--protocol", default="experiments/protocol.md")
    c.add_argument("--include", action="append", default=[], help="extra frozen file, relative to the dataset directory")
    c = command("verify-dataset", _cmd_verify_dataset, "re-verify a frozen dataset")
    c.add_argument("--protocol", default="experiments/protocol.md")
    c = command("freeze-method", _cmd_freeze_method, "hash the method and write its freeze manifest (once)")
    c.add_argument("--config", required=True)
    c.add_argument("--out", required=True)
    c.add_argument("--engine-commit", required=True)
    c.add_argument("--root", default=".")
    c.add_argument("--protocol", default="experiments/protocol.md")
    c = command("run", _cmd_run, "run or resume a plan; needs Docker, and a signed-in model client for arms A and B", dataset=False)
    c.add_argument("--config", required=True)
    c.add_argument("--partition", choices=("development", "held_out"), required=True)
    c.add_argument("--out", required=True)
    c.add_argument("--clones", required=True, help="directory of local clones named by repo_id")
    c.add_argument("--dataset", help="frozen dataset directory (required for held_out)")
    c.add_argument("--manifest", action="append", default=[], help="development manifest; repeatable")
    c.add_argument("--method-freeze", help="method freeze manifest (required for held_out)")
    c.add_argument("--probe-dir", help="files for /probe (default: DATASET/probes; held-out runs accept nothing else)")
    c.add_argument("--root", default=".")
    c.add_argument("--protocol", default="experiments/protocol.md")
    c.add_argument("--env-file", help="dotenv file holding the model key; never read implicitly")
    c.add_argument("--confirm-free-tier", action="store_true", help="assert that the key's project has no billing account")
    c.add_argument("--confirm-usage-credits-off", action="store_true",
                   help="assert that usage credits are off in the Claude account (Claude client)")
    c.add_argument("--limit", type=int, help="run at most this many assignments, then stop")
    c = command("audit-sample", _cmd_audit_sample, "draw the registered audit sample", dataset=False)
    c.add_argument("runs", help="runner output directory")
    c.add_argument("--inventory", help="independently labelled candidate sites (JSONL)")
    c.add_argument("--out", required=True)

    args = p.parse_args(argv)
    try:
        return args.func(args)
    except (DatasetError, FreezeError) as exc:
        return _print_issues(exc.issues)
    except RunPaused as exc:
        print(f"paused: {exc}", file=sys.stderr)
        return 3
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
