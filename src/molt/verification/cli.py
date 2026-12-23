"""``python -m molt.verification``: validate manifests, check patches, run verification.

``validate`` and ``policy`` are offline and need no Docker. ``verify`` and
``reproduce`` need a running Docker daemon.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

from .diagnostics import SUCCESS
from .environment import BackendError, DockerBackend, Limits
from .manifest import ENVIRONMENTS, ManifestError, load_manifest, load_manifest_dict
from .policy import evaluate_policy
from .runner import GitSource, Verifier, reproduce

EXIT_OK, EXIT_NOT_OK, EXIT_USAGE = 0, 1, 2


def read_patch(path: Optional[str]) -> str:
    """Read a patch byte-exactly: universal newlines would corrupt CRLF hunks."""
    return "" if path is None else Path(path).read_bytes().decode("utf-8", "surrogateescape")


def _emit(data: dict, out: Optional[str]) -> None:
    text = json.dumps(data, indent=2) + "\n"
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(text, encoding="utf-8")
    else:
        print(text, end="")


def _cmd_validate(args) -> int:
    m = load_manifest(args.manifest)
    print(f"VALID {m.repo_id} {m.commit_sha} {m.dependency.name} {m.dependency.old_version} -> {m.dependency.new_version}")
    return EXIT_OK


def _cmd_policy(args) -> int:
    result = evaluate_policy(read_patch(args.patch), load_manifest(args.manifest), args.tree)
    _emit({"ok": result.ok, **result.to_detail()}, None)
    return EXIT_OK if result.ok else EXIT_NOT_OK


def _cmd_doctor(args) -> int:
    print(f"docker server {DockerBackend().server_version()}")
    return EXIT_OK


def _verifier(args) -> Verifier:
    baselines = {}
    for path in getattr(args, "baseline", None) or []:
        baselines[path] = json.loads(Path(path).read_text(encoding="utf-8"))
    return Verifier(DockerBackend(), GitSource(args.source_root, fetch=args.fetch),
                    limits=Limits(memory=args.memory, cpus=args.cpus, pids=args.pids),
                    baselines=baselines, probe_dir=args.probe_dir, artifact_dir=args.artifact_dir)


def _cmd_verify(args) -> int:
    record = _verifier(args).verify(load_manifest_dict(args.manifest), read_patch(args.patch), args.environment)
    _emit(record, args.out)
    stages = " ".join(f"{s['name']}={s['status']}" for s in record["stages"])
    print(f"{record['repo_id']} {record['environment']}: {record['status']} ({stages})", file=sys.stderr)
    return EXIT_OK if record["status"] == SUCCESS else EXIT_NOT_OK


def _cmd_reproduce(args) -> int:
    report = reproduce(_verifier(args), load_manifest_dict(args.manifest), read_patch(args.patch), args.repeats)
    _emit(report, args.out)
    print(f"{report['repo_id']}: reproduced={report['reproduced']} {json.dumps(report['checks'])}", file=sys.stderr)
    return EXIT_OK if report["reproduced"] else EXIT_NOT_OK


def _add_run_options(parser: argparse.ArgumentParser) -> None:
    limits = Limits()
    parser.add_argument("manifest")
    parser.add_argument("--source-root", type=Path, required=True, help="directory holding one git repository per repo_id")
    parser.add_argument("--fetch", action="store_true", help="fetch a missing pinned commit from the manifest URL")
    parser.add_argument("--probe-dir", type=Path, help="directory copied to /probe for the probe stage")
    parser.add_argument("--artifact-dir", type=Path, help="write full stage output here")
    parser.add_argument("--memory", default=limits.memory)
    parser.add_argument("--cpus", default=limits.cpus)
    parser.add_argument("--pids", type=int, default=limits.pids)
    parser.add_argument("--out", help="write the JSON result to this path instead of stdout")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m molt.verification", description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("validate", help="validate a molt.repo_manifest.v1 file")
    p.add_argument("manifest")
    p.set_defaults(func=_cmd_validate)

    p = sub.add_parser("policy", help="check a patch against the edit policy")
    p.add_argument("manifest")
    p.add_argument("patch")
    p.add_argument("--tree", type=Path, help="clean checkout, enables the existing-symlink check")
    p.set_defaults(func=_cmd_policy)

    p = sub.add_parser("doctor", help="check that a Docker daemon is reachable")
    p.set_defaults(func=_cmd_doctor)

    p = sub.add_parser("verify", help="run one verification and print its record")
    _add_run_options(p)
    p.add_argument("--patch", help="unified diff to apply; omit for the unmodified tree")
    p.add_argument("--environment", choices=ENVIRONMENTS, default="target")
    p.add_argument("--baseline", action="append", help="successful old-environment record to compare collection with")
    p.set_defaults(func=_cmd_verify)

    p = sub.add_parser("reproduce", help="old passes / target fails / patched passes, in repeated fresh containers")
    _add_run_options(p)
    p.add_argument("--patch", required=True)
    p.add_argument("--repeats", type=int, default=2)
    p.set_defaults(func=_cmd_reproduce)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ManifestError as exc:
        print("INVALID manifest", file=sys.stderr)
        for issue in exc.issues:
            print(f"  {issue}", file=sys.stderr)
    except (BackendError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
    return EXIT_USAGE
