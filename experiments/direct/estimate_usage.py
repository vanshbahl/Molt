#!/usr/bin/env python3
"""Estimate what arms A and B would use on the Claude plan. No model is called and no test suite is run.

A scripted player drives the real tool loop over the pinned development
checkouts and makes the edits of the hand-written reference patches. Message
sizes are therefore real; the number of replies is an assumption, and a real
model may need more. Test results are placeholders of the largest size the
loop allows for a failure.

    .venv/bin/python experiments/direct/estimate_usage.py --cache DIR          # write usage_estimate.json
    .venv/bin/python experiments/direct/estimate_usage.py --cache DIR --check  # fail if it is out of date

DIR is the --cache of experiments/reuse/run_reuse.py, which makes the checkouts.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "experiments")]

import run_claude_pilot as pilot  # noqa: E402

from molt.baselines.base import may_edit, source_scope  # noqa: E402
from molt.baselines.direct_llm import SYSTEM_PROMPT, DirectArm, DirectBudget, DirectContext  # noqa: E402
from molt.baselines.exemplar import Exemplar, split_packet  # noqa: E402
from molt.inference.prompts import initial_turns  # noqa: E402

HERE = Path(__file__).resolve().parent
EXPERIMENTS = HERE.parent
BENCH = ROOT / "benchmarks" / "pyjwt-1-to-2"
MIGRATION = "pyjwt-1-to-2"
OUT = HERE / "usage_estimate.json"
PROBE = EXPERIMENTS / "probes" / "results" / "claude_conversation_20261223.json"
SDK_LINE = "You are a Claude agent, built on Anthropic's Claude Agent SDK."  # the CLI's own first system block
# List prices in USD per million tokens. ``pilot_basis`` checks that they reproduce both recorded pilot calls.
PRICES = {"input": 4.0, "cache_write": 8.0, "cache_read": 0.2, "output": 20.0}
BUDGET = DirectBudget()


def pilot_basis() -> dict:
    """Characters per token from the measured pilot, and a check of the list prices against it."""
    path, = (EXPERIMENTS / "measured_runs").glob("pyjwt_claude_pilot_*.json")
    run = json.loads(path.read_text(encoding="utf-8"))
    packet = pilot.load_markdown_packet(EXPERIMENTS / "pilot_evidence_packet.md", EXPERIMENTS / "rule_schema.json", migration_id=MIGRATION)
    chars = len(pilot.SYSTEM_PROMPT) + len(initial_turns(packet)[0]["text"]) + cli_chars()
    for rep in run["replicates"]:
        result = json.loads((path.parent / rep["raw_path"]).read_text(encoding="utf-8"))["response"]["raw_response"]
        used = result["result"]["usage"]
        cost = (used["input_tokens"] * PRICES["input"] + used["cache_creation_input_tokens"] * PRICES["cache_write"]
                + used["cache_read_input_tokens"] * PRICES["cache_read"] + used["output_tokens"] * PRICES["output"]) / 1e6
        if abs(cost - result["list_price_equivalent_usd"]) > 1e-6:
            raise SystemExit(f"the list prices do not reproduce {rep['raw_path']}: {cost} instead of {result['list_price_equivalent_usd']}")
    tokens = run["replicates"][0]["usage"]["prompt_tokens"]
    return {"pilot_run": run["run_id"], "characters": chars, "prompt_tokens": tokens, "characters_per_token": round(chars / tokens, 3)}


def cli_chars() -> int:
    return len(SDK_LINE) + json.loads(PROBE.read_text(encoding="utf-8"))["characters_added_by_the_cli"]


def edits(patch: str) -> list:
    """One edit_file action per hunk, with the hunk's context lines to make the old text unique."""
    out, path = [], None
    for chunk in re.split(r"(?m)^(?=diff --git |--- |@@ )", patch):
        if chunk.startswith("--- "):
            path = re.search(r"(?m)^\+\+\+ b/(\S+)", chunk)[1]
        elif chunk.startswith("@@ "):
            lines = [line for line in chunk.split("\n")[1:] if line and not line.startswith("\\")]
            old, new = ("\n".join(line[1:] for line in lines if line[0] in keep) for keep in (" -", " +"))
            out.append({"tool": "edit_file", "path": path, "old": old, "new": new})
    return out


