import copy
import json
import re
from html.parser import HTMLParser

import pytest
from benchmark_support import MIGRATION, run_record

from molt.benchmark.records import NO_MODEL_CALLS, RecordError, append_jsonl
from molt.reporting.aggregate import ReportError, build_report, reconcile
from molt.reporting.cli import main
from molt.reporting.html import render_html

LEDGER = [{"schema": "molt.cost_ledger.v1", "migration_id": MIGRATION, "arm": "D", "replicate": None, "component": "rule",
           "amount_usd": 1.2, "basis": "measured", "note": "synthetic"}]
FAST = {"iterations": 200}


def dataset(synthetic=True):
    """Invented outcomes: arm D wins 5 of 6, arm A 3 of 6, arm F has no tool."""
    out = []
    for i in range(6):
        repo = f"synthetic-r{i}"
        out.append(run_record(repo, "A", "success" if i < 3 else "verification_failed", cost=0.5, synthetic=synthetic))
        out.append(run_record(repo, "D", "success" if i < 5 else "abstained", cost=0.0, basis="no model calls", usage=dict(NO_MODEL_CALLS),
                              runtime_s={"generation": None, "application": 0.5, "verification": 2.0 if i < 5 else None}, synthetic=synthetic))
        out.append(run_record(repo, "F", "not_available", cost=0.0, usage=dict(NO_MODEL_CALLS), synthetic=synthetic,
                              provenance={"reason": "no tool exists", "synthetic": synthetic}))
    return out


def group(report, arm):
    return next(g for g in report["groups"] if g["arm"] == arm)


class Page(HTMLParser):
    """Checks tag balance and collects attributes and text."""

    VOID = {"meta", "br"}  # self-closing SVG tags arrive as start-end tags

    def __init__(self, text):
        super().__init__()
        self.stack, self.tags, self.attrs, self.text = [], set(), [], []
        self.feed(text)
        assert self.stack == []

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)
        self.attrs += attrs
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.tags.add(tag)
        self.attrs += attrs

    def handle_endtag(self, tag):
        assert self.stack.pop() == tag

    def handle_data(self, data):
        self.text.append(data)


def test_report_reconciles_and_is_deterministic():
    recs = dataset()
    report = build_report(recs, ledger=LEDGER, **FAST)
    assert reconcile(report, recs) == []
    again = build_report(copy.deepcopy(recs), ledger=copy.deepcopy(LEDGER), **FAST)
    assert json.dumps(report, sort_keys=True) == json.dumps(again, sort_keys=True) and render_html(report) == render_html(again)


def test_economics():
    report = build_report(dataset(), ledger=LEDGER, **FAST)
    a, d = group(report, "A")["economics"]["1"], group(report, "D")["economics"]["1"]
    assert a["llm_only"]["value"] == 1.0 and a["spend_by_status"] == {"success": 1.5, "verification_failed": 1.5}
    assert d["llm_only"]["value"] == pytest.approx(0.24) and d["cumulative_llm"] == [1.2] * 6
    assert a["full_label"] == "unavailable" and a["full"]["value"] == "unavailable"  # setup and compute prices were not given
    (b,) = report["break_even"]
    assert (b["molt_arm"], b["direct_arm"], b["first_cheaper_n"], b["label"]) == ("D", "A", 3, "within observed range")


def test_break_even_uses_exact_mean_costs():
    recs = [run_record(f"r{i}", arm, cost=cost) for i in range(3) for arm, cost in (("A", 0.1), ("D", 0.0))]
    shared = [{**LEDGER[0], "amount_usd": 0.1}, {**LEDGER[0], "amount_usd": 0.2, "replicate": 1}]
    first = lambda ledger: build_report(recs, ledger=ledger, **FAST)["break_even"][0]["first_cheaper_n"]
    assert first([{**LEDGER[0], "amount_usd": 1.0}]) == 11 and first(shared) == 4
    recs[4]["cost_usd"] = 0.0  # the mean 0.2 / 3 rounds up as a float, which would end the tie at n = 3 too early
    assert first(shared[1:]) == 4


