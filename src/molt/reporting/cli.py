"""``python -m molt.reporting``: records in, ``report.json`` and ``report.html`` out."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ..benchmark.audit import audit_summary
from ..benchmark.metrics import BOOTSTRAP_ITERATIONS, BOOTSTRAP_SEED
from ..benchmark.records import RecordError, read_jsonl
from .aggregate import ReportError, build_report, reconcile
from .html import render_html


def _json(path):
    return json.loads(Path(path).read_text(encoding="utf-8")) if path else None


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m molt.reporting", description="Build a static benchmark report from run records.")
    p.add_argument("runs", help="a runner output directory, or a runs.jsonl file (which may be empty)")
    p.add_argument("--out", required=True, help="directory for report.json and report.html")
    p.add_argument("--ledger", help="cost ledger (JSONL) with rule, setup and development-verification costs")
    p.add_argument("--migration-info", help='JSON file: {"<migration_id>": {"tier": ..., "exposure": ...}}')
    p.add_argument("--dataset-freeze", help="dataset_freeze.json, to state the study scope")
    p.add_argument("--audit-sample", help="audit sample JSON")
    p.add_argument("--audit-labels", help="reviewer labels (JSONL)")
    p.add_argument("--compute-usd-per-hour", type=float, help="declared compute price; results are labelled projected")
    p.add_argument("--compute-basis", help="where the compute price comes from")
    p.add_argument("--seed", type=int, default=BOOTSTRAP_SEED)
    p.add_argument("--iterations", type=int, default=BOOTSTRAP_ITERATIONS)
    p.add_argument("--title", default="Molt benchmark report")
    args = p.parse_args(argv)
    if (args.compute_usd_per_hour is None) != (args.compute_basis is None):
        p.error("--compute-usd-per-hour and --compute-basis go together")
    if bool(args.audit_labels) and not args.audit_sample:
        p.error("--audit-labels needs --audit-sample")
    source = Path(args.runs)
    for name in (args.runs, args.ledger, args.migration_info, args.dataset_freeze, args.audit_sample, args.audit_labels):
        if name is not None and not Path(name).exists():
            p.error(f"{name} does not exist")
    try:
        header = None
        if source.is_dir():
            if not (source / "run_header.json").is_file():
                raise RecordError(f"{source} has no run_header.json; pass a runs.jsonl file instead")
            header, source = _json(source / "run_header.json"), source / "runs.jsonl"
        records = read_jsonl(source)
        price = {"usd_per_hour": args.compute_usd_per_hour, "basis": args.compute_basis} if args.compute_basis else None
        audit = None
        if args.audit_sample:
            audit = audit_summary(_json(args.audit_sample), read_jsonl(args.audit_labels) if args.audit_labels else [])
        freeze = _json(args.dataset_freeze)
        report = build_report(
            records, ledger=read_jsonl(args.ledger) if args.ledger else [], header=header, audit=audit,
            migration_info=_json(args.migration_info), compute_price=price,
            study_scope=freeze["study_scope"] if freeze else None, seed=args.seed, iterations=args.iterations)
        problems = reconcile(report, records)
        if problems:
            raise ReportError("the report does not reconcile with the records: " + "; ".join(problems))
    except (RecordError, ReportError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    _write(out / "report.json", json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    _write(out / "report.html", render_html(report, args.title))
    print(f"{len(records)} records -> {out / 'report.html'}" if records else f"no results -> {out / 'report.html'}")
    return 0
