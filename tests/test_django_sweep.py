"""The material for the Django repair sweep (protocol section 24): packet, safety fixtures and reference rule. No Django is needed."""

import copy
import hashlib
import importlib.util
import json
import re
from pathlib import Path

import pytest

from molt.engine import transform_source
from molt.inference.evidence import load_markdown_packet
from molt.repair.controller import RepairController
from molt.repair.fixtures import load_safety_fixtures
from molt.schema import parse_rule, validate_rule

ROOT = Path(__file__).resolve().parents[1]
SWEEP = ROOT / "experiments/repair/second_sweep"
FIXTURES = load_safety_fixtures(SWEEP / "django_safety_fixtures.json")
RULE = json.loads((ROOT / "migrations/django-3-2-to-4-2/rule.json").read_text())
PACKET = load_markdown_packet(SWEEP / "evidence_packet_django.md", ROOT / "experiments/rule_schema_v4.json", migration_id="django-3-2-to-4-2")
spec = importlib.util.spec_from_file_location("build_packet", SWEEP / "build_packet.py")
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


def failed(edit=lambda by_id, ops: None) -> set:
    rule = copy.deepcopy(RULE)
    edit({o["id"]: o for o in rule["operations"]}, rule["operations"])
    parsed = parse_rule(rule)  # once: validating the schema for every fixture is slow
    return {f.fixture_id for f in FIXTURES
            if transform_source(f.source, parsed, f.fixture_id)[0] not in (f.source, f.expected, *f.also_accepted)}


def test_the_fixtures_are_the_frozen_ones():
    path = SWEEP / "django_safety_fixtures.json"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == path.with_suffix(".sha256").read_text().split()[0]


def test_the_reference_rule_makes_every_expected_edit_but_one():
    """It leaves fields.jsonb.JSONField alone: generated migrations use it as an attribute, where the engine can only flag it."""
    for f in FIXTURES:
        result = RepairController._run_fixture(RULE, f)
        assert result["passed"], (f.fixture_id, result["actual"])
        assert f.expected is None or (result["actual"] == f.expected) == (f.fixture_id != "postgres-jsonb-model-field"), f.fixture_id


@pytest.mark.parametrize("only", [o["id"] for o in RULE["operations"] if not o["id"].endswith("null-boolean-field")])  # alone, it loses null
def test_a_rule_that_covers_one_item_is_incomplete_but_not_unsafe(only):
    assert failed(lambda by_id, ops: ops.__setitem__(slice(None), [by_id[only]])) == set()


def nullable_everywhere(by_id, ops):
    """The rename first and null= after it is refused by validation; without the rename it is valid and unsafe."""
    ops.remove(by_id["null-boolean-field"])
    by_id["null-boolean-null"].update(target_call="django.db.models.BooleanField")


UNSAFE = {
    "field loses null": (lambda b, o: o.remove(b["null-boolean-null"]), "null-boolean-field"),
    "every BooleanField becomes nullable": (nullable_everywhere, "other-boolean-fields"),
    "regular expression read as a path": (lambda b, o: b["url-to-re-path"].update(new_name="path"), "url-is-a-regex"),
    "short secret": (lambda b, o: b["random-string-length"].update(value={"type": "int", "value": 5}), "random-string-default-length"),
    "length given twice": (lambda b, o: b["random-string-length"].pop("positional_parameters"), "random-string-default-length"),
    "lazy string becomes eager": (lambda b, o: b["ugettext-lazy"].update(qualified_new_name="django.utils.translation.gettext"), "ugettext-lazy"),
    "form field from the model module": (lambda b, o: b["postgres-form-json-field"].update(new_module="django.db.models"), "postgres-form-json-field"),
    "allowed addresses dropped": (lambda b, o: o.__setitem__(o.index(b["email-allowlist"]), {
        "op": "remove_argument", "id": "x", "target_call": "django.core.validators.EmailValidator", "arg_name": "whitelist"}), "email-allowlist"),
    "wrong quoting": (lambda b, o: b["urlquote"].update(new_name="quote_plus"), "urlquote"),
}


@pytest.mark.parametrize("name", UNSAFE)
def test_an_unsafe_rule_fails(name):
    edit, fixture_id = UNSAFE[name]
    assert fixture_id in failed(edit)


def test_the_packet_is_the_recorded_one_and_asks_for_v4():
    assert PACKET.rule_schema_version == "molt.rule.v4"
    assert PACKET.hashes()["body_sha256"] in (ROOT / "experiments/protocol.md").read_text()


def test_the_hand_written_packet_text_names_no_django_api():
    """Everything about Django comes from the release notes or the two installed versions."""
    text = builder.TASK + builder.LANGUAGE
    assert text.strip() and builder.TASK in PACKET.body and builder.LANGUAGE.strip() in PACKET.body
    assert not re.findall(r"django\.\w+", text.replace("docs.djangoproject.com", ""))
    names = {n.rsplit(".", 1)[1] for o in RULE["operations"] for k in ("qualified_old_name", "qualified_new_name", "target_call") if k in o for n in [o[k]]}
    names |= {o[k] for o in RULE["operations"] for k in ("name", "new_name", "arg_name") if k in o}
    assert not {n for n in names if re.search(rf"\b{n}\b", text)}


def test_the_table_shows_the_renamed_keyword_and_only_what_the_notes_name():
    table = PACKET.body.split("## Signatures")[1].split("## Output format")[0]
    old, new = re.search(r"EmailValidator\n(.*)\n(.*)", table).groups()
    assert "whitelist" in old and "allowlist" in old and "whitelist" not in new and "allowlist" in new
    assert "django.forms.NullBooleanField" not in table and "django.db.models.NullBooleanField" in table


def test_what_the_packet_says_about_positional_parameters_is_true():
    call = {"target_call": "django.a.f"}
    accept = {"rename_argument": {"old_arg_name": "a", "new_arg_name": "c"}, "add_argument": {"arg_name": "b", "value": {"type": "none"}},
              "replace_call": {"trigger_keyword": "a", "argument_edits": [{"kind": "rename_keyword", "keyword": "a", "new_keyword": "c"},
                                                                       {"kind": "add_keyword", "keyword": "b", "value": {"type": "none"}}]},
              "move_flag_into_dict": {"keyword": "a", "dict_keyword": "b", "dict_key": "x"}, "abstain": {"when_keyword_absent": "a", "reason": "r"}}
    refuse = {"remove_argument": {"arg_name": "a"}, "remove_result_method": {"method": "m", "allowed_arguments": []}}
    for op, fields in {**accept, **refuse}.items():
        rule = {**RULE, "operations": [{"op": op, "id": "x", **call, **fields, "positional_parameters": ["b"] if op == "replace_call" else ["a", "b"]}]}
        assert bool(validate_rule(rule)) == (op in refuse), op
        assert (f"`{op}`" in builder.LANGUAGE.split("Only `rename_argument`")[1].split("accept it")[0] or op == "rename_argument") == (op in accept)


def test_names_are_looked_up_beside_the_name_before_them():
    section = "Features removed in 9\n=====\n\n* ``django.a.old()`` and ``other()`` are removed.\n\n* ``Thing(x=1)`` is gone, ``Field`` too.\n"
    names = builder.named(section)
    assert names[0] == ["django.a.old"] and names[1][0] == "django.a.other" and names[2] == [f"{m}.Field" for m in builder.PUBLIC]
