#!/usr/bin/env python3
"""Build evidence_packet_django.md by the fixed rule of protocol section 24, term 3. No client code is read.

Copied unchanged: every "Features removed in ..." section of the 4.0, 4.1 and 4.2 release notes in the 4.2.16 source
release. Read from the two installed versions: the signatures of the callables those sections name. Written by hand:
the task statement and the notes on the rule language, which are about Molt and not about Django.

    python3 experiments/repair/second_sweep/build_packet.py --sdist Django-4.2.16.tar.gz --old PYTHON --new PYTHON [--check]

PYTHON is an interpreter that has Django 3.2.25 (--old) or 4.2.16 (--new), and psycopg2-binary 2.9.10, without which
django.contrib.postgres cannot be imported. django_probe.py creates both environments, without psycopg2.
"""
import argparse
import hashlib
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PACKET = HERE / "evidence_packet_django.md"
VERSION = "0.1.0"
OLD, NEW = "3.2.25", "4.2.16"
SDIST_SHA256 = "6f1616c2786c408ce86ab7e10f792b8f15742f7b7b7460243929cb371e7f1dad"  # as published by PyPI
RELEASES = ("4.0", "4.1", "4.2")
# Where a name that the text does not qualify is looked up, after the module or class named before it in the same item.
PUBLIC = ("django.db.models", "django.forms", "django.http", "django.test")

SIGNATURES = r"""
import functools, importlib, inspect, json, re, sys, warnings
warnings.simplefilter("ignore")
import django
from django.conf import settings
settings.configure(); django.setup()

def find(dotted):
    parts = dotted.split(".")
    for i in range(len(parts) - 1, 0, -1):
        try:
            value = importlib.import_module(".".join(parts[:i]))
        except ModuleNotFoundError as exc:
            if not ".".join(parts[:i]).startswith(exc.name or "?"):
                sys.exit("install " + exc.name)
            continue
        for part in parts[i:]:
            if not hasattr(value, part):
                return "absent"
            value = getattr(value, part)
        if not callable(value):
            return "not callable"
        try:
            if isinstance(value, type) and str(inspect.signature(value)) == "(*args, **kwargs)":
                value = functools.partial(value.__init__, None)  # a decorator or __new__ hides what the class takes
            return "(" + re.sub(r" at 0x[0-9a-f]+", "", str(inspect.signature(value)))[1:]
        except (TypeError, ValueError):
            return "no signature"
    return "absent"

print(json.dumps([django.get_version(), {name: find(name) for name in json.load(sys.stdin)}]))
"""

TASK = """## Task

Produce **one JSON migration rule bundle** for the following frozen task. An engine applies it to many repositories.

### Dependency change

- Library: Django
- Old version: 3.2 (verified against 3.2.25)
- New (target) version: 4.2 (verified against 4.2.16)
- Source: the Django release notes, https://docs.djangoproject.com/en/4.2/releases/

### In-scope edit sites

Python code that worked on Django 3.2 and fails on 4.2 because of a removal or change listed below. An error from
Django's own system check is a failure too. The code must keep the behaviour it had on 3.2. Cover every listed item
that can occur in a project's Python code and that the rule language can fix. All Python files except tests are read,
including generated ones such as migrations.

### Sites that need a person

If the right replacement depends on a decision the code does not show, abstain on the call.

### Out of scope

- Anything the sections below do not list, including features that are only deprecated in 4.2.
- Templates, settings values, SQL, shell commands and documentation.
"""

LANGUAGE = """## Output format

Respond with **only** one JSON object that validates against the Molt rule schema `molt.rule.v4`
(the full JSON Schema is appended after this packet). The envelope for this task is fixed:

```json
{
  "schema_version": "molt.rule.v4",
  "bundle_id": "django-3-2-to-4-2",
  "bundle_version": "0.1.0",
  "applies_to": {"library": "Django", "import_module": "django",
                 "old_version_range": ">=3.2,<4.0", "new_version_range": ">=4.2,<5.0"},
  "operations": []
}
```

Fill `operations`, at most 32, using only the schema's primitives:

- `rename_symbol` changes the last component of a dotted name, in imports and in uses. The name stays in its module.
- `change_import` moves a name to `new_module` in `from ... import` statements, and renames it if `new_name` is given.
  `new_module` may be outside the library. Uses through the module, such as `module.name`, are flagged, not edited.
- `rename_argument`, `add_argument` and `remove_argument` change one keyword of every call to `target_call`.
  `add_argument` skips calls that already pass the argument. `remove_argument` drops only values without side effects.
- `replace_call` applies several keyword edits to one call, all or none. `trigger_keyword` selects the calls.
- `move_flag_into_dict` replaces a boolean argument, wherever it is passed, by an entry in a dict argument.
- `remove_result_method` drops a method call on a function's result.
- `abstain` marks calls for a person. `when_keyword_absent` limits it to calls without that argument.
- `positional_parameters` is the **old** signature's parameter order. The engine does not know signatures, so without
  it an argument passed by position is not seen. Only `rename_argument`, `add_argument`, `replace_call`,
  `move_flag_into_dict` and `abstain` accept it. If one of them lists it for a call, the others must list the same.
  `replace_call` may not list an argument that it renames or removes. `remove_argument` sees keywords only.
- Names are matched as the code imports them. If code can import a name from two modules, one operation covers only one
  of them.
- Operations run in order, each on the output of the one before. No operation may use a name that an earlier one has
  renamed or moved, and no operation may produce a name that an earlier one looks for.
- Where a name may be the target but an edit is unsafe or the name is ambiguous, the engine leaves the code alone and
  flags the site. Methods of objects whose type the file does not show are neither changed nor flagged.
- A flagged site is unfinished work, and a repository with one does not count as migrated, unless an `abstain`
  operation flagged it and a person really has to decide there.

Every operation needs a unique lowercase `id`. Values are typed literals such as
`{"type": "bool", "value": false}`, never code strings. `description` and `reason` are ignored by the engine.
"""


