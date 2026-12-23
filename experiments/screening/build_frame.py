#!/usr/bin/env python3
"""List possible PyJWT 1->2 client repositories from GitHub's API, before any screening.

Only counts and file hashes are printed or stored, never code: whoever writes
rules must not see code that may become held out. Old API use is found with
text patterns, not with Molt's engine, because no method outcome may influence
which repositories are chosen (ROADMAP Phase 6). Read-only; needs a signed-in `gh`.

    build_frame.py search WORKDIR              # about 6 minutes; resumes if stopped
    build_frame.py look WORKDIR [SECONDS]      # in seeded hash order; resumes if stopped
    build_frame.py exposed WORKDIR             # file hashes of the repositories the author has read
    build_frame.py write WORKDIR               # writes frame.json next to this file
"""

from __future__ import annotations

import base64
import collections
import hashlib
import json
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SEED = "20260924:pyjwt-1-to-2"
MANIFESTS = Path(__file__).resolve().parents[2] / "benchmarks/pyjwt-1-to-2/manifests"
QUERIES = [f"{q} language:python" for q in (
    "\"jwt.encode\" \"decode('utf-8')\"", "\"jwt.encode\" \"decode('ascii')\"", '"jwt.encode" ").decode()"', '"import jwt" "verify=False"',
    '"except jwt.ExpiredSignature:"', '"jwt.decode" "verify_expiration"', '"jwt.decode" "verify=True"', '"from jwt import ExpiredSignature"')]
ALIAS = r"(?:ExpiredSignature|InvalidAudience|InvalidIssuer)\b"
SITES = {
    "exception_alias": rf"\bjwt\.(?:exceptions\.)?{ALIAS}|from jwt(?:\.exceptions)? import [^\n]*\b{ALIAS}",
    "verify_expiration": r"\bverify_expiration\s*=",
    "verify_flag": r"\bjwt\.decode\([^#]{0,200}?\bverify\s*=",
    "encode_decode": r"\bjwt\.encode\([^#]{0,300}?\)\s*\.decode\(",
}
IMPORTS_JWT = re.compile(r"^\s*(import jwt|from jwt)\b", re.M)
VENDORED = re.compile(r"(^|/)(site-packages|node_modules|vendor|venv|env|\.venv)/")
TEST_FILE = re.compile(r"(^|/)(test_[^/]*|[^/]*_test|tests)\.py$")
TEST_PATH = re.compile(r"(^|/)tests?(/|$)|test_|_test\.py")
DEPENDENCIES = re.compile(r"(^|/)(requirements[^/]*\.txt|setup\.py|setup\.cfg|Pipfile\.lock|poetry\.lock|pyproject\.toml)$")
# Read by the rule's author, so never held out. Copies are dropped by repository name or by shared files.
EXPOSED = {n.lower() for n in (
    "Styria-Digital/django-rest-framework-jwt", "jpadilla/django-rest-framework-jwt", "flavors/django-graphql-jwt", "python-social-auth/social-core",
    "Pr0Ger/PyAPNs2", "FroggyTaipei/froggy-service", "ahopkins/sanic-jwt", "jazzband/djangorestframework-simplejwt", "mattupstate/flask-jwt",
    "openedx/edx-drf-extensions", "vimalloy/flask-jwt-extended")}


def gh(*args):
    done = subprocess.run(["gh", "api", *args], capture_output=True, text=True, timeout=60)
    return json.loads(done.stdout) if done.returncode == 0 and done.stdout else None


def search(work: Path) -> None:
    path = work / "hits.json"
    out = json.loads(path.read_text()) if path.exists() else {"done": [], "files": {}}
    for q in QUERIES:
        for page in range(1, 6):
            if f"{q}|{page}" in out["done"]:
                continue
            found = gh("-X", "GET", "search/code", "-f", f"q={q}", "-f", "per_page=100", "-f", f"page={page}")
            time.sleep(6.5)  # code search allows 10 requests a minute
            if found is None:
                time.sleep(30)
                continue
            for item in found["items"]:
                if not item["repository"]["fork"]:
                    out["files"].setdefault(item["repository"]["full_name"], {})[item["path"]] = item["sha"]
            out["done"].append(f"{q}|{page}")
            path.write_text(json.dumps(out))
            if len(found["items"]) < 100:
                break
    print(len(out["files"]), "repositories")


def look_at(repo: str, paths) -> dict:
    meta = gh(f"repos/{repo}")
    if not meta or meta.get("fork"):
        return {"repo": repo, "skip": "unavailable or fork"}
    tree = gh(f"repos/{repo}/git/trees/{meta['default_branch']}?recursive=1")
    if not tree:
        return {"repo": repo, "skip": "no tree"}
    files = {e["path"]: e["sha"] for e in tree["tree"] if e["type"] == "blob" and not VENDORED.search(e["path"])}
    tests = [p for p in files if TEST_FILE.search(p)]
    own = [p for p in paths if p in files and not TEST_PATH.search(p)]
    sites = collections.Counter()
    for p in own[:6] if tests else []:
        blob = gh(f"repos/{repo}/git/blobs/{files[p]}")
        text = base64.b64decode(blob["content"]).decode("utf-8", "replace") if blob else ""
        if IMPORTS_JWT.search(text):
            sites.update({k: len(re.findall(rx, text)) for k, rx in SITES.items()})
    return {"repo": repo, "tree_sha": tree["sha"], "license": (meta.get("license") or {}).get("spdx_id"), "stars": meta["stargazers_count"],
            "py_files": sum(p.endswith(".py") for p in files), "test_files": len(tests), "truncated": tree.get("truncated"),
            "has_requirements": any(DEPENDENCIES.search(p) for p in files), "blobs": [files[p] for p in own], "sites": dict(sites)}


