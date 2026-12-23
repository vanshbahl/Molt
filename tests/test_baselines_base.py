import subprocess
from pathlib import Path

import pytest
from benchmark_support import manifest

from molt.baselines.base import changed_blocks, make_patch, may_edit, patch_files
from molt.baselines.exemplar import build_exemplar, cap_patch, select_exemplar_source, split_packet

ROOT = Path(__file__).resolve().parents[1]
CASES = {
    "plain": (b"a\nb\nc\n", b"a\nB\nc\n"),
    "no newline at end": (b"a\nb", b"a\nB"),
    "newline added": (b"a\nb", b"a\nb\n"),
    "crlf": (b"a\r\nb\r\n", b"a\r\nB\r\n"),
    "form feed": (b"a\x0cx\nb\n", b"a\x0cx\nB\n"),
    "not utf-8": (b"# \xe9\nb\n", b"# \xe9\nB\n"),
    "created": (None, b"new\n"),
    "deleted": (b"old\n", None),
    "insert at top": (b"a\n", b"x\na\n"),
}


@pytest.mark.parametrize("name", CASES)
def test_patches_apply_with_git(tmp_path, name):
    before, after = CASES[name]
    file = tmp_path / "pkg dir" / "m.py"
    file.parent.mkdir()
    if before is not None:
        file.write_bytes(before)
    (tmp_path / "keep.py").write_bytes(b"same\n")
    text = make_patch({"pkg dir/m.py": before, "keep.py": b"same\n"}, {"pkg dir/m.py": after, "keep.py": b"same\n"})
    subprocess.run(["git", "apply", "-"], cwd=tmp_path, input=text.encode("utf-8", "surrogateescape"), check=True, capture_output=True)
    assert (file.read_bytes() if file.exists() else None) == after
    assert patch_files(text) == ["pkg dir/m.py"]


def test_no_change_gives_no_patch():
    assert make_patch({"a.py": b"x"}, {"a.py": b"x"}) == "" and changed_blocks("") == []


@pytest.mark.parametrize("context", [0, 1, 3])
def test_changed_blocks_do_not_depend_on_context(context):
    before = "".join(f"{i}\n" for i in range(1, 21))
    after = before.replace("3\n4\n", "three\n", 1).replace("\n10\n", "\n10\nextra\n").replace("\n20\n", "\n")
    blocks = changed_blocks(make_patch({"m.py": before.encode()}, {"m.py": after.encode()}, context))
    assert [(b.old_line, b.old_count, b.before, b.after) for b in blocks] == [
        (3, 2, "3\n4", "three"), (10, 0, "", "extra"), (20, 1, "20", "")]


def test_blocks_survive_text_that_looks_like_a_header():
    blocks = changed_blocks(make_patch({"m.py": b"-- a/x\nb\n"}, {"m.py": b"++ b/x\nb\n"}))
    assert [(b.file, b.before, b.after) for b in blocks] == [("m.py", "-- a/x", "++ b/x")]


@pytest.mark.parametrize("path, allowed", [
    ("app/mod.py", True), ("app/deep/mod.py", True), ("other/mod.py", False), ("app/data.json", False),
    ("app/tests/helper.py", False), ("app/test_x.py", False), ("app/conftest.py", False), ("app/private/x.py", False),
])
def test_write_scope(path, allowed):
    assert may_edit(path, manifest(edit_denylist=["app/private/**"])) is allowed


# -- exemplar --------------------------------------------------------------


def test_exemplar_source_selection():
    def cand(family, classes, verified=True, partition="development"):
        return {"repo_id": family, "family_id": family, "site_classes": classes, "verified": verified, "partition": partition}

    pool = [cand("a", ["x"]), cand("b", ["x", "y"]), cand("c", ["x", "y"]), cand("d", ["x", "y", "z"], verified=False)]
    import hashlib
    first = min("bc", key=lambda f: hashlib.sha256(f"20260924:mig:{f}".encode()).hexdigest())
    assert select_exemplar_source("mig", pool, ["x", "y", "z"])["family_id"] == first
    with pytest.raises(ValueError, match="development"):
        select_exemplar_source("mig", [*pool, cand("h", ["x"], partition="held_out")], ["x"])
    with pytest.raises(ValueError, match="no development repository"):
        select_exemplar_source("mig", [pool[3]], ["x"])


def test_exemplar_drops_whole_hunks():
    before = "".join(f"line {i}\n" for i in range(100)).encode()
    after = before.replace(b"line 5\n", b"five\n").replace(b"line 50\n", b"fifty\n")
    full = make_patch({"m.py": before, "n.py": before}, {"m.py": after, "n.py": after}, 5)
    assert cap_patch(full) == (full, 0)
    capped, dropped = cap_patch(full, len(full) - 1)
    assert dropped == 1 and full.startswith(capped) and capped.count("@@ -") == 3
    ex = build_exemplar({"m.py": before}, {"m.py": after}, repo_id="synthetic", commit_sha="a" * 40)
    assert ex.provenance["preparation_minutes"] is None and ex.provenance["content_sha256"] == ex.sha256
    assert " line 0\n line 1\n" in ex.text and " line 10\n" in ex.text and " line 11\n" not in ex.text
    with pytest.raises(ValueError, match="fits"):
        build_exemplar({"m.py": before}, {"m.py": after}, repo_id="s", commit_sha="a", limit=10)


def test_packet_split_separates_the_exemplar():
    packet = (ROOT / "experiments" / "pilot_evidence_packet.md").read_text(encoding="utf-8")
    shared, exemplar = split_packet(packet)
    assert "jwt.ExpiredSignatureError" in shared and "Explicitly out of scope" in shared and "Negative / adversarial" in shared
    assert "def decode_token" not in shared and "def decode_token" in exemplar
    for text in ("JSON migration rule bundle", "Output format", "molt.rule.v2", "Packet ends above"):
        assert text not in shared
    with pytest.raises(ValueError):
        split_packet("## Task\n\nno exemplar\n")


def test_the_wide_packet_draft_gives_its_example_to_arm_b_only():
    shared, exemplar = split_packet((ROOT / "experiments/repair/evidence_packet_wide.md").read_text(encoding="utf-8"))
    assert "In-scope edit sites" in shared and "Sites that need a person" in shared and "Negative examples" in shared
    assert "def read(" not in shared and "def read(" in exemplar and "def make(" in exemplar
    for text in ("JSON migration rule bundle", "Output format", "molt.rule.v3", "move_flag_into_dict", "Packet ends above", "DRAFT"):
        assert text not in shared and text not in exemplar
