"""Rule schema: valid rules are accepted and typed; prohibited rules are rejected."""

import copy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from molt.models import ReplaceCall, RenameSymbol, TypedValue
from molt.schema import RuleValidationError, canonical_json, load_rule, load_schema, parse_rule, rule_sha256, validate_rule

REPO_ROOT = Path(__file__).resolve().parent.parent
RULE_PATH = REPO_ROOT / "migrations" / "pyjwt-1-to-2" / "rule.json"


def reference():
    return json.loads(RULE_PATH.read_text(encoding="utf-8"))


def test_packaged_schema_is_identical_to_registered_schema():
    registered = (REPO_ROOT / "experiments" / "rule_schema.json").read_bytes()
    packaged = (REPO_ROOT / "src" / "molt" / "rule_schema.json").read_bytes()
    assert packaged == registered, "src/molt/rule_schema.json drifted from experiments/rule_schema.json"


def test_schema_is_a_valid_draft_2020_12_schema():
    Draft202012Validator.check_schema(json.loads((REPO_ROOT / "experiments" / "rule_schema.json").read_text()))


def test_reference_rule_is_valid_and_typed():
    rule = load_rule(RULE_PATH)
    assert rule.bundle_id == "pyjwt-1-to-2-bounded"
    assert [op.op for op in rule.operations] == ["rename_symbol"] * 3 + ["replace_call", "abstain"]
    move = rule.operations[3]
    assert isinstance(move, ReplaceCall)
    edit = move.argument_edits[0]
    assert (edit.kind, edit.keyword, edit.dict_keyword, edit.dict_key) == (
        "move_keyword_into_dict", "verify_expiration", "options", "verify_exp")
    assert rule.modules() == {"jwt"}


def test_canonical_hash_ignores_key_order_and_whitespace():
    data = reference()
    reordered = json.loads(json.dumps(data, sort_keys=True, indent=7))
    assert rule_sha256(data) == rule_sha256(reordered)
    assert canonical_json(data) == canonical_json(reordered)


def test_single_edit_primitives_normalise_to_replace_call():
    data = reference()
    data["operations"] = [
        {"op": "rename_argument", "id": "a", "target_call": "jwt.decode", "old_arg_name": "verify", "new_arg_name": "verify_signature"},
        {"op": "remove_argument", "id": "b", "target_call": "jwt.decode", "arg_name": "verify_iat"},
        {"op": "add_argument", "id": "c", "target_call": "jwt.encode", "arg_name": "algorithm", "value": {"type": "str", "value": "HS256"}},
    ]
    ops = parse_rule(data).operations
    assert [(o.op, o.trigger_keyword, o.argument_edits[0].kind) for o in ops] == [
        ("rename_argument", "verify", "rename_keyword"),
        ("remove_argument", "verify_iat", "remove_keyword"),
        ("add_argument", None, "add_keyword"),
    ]
    assert ops[2].argument_edits[0].value == TypedValue("str", "HS256")


def mutate(fn):
    data = reference()
    fn(data)
    return data