def test_verification_time_lost_with_an_attempt_is_unavailable():
    fixed = [{**LEDGER[0], "arm": "E", "component": c, "amount_usd": 0.0} for c in ("setup",)]
    runtime = {"generation": None, "application": 0.0, "verification": None}
    full = lambda retries: group(build_report(
        [run_record("r", "E", "abstained", cost=0.0, runtime_s=runtime, infrastructure_retries=retries)], ledger=fixed,
        compute_price={"usd_per_hour": 1.0, "basis": "synthetic"}, **FAST), "E")["economics"]["1"]["full"]["spend"]["total"]
    assert full(0) == 0.0 and full(1) is None


def test_missing_costs_are_never_zero():
    report = build_report(dataset(), **FAST)
    d = group(report, "D")["economics"]["1"]
    assert d["rule_cost"] is None and d["llm_only"]["value"] == "unavailable" and d["cumulative_llm"] == [None] * 6
    assert report["break_even"][0]["status"] == "unavailable"


def test_full_cost_needs_every_component_and_is_labelled_projected():
    extra = [{**LEDGER[0], "component": c, "arm": arm, "amount_usd": 0.0} for c in ("setup", "dev_verification") for arm in ("A", "D")]
    report = build_report(dataset(False), ledger=LEDGER + extra, compute_price={"usd_per_hour": 3600.0, "basis": "synthetic"}, **FAST)
    d = group(report, "D")["economics"]["1"]
    assert d["full"]["spend"]["total"] == pytest.approx(1.2 + 6 * 0.5 + 5 * 2.0) and d["full_label"] == "projected"


def test_unavailable_arms_have_no_score():
    report = build_report(dataset(), **FAST)
    f = group(report, "F")
    assert not f["available"] and f["success"]["replicates"] == {} and f["not_available_reasons"] == ["no tool exists"]
    assert next(c for c in report["comparisons"] if c["second"] == "F")["difference"] is None
    assert "not available" in render_html(report)


def test_labels_distinguish_measured_projected_asserted_and_synthetic():
    def label(recs, ledger=()):
        return group(build_report(recs, ledger=ledger, **FAST), recs[0]["arm"])["economics"]["1"]["llm_only_label"]

    rec = lambda **k: [run_record("r", "A", synthetic=False, **k)]
    assert label(rec(basis="billing export")) == "measured"
    assert label(rec(basis="operator_assertion: free tier", cost=0.0)) == "operator assertion"
    assert label(rec(basis="projection from tokens")) == "projected"
    assert label(rec(cost=None)) == "unavailable"
    assert label([run_record("r", "A")]) == "synthetic"
    rule = lambda basis: [{**LEDGER[0], "basis": basis}]
    d = [run_record("r", "D", synthetic=False, cost=0.0, basis="no model calls")]
    assert [label(d, rule(b)) for b in ("measured", "projection", "operator_assertion")] == ["measured", "projected", "operator assertion"]


def test_html_shows_the_data_label():
    synthetic = render_html(build_report(dataset(), ledger=LEDGER, **FAST))
    assert "Synthetic data. These records were made up" in synthetic
    measured = render_html(build_report(dataset(False), ledger=[{**LEDGER[0], "basis": "projection"}], **FAST))
    assert "Synthetic data" not in measured and "D – Molt + repair (projected)" in measured and "stroke-dasharray" in measured
    assert "mixes synthetic" in render_html(build_report(dataset(False)[:3] + dataset()[3:], **FAST))


def test_empty_report_is_honest():
    report = build_report([], **FAST)
    page = Page(render_html(report))
    text = "".join(page.text)
    assert report["data_label"] == "empty" and reconcile(report, []) == []
    assert "No results" in text and "svg" not in page.tags and "%" not in re.sub(r"<style>.*?</style>", "", render_html(report), flags=re.S)


