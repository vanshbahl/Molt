"""Rule validation: JSON Schema (structural) + semantic checks, then typing.

Validation is two-layered and both layers must pass before the engine sees a
rule:

1. ``structural_errors``: the canonical JSON Schema
   (``experiments/rule_schema.json``, shipped as ``molt/rule_schema.json``;
   ``rule_schema_v3.json`` and ``rule_schema_v4.json`` for bundles that declare those versions).
2. ``semantic_errors``: cross-field rules JSON Schema cannot express
   (DOCS/RULE_SPEC.md section 5).

``load_rule`` returns a typed :class:`~molt.models.RuleBundle` or raises
:class:`RuleValidationError` carrying every issue found.
"""

from __future__ import annotations

import hashlib
import json
import keyword
import re
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Optional, Union

from jsonschema import Draft202012Validator

from .models import (
    Abstain,
    ArgumentEdit,
    SCHEMA_VERSION,
    SCHEMA_VERSION_3,
    SCHEMA_VERSION_4,
    WITH_V3_OPERATIONS,
    ChangeImport,
    MoveFlagIntoDict,
    RemoveResultMethod,
    RenameSymbol,
    ReplaceCall,
    RuleBundle,
    TypedValue,
)


@dataclass(frozen=True)
class Issue:
    path: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}: {self.message}"


class RuleValidationError(ValueError):
    def __init__(self, issues):
        self.issues = list(issues)
        super().__init__("; ".join(str(i) for i in self.issues))


_SCHEMA_FILES = {SCHEMA_VERSION: "rule_schema.json", SCHEMA_VERSION_3: "rule_schema_v3.json",
                 SCHEMA_VERSION_4: "rule_schema_v4.json"}


def load_schema(version: str = SCHEMA_VERSION) -> dict:
    text = resources.files("molt").joinpath(_SCHEMA_FILES[version]).read_text(encoding="utf-8")
    return json.loads(text)


@lru_cache(maxsize=None)
def _validator(version: str) -> Draft202012Validator:
    schema = load_schema(version)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _path(parts) -> str:
    out = "$"
    for p in parts:
        out += f"[{p}]" if isinstance(p, int) else f".{p}"
    return out


def _leaf_errors(err) -> list:
    """Reduce a oneOf failure to the errors of the branch its discriminator selected."""
    if not err.context:
        return [err]
    branches = {}
    for sub in err.context:
        branches.setdefault(sub.relative_schema_path[0], []).append(sub)
    selected = [errs for errs in branches.values() if not any(e.validator == "const" for e in errs)]
    if len(selected) == 1:
        out = []
        for sub in selected[0]:
            out.extend(_leaf_errors(sub))
        return out
    return [err]


def structural_errors(data, version: Optional[str] = None) -> list:
    """Check against ``version``, or against the version the bundle declares."""
    issues = []
    if version is None:
        declared = data.get("schema_version") if isinstance(data, dict) else None
        version = declared if declared in WITH_V3_OPERATIONS else SCHEMA_VERSION  # anything else fails v2's own check
    for err in _validator(version).iter_errors(data):
        for leaf in _leaf_errors(err):
            message = leaf.message
            if leaf.validator == "oneOf":
                message = "does not match any allowed variant (check 'kind'/'type' and its fields)"
            issues.append(Issue(_path(leaf.absolute_path), message))
    return sorted(set(issues), key=lambda i: (i.path, i.message))


# --------------------------------------------------------------------------
# Semantic layer
# --------------------------------------------------------------------------

_BOUND = re.compile(r"(<=|>=|<|>|==)\s*([0-9]+(?:\.[0-9]+)*)")


def _version_tuple(v: str) -> tuple:
    return tuple(int(x) for x in v.split("."))


def _bounds(spec: str):
    lower = upper = None
    for opr, ver in _BOUND.findall(spec):
        v = _version_tuple(ver)
        if opr in (">=", ">", "=="):
            lower = v if lower is None else max(lower, v)
        if opr in ("<", "<=", "=="):
            upper = v if upper is None else min(upper, v)
    return lower, upper


