"""Frozen safety fixtures (``molt.safety_fixtures.v1``) for one migration task."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Union

from ..inference.evidence import require_development_path
from .controller import SafetyFixture

SCHEMA = "molt.safety_fixtures.v1"


def load_safety_fixtures(path: Union[str, Path]) -> tuple:
    """Every fixture in the file. ``source``, ``expected`` and each of ``also_accepted`` are lists of lines there."""
    data = json.loads(require_development_path(path, "safety fixtures").read_text(encoding="utf-8"))
    if data.get("schema") != SCHEMA:
        raise ValueError(f"{path}: schema is not {SCHEMA}")

    def text(lines):
        return None if lines is None else "".join(line + "\n" for line in lines)

    return tuple(
        SafetyFixture(fixture_id=f["fixture_id"], source=text(f["source"]), expected=text(f.get("expected")),
                      required=f.get("required", True), partition=data["partition"], must_flag=tuple(f.get("must_flag", ())),
                      also_accepted=tuple(text(lines) for lines in f.get("also_accepted", ())))
        for f in data["fixtures"]
    )