def test_html_is_static_self_contained_and_escaped():
    recs = dataset()
    recs[0]["cost_basis"] = "<script>alert(1)</script>\" onload=x"
    recs[2]["provenance"]["reason"] = "<img src=x>"
    html = render_html(build_report(recs, ledger=LEDGER, migration_info={MIGRATION: {"tier": "<b>1</b>"}}, **FAST), title="<i>T</i>")
    page = Page(html)
    assert not page.tags & {"script", "img", "link", "iframe", "i", "b"}
    assert not [a for a in page.attrs if a[0] in ("src", "href") or a[0].startswith("on")]
    assert "http" not in html and "url(" not in html and "prefers-color-scheme:dark" in html


def test_incomplete_plans_are_reported():
    recs = dataset()[:3]
    header = {"assignments": [{"run_id": r["run_id"]} for r in dataset()]}
    report = build_report(recs, header=header, **FAST)
    assert len(report["completeness"]["missing"]) == 15 and "Incomplete: 15 assigned runs" in render_html(report)
    with pytest.raises(ReportError, match="outside the run plan"):
        build_report(dataset(), header={"assignments": []}, **FAST)


def test_reconcile_finds_altered_figures():
    recs = dataset()
    good = build_report(recs, ledger=LEDGER, **FAST)

    def altered(change):
        bad = copy.deepcopy(good)
        change(bad)
        return reconcile(bad, recs)

    assert altered(lambda r: group(r, "A")["success"]["replicates"]["1"].update(successes=6))
    assert altered(lambda r: group(r, "A")["economics"]["1"]["llm_only"]["spend"].update(total=0.0))
    assert altered(lambda r: group(r, "A")["stages"]["tests"].update({"ran": 1}))
    assert altered(lambda r: r["groups"].pop())
    assert altered(lambda r: r["runs"][0].update(record_sha256="0"))
    assert reconcile(good, recs[1:])


def test_bad_inputs_are_refused():
    with pytest.raises(RecordError):
        build_report([run_record(terminal_status="great")])
    for change in ({"basis": "guess"}, {"amount_usd": -1}, {"component": "fun"}, {"arm": "Z"}):
        with pytest.raises(ReportError):
            build_report([], ledger=[{**LEDGER[0], **change}])
    with pytest.raises(ReportError, match="duplicate"):
        build_report([], ledger=LEDGER * 2)


# -- command line ----------------------------------------------------------


def test_cli_reruns_are_byte_identical(tmp_path, capsys):
    runs, ledger = tmp_path / "runs.jsonl", tmp_path / "ledger.jsonl"
    for r in dataset():
        append_jsonl(runs, r)
    append_jsonl(ledger, LEDGER[0])
    for name in ("one", "two"):
        assert main([str(runs), "--out", str(tmp_path / name), "--ledger", str(ledger), "--iterations", "200"]) == 0
    for file in ("report.json", "report.html"):
        assert (tmp_path / "one" / file).read_bytes() == (tmp_path / "two" / file).read_bytes()
    assert "18 records" in capsys.readouterr().out
    assert sorted(p.name for p in (tmp_path / "one").iterdir()) == ["report.html", "report.json"]


def test_cli_empty_and_broken_input(tmp_path, capsys):
    empty = tmp_path / "runs.jsonl"
    empty.write_text("")
    assert main([str(empty), "--out", str(tmp_path / "out")]) == 0
    assert "no results" in capsys.readouterr().out and "No results" in (tmp_path / "out" / "report.html").read_text()
    empty.write_text("{broken\n")
    assert main([str(empty), "--out", str(tmp_path / "bad")]) == 1 and not (tmp_path / "bad").exists()
    assert main([str(tmp_path), "--out", str(tmp_path / "bad")]) == 1
    for argv in (["none.jsonl"], [str(empty), "--ledger", "none.jsonl"], [str(empty), "--compute-usd-per-hour", "1"]):
        with pytest.raises(SystemExit):
            main([*argv, "--out", str(tmp_path / "bad")])
