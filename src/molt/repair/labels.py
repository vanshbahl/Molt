"""Sites that a person has to decide, from a ``molt.site_labels.v1`` file.

Protocol section 5 (0.13.0): a declared abstention on one of these sites does
not void a verified success. Nothing here is shown to a model.
"""

from __future__ import annotations

import difflib
import json
from pathlib import Path
from typing import Iterable, Union

from ..inference.evidence import require_development_path

SCHEMA = "molt.site_labels.v1"


def load_human_decisions(path: Union[str, Path], migration_id: str) -> dict:
    """``{repo_id: ((file, line), ...)}`` for every labelled repository, including those with no such site."""
    data = json.loads(require_development_path(path, "site labels").read_text(encoding="utf-8"))
    if data.get("schema") != SCHEMA or data.get("migration_id") != migration_id:
        raise ValueError(f"{path}: not a {SCHEMA} file for {migration_id!r}")
    out = {}
    for repo_id, labels in data["repositories"].items():
        sites = labels["human_decision"]
        if any(s["expected"] != "abstained" for s in sites):
            raise ValueError(f"{path}: {repo_id}: a human_decision site must be labelled 'abstained'")
        out[repo_id] = tuple((s["file"], s["line"]) for s in sites)
    return out


def lines_moved(before: str, after: str) -> bool:
    """Whether an edit added or removed a line, so that later line numbers no longer match the original file."""
    opcodes = difflib.SequenceMatcher(None, before.splitlines(), after.splitlines(), autojunk=False).get_opcodes()
    return any(a2 - a1 != b2 - b1 for _, a1, a2, b1, b2 in opcodes)


def excused_abstentions(sites: list, human_decisions: Iterable[tuple], moved_files: Iterable[str]) -> list:
    """The recorded abstentions that protocol section 5 rule 5 excuses.

    Every record on the labelled line must come from an ``abstain`` operation. An
    edit operation that gave up there is a site the rule failed to handle, not a
    decision it handed over. There is one label per call, so a line with more
    flagged calls than labels is not excused. The engine records line numbers as
    they were when an operation ran, so nothing is excused in ``moved_files``.
    """
    places, moved, out = list(human_decisions), set(moved_files), []
    for place in sorted(set(places)):
        here = [s for s in sites if (s["file"], s["line"]) == place]
        declared = all(s["op"] == "abstain" and s["decision"] == "abstained" for s in here)
        if place[0] not in moved and declared and len({s["column"] for s in here}) <= places.count(place):
            out += here
    return out