def _edit_keywords(edit: dict) -> list:
    """Keywords an edit reads or writes."""
    kws = [edit["keyword"]]
    if edit["kind"] == "move_keyword_into_dict":
        kws.append(edit["dict_keyword"])
    if edit["kind"] == "rename_keyword":
        kws.append(edit["new_keyword"])
    return kws


_IDENTIFIER_FIELDS = (
    "qualified_old_name", "qualified_new_name", "target_call", "old_module", "new_module", "name", "new_name",
    "old_arg_name", "new_arg_name", "arg_name", "trigger_keyword", "when_keyword_absent",
    "keyword", "dict_keyword", "method", "unless_argument_false",
)


def _reserved_words(raw: dict, fields) -> list:
    """``(field, word)`` for name components that are Python keywords."""
    return [(f, part) for f in fields if f in raw for part in raw[f].split(".") if keyword.iskeyword(part)]


def _symbol_flow(op: dict) -> tuple:
    """``(symbol the operation looks for, symbol it leaves behind or None)``."""
    if op["op"] == "rename_symbol":
        return op["qualified_old_name"], op["qualified_new_name"]
    if op["op"] == "change_import":
        return f"{op['old_module']}.{op['name']}", f"{op['new_module']}.{op.get('new_name', op['name'])}"
    return op["target_call"], None


def _keyword_flow(op: dict) -> tuple:
    """``(keywords a call operation takes away, keywords it leaves behind)``."""
    kind = op["op"]
    if kind == "rename_argument":
        return {op["old_arg_name"]}, {op["new_arg_name"]}
    if kind == "remove_argument":
        return {op["arg_name"]}, set()
    if kind == "add_argument":
        return set(), {op["arg_name"]}
    if kind == "move_flag_into_dict":
        return {op["keyword"]}, {op["dict_keyword"]}
    taken, left = set(), set()
    if kind == "replace_call":
        for edit in op["argument_edits"]:
            (left if edit["kind"] == "add_keyword" else taken).add(edit["keyword"])
            left.update(edit[k] for k in ("dict_keyword", "new_keyword") if k in edit)
    return taken, left


def _ordering_errors(ops: list, v3: bool = False) -> list:
    """Pairs of operations whose combination is not idempotent or never runs.

    Operations run once, in order. If a later one produces what an earlier one
    looks for, a second application would change the code again; if an earlier
    one removes what a later one looks for, the later one is dead.
    """
    issues = []
    for j, later in enumerate(ops):
        for earlier in ops[:j]:
            path = f"$.operations[{j}]"
            sought, moved_to = _symbol_flow(earlier)
            later_sought, later_moved_to = _symbol_flow(later)
            both_renames = earlier["op"] == later["op"] == "rename_symbol"  # reported as chains/duplicates already
            if v3 and moved_to is not None and later_sought.startswith(sought + "."):
                issues.append(Issue(path, f"targets {later_sought!r}, but operation {earlier['id']!r} has already renamed {sought!r}"))
            if moved_to is not None and later_sought == sought and not both_renames:
                issues.append(Issue(path, f"targets {sought!r}, which operation {earlier['id']!r} has already replaced"))
            if later_moved_to is not None and later_moved_to == sought and not both_renames:
                issues.append(Issue(path, f"produces {sought!r}, which the earlier operation {earlier['id']!r} looks for; "
                                          "applying the bundle twice would change code again"))
            if moved_to is not None or later_moved_to is not None or sought != later_sought:
                continue
            if earlier["op"] == later["op"] == "remove_result_method":
                issues.append(Issue(path, f"{sought!r} already has a remove_result_method; their order would matter"))
            taken, left = _keyword_flow(earlier)
            later_taken, later_left = _keyword_flow(later)
            # The moved flag's position holds another argument in the new signature. An operation that
            # adds a keyword does not know which signature a call uses, so it could pass one twice.
            if later["op"] == "move_flag_into_dict" and (left - {later["dict_keyword"]}) & set(later["positional_parameters"]):
                issues.append(Issue(path, f"operation {earlier['id']!r} adds an argument of {sought!r} that a call may already pass by position"))
                continue
            if earlier["op"] == "move_flag_into_dict" and (later_taken or later_left):
                issues.append(Issue(path, f"changes arguments of {sought!r} that operation {earlier['id']!r} has already decided on; "
                                          "put it before that operation"))
                continue
            # An operation abstains where a keyword it writes to is already present. Once a later
            # one takes that keyword away, a second run would no longer abstain (and add_argument
            # would add it again). An add_keyword edit is a no-op there, so it does not count.
            added = {e["keyword"] for e in earlier.get("argument_edits", ()) if e["kind"] == "add_keyword"}
            clash = (taken & later_left) | ((left - added) & later_taken)
            if clash:
                issues.append(Issue(path, f"keyword {sorted(clash)[0]!r} of {sought!r} is undone or produced again after operation "
                                          f"{earlier['id']!r}; applying the bundle twice would change code again"))
    return issues