def removal_sections(archive: tarfile.TarFile) -> dict:
    """Release -> the text of its "Features removed in ..." section, or None if the notes have none."""
    found = {}
    for release in RELEASES:
        text = archive.extractfile(f"Django-{NEW}/docs/releases/{release}.txt").read().decode("utf-8")
        titles = [m for m in re.finditer(r"^(\S.*)\n(={3,})$", text, re.MULTILINE)]
        removed = [i for i, m in enumerate(titles) if m.group(1).startswith("Features removed in")]
        if len(removed) > 1:
            raise SystemExit(f"{release}: more than one removal section")
        found[release] = None
        if removed:
            i = removed[0]
            found[release] = text[titles[i].start(): titles[i + 1].start() if i + 1 < len(titles) else len(text)].strip("\n")
    return found


def named(section: str) -> list:
    """For each literal in the section that looks like a name, the dotted names it may stand for, best first."""
    names = []
    for item in re.split(r"\n\* ", section)[1:]:
        scope = None
        for literal in re.findall(r"``([^`]+)``", item):
            name = literal[:-2] if literal.endswith("()") else literal
            if not re.fullmatch(r"[A-Za-z_]\w*(\.\w+)*", name):
                continue
            if name.startswith("django."):
                scope = name.rsplit(".", 1)[0]
                names.append([name])
            else:
                names.append([f"{module}.{name}" for module in ([scope] if scope else []) + list(PUBLIC)])
    return names


def signatures(python: Path, version: str, names: list) -> dict:
    done = subprocess.run([str(python), "-c", SIGNATURES], input=json.dumps(names), capture_output=True, text=True, check=True, timeout=120)
    found, table = json.loads(done.stdout)
    if found != version:
        raise SystemExit(f"{python} has Django {found}, not {version}")
    return table


def build(sdist: Path, old: Path, new: Path) -> str:
    if hashlib.sha256(sdist.read_bytes()).hexdigest() != SDIST_SHA256:
        raise SystemExit("the source release is not the pinned one")
    with tarfile.open(sdist) as archive:
        sections = removal_sections(archive)
        licence = archive.extractfile(f"Django-{NEW}/LICENSE").read().decode("utf-8").strip()
    groups = [group for text in sections.values() if text for group in named(text)]
    candidates = list(dict.fromkeys(name for group in groups for name in group))
    default_length = subprocess.run(
        [str(old), "-c", "from django.utils.crypto import get_random_string as g; print(len(g()))"],
        capture_output=True, text=True, check=True, timeout=60).stdout.strip()
    before, after = signatures(old, OLD, candidates), signatures(new, NEW, candidates)
    rows = []
    found = (next((name for name in group if before[name] not in ("absent", "not callable")), None) for group in groups)
    for name in dict.fromkeys(name for name in found if name):
        rows.append(f"{name}\n    {OLD}: {before[name]}\n    {NEW}: {after[name]}")
    missing = [r for r, text in sections.items() if text is None]
    body = "\n".join([
        TASK,
        "## What the release notes list as removed",
        "",
        f"Complete sections, unchanged, from the source of the notes (reStructuredText). The notes of {', '.join(missing)} have no such section."
        if missing else "Complete sections, unchanged, from the source of the notes (reStructuredText).",
        "",
        *[f"````text\n{text}\n````\n" for text in sections.values() if text],
        "## Signatures",
        "",
        "Read from the two installed versions, for the callables that the sections name. `absent` means that the name does not",
        "exist there. A name that still exists may behave differently. `<object object>` is an internal marker for an argument",
        f"that was not given; `get_random_string()` then returned {default_length} characters.",
        "",
        "```text",
        *rows,
        "```",
        "",
        LANGUAGE.rstrip("\n"),
    ])
    header = (f"# Django 3.2→4.2 evidence packet v{VERSION}\n\n"
              "**Status: draft, waiting for the operator's approval. No model has seen it.** Written by [build_packet.py](build_packet.py)\n"
              "by the rule in [protocol §24](../../protocol.md), before any client code was read; do not edit it by hand. The runner\n"
              "appends [rule_schema_v4.json](../../rule_schema_v4.json).\n\n"
              "Everything between the two horizontal rules is the literal packet content.\n")
    footer = ("\n**Packet ends above this line.** The packet's author chose Django after the PyJWT null and had written probe rules for\n"
              "some of these removals ([django_probe.py](django_probe.py)). The task statement and language notes are theirs; they\n"
              "name no Django API.\n\n"
              f"The quoted sections come from Django {NEW} (source release SHA-256 `{SDIST_SHA256}`) under this licence:\n\n"
              f"```text\n{licence}\n```\n")
    return f"{header}\n---\n\n{body}\n\n---\n{footer}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sdist", type=Path, required=True)
    parser.add_argument("--old", type=Path, required=True)
    parser.add_argument("--new", type=Path, required=True)
    parser.add_argument("--check", action="store_true", help="compare with the stored packet instead of writing it")
    args = parser.parse_args()
    text = build(args.sdist, args.old, args.new)
    if args.check:
        same = PACKET.read_text(encoding="utf-8") == text
        print("unchanged" if same else "DIFFERENT")
        return 0 if same else 1
    PACKET.write_text(text, encoding="utf-8")
    print(f"wrote {PACKET.name}: {len(text)} characters")
    return 0


if __name__ == "__main__":
    sys.exit(main())
