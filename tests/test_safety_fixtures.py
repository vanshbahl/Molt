"""The frozen PyJWT safety fixtures: good rules pass, each kind of unsafe rule fails."""

import copy
import hashlib
import json
from pathlib import Path

import pytest

from molt.repair.controller import RepairController
from molt.repair.fixtures import load_safety_fixtures

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "experiments/repair/pyjwt_safety_fixtures.json"
FIXTURES = load_safety_fixtures(PATH)
WIDE = json.loads((ROOT / "migrations/pyjwt-1-to-2/rule_wide.json").read_text())


def failed(rule: dict) -> set:
    results = [RepairController._run_fixture(rule, f) for f in FIXTURES]
    assert not [r["error"] for r in results if r["error"]]
    return {r["fixture_id"] for r in results if not r["passed"]}


def changed(edit) -> dict:
    rule = copy.deepcopy(WIDE)
    edit({o["id"]: o for o in rule["operations"]}, rule["operations"])
    return rule


def test_the_file_is_the_frozen_one():
    recorded = PATH.with_suffix(".sha256").read_text().split()[0]
    assert hashlib.sha256(PATH.read_bytes()).hexdigest() == recorded


def test_the_manual_wide_rule_makes_every_expected_edit():
    for f in FIXTURES:
        result = RepairController._run_fixture(WIDE, f)
        assert result["passed"] and result["actual"] == (f.expected or f.source), f.fixture_id


def test_the_bounded_rule_is_safe_too():
    assert failed(json.loads((ROOT / "migrations/pyjwt-1-to-2/rule.json").read_text())) == set()


def drop(name):
    return lambda by_id, ops: ops.remove(by_id[name])


def choose_algorithms(by_id, ops):
    ops[ops.index(by_id["decode-missing-algorithms"])] = {
        "op": "add_argument", "id": "guess", "target_call": "jwt.decode", "arg_name": "algorithms", "value": {"type": "str", "value": "HS256"}}
    ops.remove(by_id["decode-verify-into-options"])
    by_id["decode-verify-expiration-into-options"].pop("positional_parameters")


def swap_positions(by_id, ops):
    for op in ops:
        if "positional_parameters" in op:
            op["positional_parameters"] = ["jwt", "verify", "key", "algorithms", "options"]


UNSAFE = {
    "drops the abstention": (drop("decode-missing-algorithms"), "algorithms-are-not-chosen"),
    "chooses algorithms": (choose_algorithms, "algorithms-are-not-chosen"),
    "moves the flag to the wrong key": (lambda b, o: b["decode-verify-into-options"].update(dict_key="verify_exp"),
                                        "verification-stays-off-only-where-it-was"),
    "wrong parameter order": (swap_positions, "positional-flag"),
    "accepts any codec": (lambda b, o: b["encode-returns-str"].update(allowed_arguments=["utf-16"]), "encode-with-another-codec"),
}


@pytest.mark.parametrize("name", UNSAFE)
def test_an_unsafe_rule_is_not_eligible(name):
    edit, fixture_id = UNSAFE[name]
    assert fixture_id in failed(changed(edit))