def look(work: Path, seconds: float) -> None:
    files, path = json.loads((work / "hits.json").read_text())["files"], work / "repos.jsonl"
    seen = {json.loads(line)["repo"] for line in path.open()} if path.exists() else set()
    order = [r for r in sorted(files, key=lambda r: hashlib.sha256(f"{SEED}:{r.lower()}".encode()).hexdigest()) if r not in seen]
    start = time.time()

    def go(repo):
        try:
            return look_at(repo, files[repo])
        except Exception as exc:
            return {"repo": repo, "skip": f"{type(exc).__name__}"}

    with path.open("a") as out, ThreadPoolExecutor(6) as pool:
        for i in range(0, len(order), 24):
            if gh("rate_limit")["resources"]["core"]["remaining"] < 400 or time.time() - start > seconds:
                break
            out.writelines(json.dumps(r) + "\n" for r in pool.map(go, order[i:i + 24]))
            out.flush()


def families(rows: list) -> list:
    """Group repositories that share at least half of the smaller one's matching files (protocol section 16)."""
    groups: list = []
    for row in rows:
        blobs = set(row["blobs"])
        linked = [g for g in groups if any(2 * len(blobs & set(o["blobs"])) >= min(len(blobs), len(set(o["blobs"]))) for o in g)]
        groups = [g for g in groups if g not in linked] + [[r for g in linked for r in g] + [row]]
    return groups


def exposed(work: Path) -> None:
    """Hash of every Python file in the exposed repositories, today and at the commits pinned in the manifests."""
    pins = [json.loads(p.read_text()) for p in MANIFESTS.glob("*.json")]
    refs = [(repo, "HEAD") for repo in sorted(EXPOSED)] + [(re.sub(r"^https://github.com/|(\.git)?/?$", "", m["url"]), m["commit_sha"]) for m in pins]
    blobs, missing = set(), []
    for repo, ref in refs:
        tree = gh(f"repos/{repo}/git/trees/{ref}?recursive=1")
        if tree:
            blobs |= {e["sha"] for e in tree["tree"] if e["type"] == "blob" and e["path"].endswith(".py") and e.get("size", 0) > 200}
        else:
            missing.append(f"{repo}@{ref}")
    (work / "exposed.json").write_text(json.dumps({"blobs": sorted(blobs), "missing": missing}))
    print(len(blobs), "files;", "not available:", missing)


def is_copy_of_exposed(row: dict, exposed_blobs: set) -> bool:
    blobs = set(row["blobs"])
    return row["repo"].lower().split("/")[-1] in {n.split("/")[-1] for n in EXPOSED} or 2 * len(blobs & exposed_blobs) >= max(1, len(blobs))


def funnel(rows: list, exposed_blobs: frozenset = frozenset()) -> tuple:
    steps = [
        ("available and not a fork", lambda r: "skip" not in r),
        ("not read by the rule's author", lambda r: r["repo"].lower() not in EXPOSED),
        ("not a copy of a repository the author read", lambda r: not is_copy_of_exposed(r, exposed_blobs)),
        ("has test files", lambda r: r["test_files"] > 0),
        ("old API in its own code (text pattern)", lambda r: sum(r["sites"].values()) > 0),
        ("recognised licence", lambda r: r["license"] not in (None, "NOASSERTION")),
        ("declares its dependencies", lambda r: r["has_requirements"]),
    ]
    counts = {"looked at": len(rows)}
    for name, keep in steps:
        rows = [r for r in rows if keep(r)]
        counts[name] = len(rows)
    return counts, rows


def write(work: Path) -> None:
    hits = json.loads((work / "hits.json").read_text())["files"]
    known = json.loads((work / "exposed.json").read_text())
    counts, kept = funnel([json.loads(line) for line in (work / "repos.jsonl").open()], frozenset(known["blobs"]))
    groups = families(kept)
    counts["families"] = len(groups)
    classes = collections.Counter(k for g in groups for k in {k for r in g for k, n in r["sites"].items() if n})
    keys = ("repo", "tree_sha", "license", "stars", "py_files", "test_files", "sites")
    frame = {"schema": "molt.candidate_frame.v1", "migration_id": "pyjwt-1-to-2", "order": f"sha256({SEED}:<repo in lower case>)",
             "note": "Structural filter from file lists and text patterns. Nothing was installed or run; no repository is screened or admitted.",
             "search_queries": QUERIES, "repositories_found": len(hits), "funnel": counts, "families_with_site_class": dict(sorted(classes.items())),
             "families": [[{k: r[k] for k in keys} for r in g] for g in groups]}
    (Path(__file__).resolve().parent / "frame.json").write_text(json.dumps(frame, indent=1) + "\n")
    print(json.dumps({"found": len(hits), **counts, "classes": classes}, indent=1))


if __name__ == "__main__":
    command, workdir = sys.argv[1], Path(sys.argv[2])
    if command == "look":
        look(workdir, float(sys.argv[3]) if len(sys.argv) > 3 else float("inf"))
    else:
        {"search": search, "exposed": exposed, "write": write}[command](workdir)