def semantic_errors(data: dict) -> list:
    issues = []
    applies = data["applies_to"]
    ops = data["operations"]

    if applies["old_version_range"].replace(" ", "") == applies["new_version_range"].replace(" ", ""):
        issues.append(Issue("$.applies_to", "old and new version ranges are identical"))
    old_lo, old_hi = _bounds(applies["old_version_range"])
    new_lo, _ = _bounds(applies["new_version_range"])
    if old_hi is not None and new_lo is not None and new_lo < old_hi:
        issues.append(Issue("$.applies_to", "new_version_range overlaps old_version_range"))

    seen_ids = set()
    renamed_from = {}
    call_triggers = {}
    import_module = applies.get("import_module")

    for i, op in enumerate(ops):
        p = f"$.operations[{i}]"
        if op["id"] in seen_ids:
            issues.append(Issue(p + ".id", f"duplicate operation id {op['id']!r}"))
        seen_ids.add(op["id"])
        kind = op["op"]

        names = [op[k] for k in ("qualified_old_name", "qualified_new_name", "target_call") if k in op]
        for f, word in _reserved_words(op, _IDENTIFIER_FIELDS):
            issues.append(Issue(f"{p}.{f}", f"{word!r} is a Python keyword, not a usable name"))
        for word in filter(keyword.iskeyword, op.get("positional_parameters", ())):
            issues.append(Issue(f"{p}.positional_parameters", f"{word!r} is a Python keyword, not a usable name"))
        for j, edit in enumerate(op.get("argument_edits", [])):
            for f, word in _reserved_words(edit, ("keyword", "dict_keyword", "new_keyword")):
                issues.append(Issue(f"{p}.argument_edits[{j}].{f}", f"{word!r} is a Python keyword, not a usable name"))

        if kind == "change_import":
            names.append(op["old_module"])  # new_module may live elsewhere: that is the point
        if import_module:
            for n in names:
                if n.split(".")[0] != import_module:
                    issues.append(Issue(p, f"{n!r} is outside applies_to.import_module {import_module!r}"))

        if kind == "rename_symbol":
            old, new = op["qualified_old_name"], op["qualified_new_name"]
            if old == new:
                issues.append(Issue(p, "qualified_old_name equals qualified_new_name"))
            if old.rsplit(".", 1)[0] != new.rsplit(".", 1)[0]:
                issues.append(Issue(p, "rename_symbol may only rename the final component; use change_import to move modules"))
            if old in renamed_from:
                issues.append(Issue(p, f"{old!r} is already renamed by operation {renamed_from[old]!r}"))
            renamed_from[old] = op["id"]

        elif kind == "change_import":
            if (op["old_module"], op["name"]) == (op["new_module"], op.get("new_name", op["name"])):
                issues.append(Issue(p, "change_import does not change anything"))

        elif kind == "rename_argument":
            if op["old_arg_name"] == op["new_arg_name"]:
                issues.append(Issue(p, "old_arg_name equals new_arg_name"))

        elif kind == "replace_call":
            touched = []
            sources = []
            for j, edit in enumerate(op["argument_edits"]):
                ep = f"{p}.argument_edits[{j}]"
                kws = _edit_keywords(edit)
                if len(set(kws)) != len(kws):
                    issues.append(Issue(ep, "edit reads and writes the same keyword"))
                for kw in kws:
                    if kw in touched:
                        issues.append(Issue(ep, f"keyword {kw!r} is touched by more than one edit"))
                touched.extend(kws)
                if edit["kind"] == "add_keyword":
                    if edit["keyword"] == op["trigger_keyword"]:
                        issues.append(Issue(ep, "add_keyword cannot add the trigger keyword (the trigger must already be present)"))
                else:
                    sources.append(edit["keyword"])
            for kw in sorted(set(sources) & set(op.get("positional_parameters", ()))):
                issues.append(Issue(f"{p}.positional_parameters", f"{kw!r} would be missed where it is passed by position; use move_flag_into_dict"))
            if op["trigger_keyword"] not in sources:
                issues.append(Issue(p, "trigger_keyword must be the keyword of a move/rename/remove edit"))

        elif kind == "move_flag_into_dict":
            for f in ("keyword", "dict_keyword"):
                if op[f] not in op["positional_parameters"]:
                    issues.append(Issue(f"{p}.{f}", f"{op[f]!r} is not listed in positional_parameters"))
            if op["keyword"] == op["dict_keyword"]:
                issues.append(Issue(p, "keyword equals dict_keyword"))

        elif kind == "abstain" and "unless_argument_false" in op:
            flag = op["unless_argument_false"]
            if flag not in op.get("positional_parameters", ()):
                issues.append(Issue(f"{p}.unless_argument_false", f"{flag!r} is not listed in positional_parameters"))
            follower = ops[i + 1] if i + 1 < len(ops) else {}
            if follower.get("op") != "move_flag_into_dict" or (follower["target_call"], follower["keyword"]) != (op["target_call"], flag):
                issues.append(Issue(f"{p}.unless_argument_false", f"the next operation must be the move_flag_into_dict for {flag!r} of the same "
                                                                  "call; otherwise an exempted call could end up neither changed nor flagged"))

        if kind == "abstain" and "positional_parameters" in op and op.get("when_keyword_absent") not in op["positional_parameters"]:
            issues.append(Issue(f"{p}.positional_parameters", "must list when_keyword_absent"))

        if kind in ("replace_call", "rename_argument", "remove_argument", "move_flag_into_dict"):
            trigger = op.get("trigger_keyword") or op.get("old_arg_name") or op.get("arg_name") or op.get("keyword")
            key = (op["target_call"], trigger)
            if key in call_triggers:
                issues.append(Issue(p, f"conflicts with operation {call_triggers[key]!r} (same call and trigger keyword)"))
            call_triggers[key] = op["id"]

    signatures = {op["target_call"]: op["positional_parameters"] for op in ops if "positional_parameters" in op}
    for i, op in enumerate(ops):
        known = signatures.get(op.get("target_call"))
        if known is None or op["op"] in ("remove_argument", "remove_result_method"):
            continue
        if op.get("positional_parameters", known if op["op"] == "abstain" and "when_keyword_absent" not in op else None) != known:
            issues.append(Issue(f"$.operations[{i}].positional_parameters",
                                f"must be the same in every operation on {op['target_call']!r} that looks at its arguments"))

    for old, op_id in renamed_from.items():
        for op in ops:
            if op["op"] == "rename_symbol" and op["qualified_new_name"] == old:
                issues.append(Issue("$.operations", f"rename chain through {old!r} is order-dependent"))
    issues.extend(_ordering_errors(ops, data["schema_version"] in WITH_V3_OPERATIONS))
    return issues


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def canonical_json(data: dict) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def rule_sha256(data: dict) -> str:
    return hashlib.sha256(canonical_json(data).encode("utf-8")).hexdigest()


