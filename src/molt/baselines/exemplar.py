"""Arm B's single development exemplar (experiments/protocol.md section 18)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

from ..benchmark.dataset import SPLIT_SEED
from ..benchmark.records import order_key, sha256_text
from .base import make_patch, patch_files

MAX_CHARS = 8000
CONTEXT_LINES = 5


@dataclass(frozen=True)
class Exemplar:
    """The frozen text and everything needed to trace it."""

    text: str
    provenance: dict = field(default_factory=dict)

    @property
    def sha256(self) -> str:
        return sha256_text(self.text)


def select_exemplar_source(migration_id: str, candidates: Iterable[Mapping], site_classes: Sequence[str]) -> dict:
    """Pick the development repository whose manual migration becomes the exemplar.

    Candidates need ``partition``, ``family_id``, ``verified`` and
    ``site_classes``. Among verified ones, in seeded hash order, the first with
    the widest coverage of the in-scope site classes wins.
    """
    candidates = list(candidates)
    foreign = [c.get("repo_id") for c in candidates if c.get("partition") != "development"]
    if foreign:
        raise ValueError(f"exemplar candidates must be development repositories: {foreign}")
    usable = [c for c in candidates if c.get("verified") is True]
    if not usable:
        raise ValueError("no development repository has a verified manual reference migration")
    wanted = set(site_classes)
    ordered = sorted(usable, key=lambda c: order_key(SPLIT_SEED, migration_id, c["family_id"]))
    return dict(max(ordered, key=lambda c: len(wanted & set(c["site_classes"]))))  # max keeps the first of equals


def cap_patch(patch: str, limit: int = MAX_CHARS) -> tuple:
    """Drop whole trailing hunks until the patch fits. Returns ``(text, dropped)``."""
    if limit <= 0:
        raise ValueError("limit must be positive")
    pieces, header = [], ""
    for chunk in re.split(r"(?m)^(?=diff --git |--- a/|--- /dev/null|@@ )", patch):
        if chunk.startswith("@@ "):
            pieces.append((header, chunk))
        elif chunk.startswith("diff --git "):
            header = chunk
        elif chunk:
            header = header + chunk if header.startswith("diff --git ") and "\n--- " not in header else chunk
    kept, last = "", None
    for i, (head, hunk) in enumerate(pieces):
        extra = (head if head != last else "") + hunk
        if len(kept) + len(extra) > limit:
            return kept, len(pieces) - i
        kept, last = kept + extra, head
    return kept, 0


def build_exemplar(before: Mapping[str, bytes], after: Mapping[str, bytes], *, repo_id: str, commit_sha: str,
                   preparation_minutes=None, limit: int = MAX_CHARS) -> Exemplar:
    """Render the manual reference migration as one patch with five context lines.

    The hunks show the code before and after the change, so no separate listing
    is added. Truncation is recorded; preparation time stays None if unknown.
    """
    text, dropped = cap_patch(make_patch(before, after, context=CONTEXT_LINES), limit)
    if not text:
        raise ValueError("no hunk of the reference migration fits the exemplar limit")
    return Exemplar(text, {
        "repo_id": repo_id, "commit_sha": commit_sha, "paths": patch_files(text), "content_sha256": sha256_text(text),
        "hunks_dropped": dropped, "preparation_minutes": preparation_minutes,
    })


def split_packet(packet: str) -> tuple:
    """Split a rule-generation evidence packet into ``(shared evidence, exemplar)``.

    Direct arms get the same facts without the two parts that do not apply to
    them: the rule-bundle task sentence with its output format, and the frozen
    exemplar, which only Arm B may see.
    """
    parts = packet.split("\n---\n")
    body = parts[1] if len(parts) == 3 else packet
    sections = re.split(r"(?m)^(?=## )", body.strip("\n") + "\n")
    shared, exemplar = [], []
    for section in sections:
        title = section.split("\n", 1)[0]
        if title.startswith("## Frozen development exemplar") or title.strip() == "## Example":
            exemplar.append(section)
        elif title.startswith("## Output format"):
            continue
        elif title.strip() == "## Task":
            start = section.find("\n### ")
            if start < 0:
                raise ValueError("the packet's task section has no subsections")
            shared.append("## Migration facts\n" + section[start:])
        elif section.strip():
            shared.append(section)
    if len(exemplar) != 1 or not any(s.startswith("## Migration facts") for s in shared):
        raise ValueError("the packet does not have the expected task and exemplar sections")
    return "".join(shared).strip("\n") + "\n", exemplar[0].strip("\n") + "\n"