INVALID = {
    "unknown_top_level_field": lambda d: d.update(extra=1),
    "missing_schema_version": lambda d: d.pop("schema_version"),
    "wrong_schema_version": lambda d: d.update(schema_version="molt.rule.v1"),
    "unknown_operation": lambda d: d["operations"].append({"op": "run_script", "id": "x", "script": "rm -rf /"}),
    "unknown_operation_field": lambda d: d["operations"][0].update(visitor="class V(cst.CSTTransformer): ..."),
    "missing_operation_id": lambda d: d["operations"][0].pop("id"),
    "raw_code_default_value": lambda d: d["operations"].append(
        {"op": "add_argument", "id": "x", "target_call": "jwt.decode", "arg_name": "leeway", "default_value": "__import__('os')"}),
    "raw_code_typed_value": lambda d: d["operations"].append(
        {"op": "add_argument", "id": "x", "target_call": "jwt.decode", "arg_name": "leeway", "value": {"type": "code", "value": "f()"}}),
    "mistyped_typed_value": lambda d: d["operations"].append(
        {"op": "add_argument", "id": "x", "target_call": "jwt.decode", "arg_name": "leeway", "value": {"type": "int", "value": "10"}}),
    "free_text_replace_call": lambda d: d["operations"].__setitem__(3, {
        "op": "replace_call", "id": "x", "target_qualified_call": "jwt.decode",
        "description": "Restructure verify_expiration into options", "captures": ["token", "key"]}),
    "replace_call_without_edits": lambda d: d["operations"][3].update(argument_edits=[]),
    "code_in_qualified_name": lambda d: d["operations"][0].update(qualified_old_name="jwt.x(__import__('os'))"),
    "single_component_qualified_name": lambda d: d["operations"][3].update(target_call="decode"),
    "path_specific_target": lambda d: d["operations"][3].update(target_call="app/auth.py:jwt.decode"),
    "empty_abstain_reason": lambda d: d["operations"][4].update(reason=""),
    "too_many_operations": lambda d: d.update(operations=[
        {"op": "abstain", "id": f"a{i}", "target_call": "jwt.decode", "reason": "r"} for i in range(33)]),
    "bad_version_range": lambda d: d["applies_to"].update(old_version_range="any old version"),
    # semantic layer
    "duplicate_ids": lambda d: d["operations"][1].update(id=d["operations"][0]["id"]),
    "rename_moves_module": lambda d: d["operations"][0].update(qualified_new_name="jwt.exceptions.ExpiredSignatureError"),
    "rename_to_itself": lambda d: d["operations"][0].update(qualified_new_name="jwt.ExpiredSignature"),
    "rename_chain": lambda d: d["operations"].append(
        {"op": "rename_symbol", "id": "chain", "qualified_old_name": "jwt.ExpiredSignatureError", "qualified_new_name": "jwt.Expired"}),
    "duplicate_rename": lambda d: d["operations"].append(dict(d["operations"][0], id="again")),
    "trigger_not_edited": lambda d: d["operations"][3].update(trigger_keyword="leeway"),
    "edit_touches_keyword_twice": lambda d: d["operations"][3]["argument_edits"].append(
        {"kind": "remove_keyword", "keyword": "verify_expiration"}),
    "conflicting_call_operations": lambda d: d["operations"].append(dict(d["operations"][3], id="dup-call")),
    "identical_version_ranges": lambda d: d["applies_to"].update(new_version_range=d["applies_to"]["old_version_range"]),
    "overlapping_version_ranges": lambda d: d["applies_to"].update(new_version_range=">=1.7,<3.0"),
    "outside_import_module": lambda d: d["operations"][0].update(
        qualified_old_name="os.ExpiredSignature", qualified_new_name="os.ExpiredSignatureError"),
    "change_import_outside_import_module": lambda d: d["operations"].append(
        {"op": "change_import", "id": "x", "old_module": "os", "new_module": "jwt", "name": "A"}),
    "change_import_no_op": lambda d: d["operations"].append(
        {"op": "change_import", "id": "x", "old_module": "jwt", "new_module": "jwt", "name": "A", "new_name": "A"}),
    "change_import_duplicate": lambda d: d["operations"].extend(
        {"op": "change_import", "id": f"x{m}", "old_module": "jwt", "new_module": m, "name": "A"} for m in ("b", "c")),
    "change_import_undone_by_later_operation": lambda d: d["operations"].extend([
        {"op": "change_import", "id": "x", "old_module": "jwt.b", "new_module": "jwt.c", "name": "A"},
        {"op": "change_import", "id": "y", "old_module": "jwt.a", "new_module": "jwt.b", "name": "A"}]),
    "change_import_of_renamed_symbol": lambda d: d["operations"].append(
        {"op": "change_import", "id": "x", "old_module": "jwt", "new_module": "other", "name": "ExpiredSignature"}),
    "call_operation_on_renamed_function": lambda d: d["operations"].insert(
        0, {"op": "rename_symbol", "id": "x", "qualified_old_name": "jwt.decode", "qualified_new_name": "jwt.decode2"}),
    "rename_feeds_an_earlier_call_operation": lambda d: d["operations"].append(
        {"op": "rename_symbol", "id": "x", "qualified_old_name": "jwt.decode1", "qualified_new_name": "jwt.decode"}),
    "keyword_reintroduced_by_later_operation": lambda d: d["operations"].append(
        {"op": "rename_argument", "id": "x", "target_call": "jwt.decode", "old_arg_name": "v", "new_arg_name": "verify_expiration"}),
    "renamed_argument_then_removed": lambda d: d["operations"].extend([
        {"op": "rename_argument", "id": "x", "target_call": "jwt.encode", "old_arg_name": "a", "new_arg_name": "b"},
        {"op": "remove_argument", "id": "y", "target_call": "jwt.encode", "arg_name": "b"}]),
    "merged_dict_then_removed": lambda d: d["operations"].append(
        {"op": "remove_argument", "id": "x", "target_call": "jwt.decode", "arg_name": "options"}),
    "argument_added_then_removed": lambda d: d["operations"].extend([
        {"op": "add_argument", "id": "x", "target_call": "jwt.encode", "arg_name": "a", "value": {"type": "none"}},
        {"op": "remove_argument", "id": "y", "target_call": "jwt.encode", "arg_name": "a"}]),
    "python_keyword_as_symbol": lambda d: d["operations"][0].update(qualified_new_name="jwt.class"),
    "python_keyword_as_module": lambda d: d["operations"].append(
        {"op": "change_import", "id": "x", "old_module": "jwt", "new_module": "a.async", "name": "A"}),
    "python_keyword_as_argument": lambda d: d["operations"][3]["argument_edits"][0].update(dict_keyword="lambda"),
}