class Player:
    """Replays prepared replies and counts what each request would hold."""

    append_only = True

    def __init__(self, replies: list, chars_per_token: float):
        self.replies, self.ratio, self.previous, self.calls = list(replies), chars_per_token, 0, []

    def generate(self, system, turns, *, purpose):
        reply = json.dumps({"actions": self.replies.pop(0)})
        prompt = round((cli_chars() + len(system) + sum(len(t["text"]) for t in turns)) / self.ratio)
        usage = {"prompt_tokens": prompt, "cached_prompt_tokens": self.previous, "output_tokens": round(len(reply) / self.ratio), "thinking_tokens": 0}
        self.calls.append(usage)
        self.previous = prompt
        return {"text": reply, "usage": usage}


def groups(items: list, size: int) -> list:
    return [items[i:i + size] for i in range(0, len(items), size)]


def players(repo: Path, manifest: dict, patch: str) -> dict:
    changes = edits(patch)
    changed = list(dict.fromkeys(e["path"] for e in changes))
    related = [p for p in source_scope(repo) if may_edit(p, manifest) and "jwt" in (repo / p).read_text(encoding="utf-8", errors="replace")]
    read = lambda paths: [{"tool": "read_file", "path": p} for p in paths]
    look, test, finish = [{"tool": "list_files"}, {"tool": "search", "text": "jwt"}], {"tool": "run_tests"}, {"tool": "finish", "summary": "done"}
    one_by_one = [[e] for e in changes]
    return {
        # reads only what must change, edits everything at once, tests once
        "short": [look, *groups(read(changed), 8), *groups(changes, 7)[:-1], [*groups(changes, 7)[-1], test], [finish]],
        # one action per reply, tests first, reads every production file that mentions jwt
        "long": [[look[0]], [look[1]], [test], *[[r] for r in read(related)], *one_by_one, [test], [finish]],
    }