def validate_rule(data) -> list:
    """Return every issue (structural first; semantic only if structure is valid)."""
    if not isinstance(data, dict):
        return [Issue("$", "rule must be a JSON object")]
    issues = structural_errors(data)
    if issues:
        return issues
    return semantic_errors(data)


def _typed_value(raw):
    return None if raw is None else TypedValue(type=raw["type"], value=raw.get("value"))


def _edit(raw: dict, literal_containers: bool) -> ArgumentEdit:
    return ArgumentEdit(
        kind=raw["kind"],
        keyword=raw["keyword"],
        dict_keyword=raw.get("dict_keyword"),
        dict_key=raw.get("dict_key"),
        when_dict_exists=raw.get("when_dict_exists", "merge"),
        new_keyword=raw.get("new_keyword"),
        value=_typed_value(raw.get("value")),
        literal_containers=literal_containers,
    )


def _operation(raw: dict, literal_containers: bool = False):
    kind = raw["op"]
    positions = tuple(raw.get("positional_parameters", ()))
    if kind == "rename_symbol":
        return RenameSymbol(raw["id"], raw["qualified_old_name"], raw["qualified_new_name"])
    if kind == "change_import":
        return ChangeImport(raw["id"], raw["old_module"], raw["new_module"], raw["name"], raw.get("new_name"))
    if kind == "replace_call":
        edits = tuple(_edit(e, literal_containers) for e in raw["argument_edits"])
        return ReplaceCall(raw["id"], raw["target_call"], raw["trigger_keyword"], edits, positional_parameters=positions)
    if kind == "rename_argument":
        edit = ArgumentEdit(kind="rename_keyword", keyword=raw["old_arg_name"], new_keyword=raw["new_arg_name"])
        return ReplaceCall(raw["id"], raw["target_call"], raw["old_arg_name"], (edit,), op=kind, positional_parameters=positions)
    if kind == "remove_argument":
        edit = ArgumentEdit(kind="remove_keyword", keyword=raw["arg_name"], literal_containers=literal_containers)
        return ReplaceCall(raw["id"], raw["target_call"], raw["arg_name"], (edit,), op=kind)
    if kind == "add_argument":
        edit = ArgumentEdit(kind="add_keyword", keyword=raw["arg_name"], value=_typed_value(raw["value"]))
        return ReplaceCall(raw["id"], raw["target_call"], None, (edit,), op=kind, positional_parameters=positions)
    if kind == "remove_result_method":
        return RemoveResultMethod(raw["id"], raw["target_call"], raw["method"], tuple(raw["allowed_arguments"]))
    if kind == "move_flag_into_dict":
        return MoveFlagIntoDict(raw["id"], raw["target_call"], raw["keyword"], positions,
                                raw["dict_keyword"], raw["dict_key"])
    if kind == "abstain":
        return Abstain(raw["id"], raw["target_call"], raw["reason"], raw.get("when_keyword_absent"),
                       positions, raw.get("unless_argument_false"))
    raise AssertionError(f"unreachable: schema admitted unknown op {kind!r}")


def parse_rule(data) -> RuleBundle:
    issues = validate_rule(data)
    if issues:
        raise RuleValidationError(issues)
    applies = data["applies_to"]
    return RuleBundle(
        bundle_id=data["bundle_id"],
        bundle_version=data["bundle_version"],
        library=applies["library"],
        import_module=applies.get("import_module"),
        old_version_range=applies["old_version_range"],
        new_version_range=applies["new_version_range"],
        operations=tuple(_operation(o, data["schema_version"] == SCHEMA_VERSION_4) for o in data["operations"]),
        sha256=rule_sha256(data),
    )


def load_rule(source: Union[str, Path, dict]) -> RuleBundle:
    if isinstance(source, dict):
        return parse_rule(source)
    try:
        data = json.loads(Path(source).read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
        raise RuleValidationError([Issue("$", f"invalid JSON: {exc}")]) from exc
    except OSError as exc:
        raise RuleValidationError([Issue("$", f"cannot read rule file: {exc.strerror or exc}")]) from exc
    return parse_rule(data)