@pytest.mark.parametrize("name", sorted(INVALID))
def test_prohibited_rules_are_rejected_before_execution(name):
    data = mutate(INVALID[name])
    issues = validate_rule(data)
    assert issues, f"{name} should be rejected"
    with pytest.raises(RuleValidationError):
        parse_rule(data)


def test_old_v1_free_text_bundle_is_rejected():
    legacy = {
        "bundle_id": "pyjwt-1-to-2-bounded", "bundle_version": "0.1.0",
        "applies_to": {"library": "pyjwt", "old_version_range": "<2.0", "new_version": ">=2.0"},
        "operations": [{"op": "replace_call", "target_qualified_call": "jwt.decode", "description": "..."}],
    }
    assert validate_rule(legacy)


def test_errors_name_the_offending_field():
    data = mutate(lambda d: d["operations"][3]["argument_edits"][0].update(dict_key="verify exp"))
    issues = validate_rule(data)
    assert any(i.path == "$.operations[3].argument_edits[0].dict_key" for i in issues), issues


def test_non_object_rule_rejected():
    assert validate_rule([1, 2]) and validate_rule("rule")


def test_invalid_json_file_rejected(tmp_path):
    bad = tmp_path / "rule.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(RuleValidationError):
        load_rule(bad)


def test_unreadable_rule_files_are_rejected_not_raised(tmp_path):
    binary = tmp_path / "rule.json"
    binary.write_bytes(b"\xff\xfe{}")
    for path in (binary, tmp_path / "missing.json", tmp_path):
        with pytest.raises(RuleValidationError):
            load_rule(path)


def test_operations_that_feed_later_ones_are_allowed():
    """Order-dependence is rejected only where it breaks idempotence or leaves an operation dead."""
    data = mutate(lambda d: d["operations"].extend([
        {"op": "rename_symbol", "id": "x", "qualified_old_name": "jwt.a", "qualified_new_name": "jwt.b"},
        {"op": "change_import", "id": "y", "old_module": "jwt", "new_module": "elsewhere", "name": "b"},
        {"op": "replace_call", "id": "z", "target_call": "jwt.decode", "trigger_keyword": "verify", "argument_edits": [
            {"kind": "move_keyword_into_dict", "keyword": "verify", "dict_keyword": "options", "dict_key": "verify_signature"}]},
        {"op": "replace_call", "id": "added", "target_call": "jwt.encode", "trigger_keyword": "t", "argument_edits": [
            {"kind": "remove_keyword", "keyword": "t"}, {"kind": "add_keyword", "keyword": "a", "value": {"type": "none"}}]},
        {"op": "remove_argument", "id": "removed", "target_call": "jwt.encode", "arg_name": "a"},
    ]))
    assert validate_rule(data) == []


def test_pydantic_rule_is_the_single_bounded_operation():
    rule = load_rule(REPO_ROOT / "migrations" / "pydantic-1-to-2" / "rule.json")
    assert [(o.op, o.qualified_old_name, o.qualified_new_name) for o in rule.operations] == [
        ("change_import", "pydantic.BaseSettings", "pydantic_settings.BaseSettings")]


