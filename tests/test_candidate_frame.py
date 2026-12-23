"""The candidate frame is a structural filter: no code, no exposed repositories, no engine."""

import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parents[1] / "experiments/screening"
spec = importlib.util.spec_from_file_location("build_frame", HERE / "build_frame.py")
bf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bf)
FRAME = json.loads((HERE / "frame.json").read_text())


def row(repo, blobs, **changes):
    return {"repo": repo, "blobs": blobs, "test_files": 1, "license": "MIT", "has_requirements": True, "sites": {"verify_flag": 1}, **changes}


def test_families_join_through_a_third_repository():
    groups = bf.families([row("a", ["1", "2"]), row("b", ["3", "4"]), row("c", ["5"]), row("d", ["2", "3"])])
    assert sorted(sorted(r["repo"] for r in g) for g in groups) == [["a", "b", "d"], ["c"]]


def test_funnel_drops_each_kind():
    rows = [row("ok", ["1"]), {"repo": "gone", "skip": "no tree"}, row("Pr0Ger/PyAPNs2", ["2"]), row("t", ["3"], test_files=0),
            row("s", ["4"], sites={}), row("l", ["5"], license=None), row("r", ["6"], has_requirements=False),
            row("someone/Django-REST-framework-jwt", ["7"]), row("renamed-copy", ["8", "9"]), row("one-shared-file", ["8", "10", "11"], license=None)]
    counts, kept = bf.funnel(rows, frozenset({"8"}))
    assert [r["repo"] for r in kept] == ["ok"] and list(counts.values()) == [10, 9, 8, 6, 5, 4, 2, 1]


def test_the_recorded_frame_is_consistent_and_holds_only_counts():
    repos = [r for g in FRAME["families"] for r in g]
    assert len(FRAME["families"]) == FRAME["funnel"]["families"] and len(repos) == FRAME["funnel"]["declares its dependencies"]
    assert not {r["repo"].lower().split("/")[-1] for r in repos} & {n.split("/")[-1] for n in bf.EXPOSED}
    assert all(set(r) == {"repo", "tree_sha", "license", "stars", "py_files", "test_files", "sites"} for r in repos)


def test_patterns_find_each_site_class_and_not_the_new_api():
    import re
    old = {"exception_alias": "except jwt.ExpiredSignature:", "verify_expiration": "jwt.decode(t, verify_expiration=False)",
           "verify_flag": "jwt.decode(t, k, verify=False)", "encode_decode": "jwt.encode(p,\n k).decode('utf-8')"}
    new = "except jwt.ExpiredSignatureError:\n jwt.decode(t, k, options={'verify_signature': False})\n jwt.encode(p, k)\n"
    for name, text in old.items():
        assert re.search(bf.SITES[name], text) and not re.search(bf.SITES[name], new), name