def play(arm: str, manifest: dict, checkout: Path, replies: list, contexts: dict, ratio: float) -> dict:
    player, results = Player(replies, ratio), []

    def run_tests(patch):
        results.append(patch)
        failing = not patch
        return {"status": "test_failure" if failing else "success", "stages": [
            {"name": "tests", "status": "fail" if failing else "pass", "stdout_tail": "x" * BUDGET.max_result_chars}]}

    with tempfile.TemporaryDirectory(prefix="molt-estimate-") as tmp:
        repo = Path(tmp) / "repo"
        shutil.copytree(checkout, repo, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        result = DirectArm(arm, player, {MIGRATION: contexts[arm]}, budget=BUDGET).run(manifest, repo, replicate=1, run_tests=run_tests)
    transcript = json.loads(result.artifacts["transcript.json"])
    errors = [r for entry in transcript for r in entry["results"] if r.startswith("error:")]
    if errors:
        raise SystemExit(f"{manifest['repo_id']}: the scripted player made a wrong move: {errors[0]}")
    fresh = sum(c["prompt_tokens"] - c["cached_prompt_tokens"] for c in player.calls)
    cached = sum(c["cached_prompt_tokens"] for c in player.calls)
    output = sum(c["output_tokens"] for c in player.calls)
    price = lambda cached_at: round((fresh * PRICES["cache_write"] + cached * cached_at + output * PRICES["output"]) / 1e6, 3)
    return {"replies": len(player.calls), "ended": result.provenance["method_status"], "largest_prompt_tokens": player.calls[-1]["prompt_tokens"],
            "new_input_tokens": fresh, "cached_input_tokens": cached, "output_tokens": output,
            "list_price_equivalent_usd": price(PRICES["cache_read"]), "list_price_equivalent_usd_without_cache_hits": price(PRICES["cache_write"])}


def estimate(cache: Path) -> dict:
    basis = pilot_basis()
    ratio = basis["characters_per_token"]
    shared, example = split_packet((EXPERIMENTS / "repair" / "evidence_packet_wide.md").read_text(encoding="utf-8"))
    contexts = {"A": DirectContext(shared), "B": DirectContext(shared, Exemplar(example))}
    runs = []
    for path in sorted((BENCH / "manifests").glob("*.json")):
        manifest = json.loads(path.read_text(encoding="utf-8"))
        checkout = cache / manifest["repo_id"]
        if not (checkout / ".git").is_dir():
            raise SystemExit(f"{checkout} is missing; run experiments/reuse/run_reuse.py --scope wide --check --cache DIR first")
        patch = (BENCH / "reference_patches" / f"{manifest['repo_id']}.patch").read_text(encoding="utf-8")
        for style, replies in players(checkout, manifest, patch).items():
            runs += [{"repo_id": manifest["repo_id"], "arm": arm, "player": style, **play(arm, manifest, checkout, replies, contexts, ratio)}
                     for arm in ("A", "B")]
    totals = {}
    for style in ("short", "long"):
        chosen = [r for r in runs if r["player"] == style]
        totals[style] = {"runs": len(chosen), **{k: round(sum(r[k] for r in chosen), 3) for k in (
            "replies", "new_input_tokens", "cached_input_tokens", "output_tokens", "list_price_equivalent_usd",
            "list_price_equivalent_usd_without_cache_hits")}}
    # The most one run can hold: a full context, resent with every reply.
    full = round((cli_chars() + len(SYSTEM_PROMPT) + BUDGET.max_context_chars) / ratio)
    worst = round((full * PRICES["cache_write"] + full * (BUDGET.max_requests - 1) * PRICES["cache_read"]
                   + BUDGET.max_requests * 8192 * PRICES["output"]) / 1e6, 2)
    return {
        "schema": "molt.direct_usage_estimate.v1", "status": "estimate; no model was called and nothing was measured",
        "task": "wide PyJWT task with the wide evidence packet v0.1.0",
        "assumptions": ["the number of replies is scripted, not observed", "a failed test run returns the maximum of 12,000 characters",
                        "thinking tokens are 0, as in the pilot", "source code has as many characters per token as the pilot prompt",
                        "every earlier turn is read from the cache; the second price assumes the opposite",
                        "list prices are equivalents reported by the CLI, not charges, and do not say what share of the plan is used"],
        "basis": basis, "list_prices_usd_per_million_tokens": PRICES,
        "one_run_upper_bound": {"replies": BUDGET.max_requests, "context_tokens": full, "list_price_equivalent_usd": worst},
        "one_pass_over_the_development_repositories": totals, "runs": runs,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cache", required=True, type=Path)
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)
    data = estimate(args.cache.resolve())
    text = json.dumps(data, indent=2) + "\n"
    for r in data["runs"]:
        print(f"{r['repo_id']:12} {r['arm']} {r['player']:5} {r['replies']:3} replies, {r['new_input_tokens']:6} new + {r['cached_input_tokens']:7} cached input, "
              f"{r['output_tokens']:5} output, ${r['list_price_equivalent_usd']:.3f} (${r['list_price_equivalent_usd_without_cache_hits']:.3f} uncached), {r['ended']}")
    print(json.dumps(data["one_pass_over_the_development_repositories"], indent=1), data["one_run_upper_bound"], data["basis"])
    if args.check:
        same = OUT.is_file() and OUT.read_text(encoding="utf-8") == text
        print(f"{OUT.name} is {'current' if same else 'STALE'}")
        return 0 if same else 1
    OUT.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