def test_every_rule_json_in_repo_validates():
    """Every committed rule bundle must agree with the schema."""
    paths = sorted((REPO_ROOT / "migrations").glob("*/rule*.json"))
    assert RULE_PATH in paths
    for path in paths:
        assert validate_rule(json.loads(path.read_text(encoding="utf-8"))) == [], path


def test_rename_symbol_parts():
    rename = load_rule(RULE_PATH).operations[0]
    assert isinstance(rename, RenameSymbol)
    assert (rename.module, rename.old_attr, rename.new_attr) == ("jwt", "ExpiredSignature", "ExpiredSignatureError")


def test_typed_value_variants_accepted():
    for value in ({"type": "bool", "value": True}, {"type": "int", "value": -3},
                  {"type": "str", "value": "HS256"}, {"type": "none"}):
        data = copy.deepcopy(reference())
        data["operations"].append({"op": "add_argument", "id": "v", "target_call": "jwt.encode", "arg_name": "x", "value": value})
        assert validate_rule(data) == [], value


# --- molt.rule.v3 -----------------------------------------------------------

WIDE = REPO_ROOT / "migrations" / "pyjwt-1-to-2" / "rule_wide.json"


def wide():
    return json.loads(WIDE.read_text(encoding="utf-8"))


def test_v3_schema_is_packaged_and_only_adds_to_v2():
    registered = (REPO_ROOT / "experiments" / "rule_schema_v3.json").read_bytes()
    assert (REPO_ROOT / "src" / "molt" / "rule_schema_v3.json").read_bytes() == registered
    old, new = load_schema(), load_schema("molt.rule.v3")
    Draft202012Validator.check_schema(new)
    old_ops, new_ops = ({b["if"]["properties"]["op"]["const"]: b["then"] for b in s["$defs"]["operation"]["allOf"]} for s in (old, new))
    assert set(new_ops) - set(old_ops) == {"remove_result_method", "move_flag_into_dict"}
    added = {k: set(new_ops[k]["properties"]) - set(old_ops[k]["properties"]) for k in old_ops}
    positions = {"positional_parameters"}
    assert {k: v for k, v in added.items() if v} == {
        "abstain": positions | {"unless_argument_false"}, "replace_call": positions, "rename_argument": positions, "add_argument": positions}
    assert all(new_ops[k]["properties"][name] == old_ops[k]["properties"][name] and new_ops[k]["required"] == old_ops[k]["required"]
               for k in old_ops for name in old_ops[k]["properties"])


def test_every_v2_rule_is_also_a_v3_rule():
    assert validate_rule({**reference(), "schema_version": "molt.rule.v3"}) == []


def test_v2_rejects_the_v3_operations():
    issues = " ".join(map(str, validate_rule({**wide(), "schema_version": "molt.rule.v2"})))
    assert "move_flag_into_dict" in issues and "remove_result_method" in issues


V3_INVALID = {
    "flag not in the signature": lambda ops: ops[5].update(positional_parameters=["jwt", "key", "options"]),
    "dict not in the signature": lambda ops: ops[5].update(positional_parameters=["jwt", "key", "verify"]),
    "flag is the dict": lambda ops: ops[5].update(keyword="options"),
    "exemption without a move": lambda ops: ops.pop(5),
    "exemption after the move": lambda ops: ops.append(ops.pop(4)),
    "exemption for another flag": lambda ops: ops[4].update(unless_argument_false="key"),
    "exemption without positions": lambda ops: ops[4].pop("positional_parameters"),
    "positions without the keyword": lambda ops: ops[4].update(positional_parameters=["jwt", "key", "verify"]),
    "two moves of one flag": lambda ops: ops.append({**ops[5], "id": "again"}),
    "reserved method name": lambda ops: ops[6].update(method="class"),
    "options edited after the flag": lambda ops: ops.append(ops.pop(3)),
    "argument removed after the flag": lambda ops: ops.append(
        {"op": "remove_argument", "id": "x", "target_call": "jwt.decode", "arg_name": "algorithms"}),
    "something between exemption and move": lambda ops: ops.insert(5, ops.pop(3)),
    "different parameter orders": lambda ops: ops[4].update(positional_parameters=["jwt", "key", "algorithms", "verify", "options"]),
    "edit that ignores positions": lambda ops: ops[3].pop("positional_parameters"),
    "target inside a renamed module": lambda ops: ops.insert(0, {
        "op": "rename_symbol", "id": "x", "qualified_old_name": "jwt.api_jwt", "qualified_new_name": "jwt.api"}),
    "two result methods": lambda ops: ops.append({**ops[6], "id": "again", "method": "strip"}),
    "argument added after the flag": lambda ops: ops.append({
        "op": "add_argument", "id": "x", "target_call": "jwt.decode", "arg_name": "algorithms",
        "positional_parameters": ops[5]["positional_parameters"], "value": {"type": "str", "value": "HS256"}}),
    "positional argument added before the flag": lambda ops: ops.insert(4, {
        "op": "add_argument", "id": "x", "target_call": "jwt.decode", "arg_name": "algorithms",
        "positional_parameters": ops[5]["positional_parameters"], "value": {"type": "str", "value": "HS256"}}),
    "positional trigger of an edit": lambda ops: ops[3].update(
        trigger_keyword="verify", argument_edits=[{**ops[3]["argument_edits"][0], "keyword": "verify"}]),
    "keyword as a parameter name": lambda ops: [
        op.update(positional_parameters=["class", *op["positional_parameters"][1:]]) for op in ops if "positional_parameters" in op],
    "code as an argument": lambda ops: ops[6].update(allowed_arguments=[{"type": "code"}]),
}


@pytest.mark.parametrize("name", sorted(V3_INVALID))
def test_unusable_v3_rules_are_rejected(name):
    data = wide()
    V3_INVALID[name](data["operations"])
    assert validate_rule(data), name


def test_positional_options_are_merged_not_duplicated():
    from molt.engine import transform_source

    out, sites = transform_source("import jwt\njwt.decode(t, k, True, A, {'verify_iat': False}, verify_expiration=E)\n", load_rule(WIDE))
    assert out == "import jwt\njwt.decode(t, k, algorithms=A, options={'verify_iat': False, 'verify_exp': E})\n"
    assert {s.decision for s in sites} == {"changed"}


def test_missing_algorithms_exemption_covers_only_a_literal_false():
    from molt.engine import transform_source

    rule = load_rule(WIDE)
    flagged = {}
    for call in ("jwt.decode(t, k, False)", "jwt.decode(t, verify=False)", "jwt.decode(t, k)", "jwt.decode(t, k, V)", "jwt.decode(t, k, True)",
                 "jwt.decode(t, k, V, None)", "jwt.decode(t, k, algorithms=[])", "jwt.decode(t, k, True, A)", "jwt.decode(t, k, False, **o)", "jwt.decode(t, options={'verify_signature': False})"):
        sites = transform_source(f"import jwt\n{call}\n", rule)[1]
        flagged[call] = any(s.op_id == "decode-missing-algorithms" for s in sites)
    assert [c for c, f in flagged.items() if not f] == ["jwt.decode(t, k, False)", "jwt.decode(t, verify=False)", "jwt.decode(t, k, True, A)"]


# --- molt.rule.v4 -----------------------------------------------------------


def test_v4_schema_is_packaged_and_has_the_fields_of_v3():
    registered = (REPO_ROOT / "experiments" / "rule_schema_v4.json").read_bytes()
    assert (REPO_ROOT / "src" / "molt" / "rule_schema_v4.json").read_bytes() == registered
    old, new = load_schema("molt.rule.v3"), load_schema("molt.rule.v4")
    Draft202012Validator.check_schema(new)
    assert {k for k in new if new[k] != old[k]} == {"$id", "description", "properties"}
    assert {k for k in new["properties"] if new["properties"][k] != old["properties"][k]} == {"schema_version"}


def test_v4_applies_the_v3_rules_and_checks():
    assert validate_rule({**wide(), "schema_version": "molt.rule.v4"}) == []
    broken = wide()
    broken["operations"].append({"op": "add_argument", "id": "late", "target_call": "jwt.decode", "arg_name": "x", "value": {"type": "none"}})
    v3, v4 = (validate_rule({**broken, "schema_version": f"molt.rule.v{n}"}) for n in (3, 4))
    assert v3 and v3 == v4
