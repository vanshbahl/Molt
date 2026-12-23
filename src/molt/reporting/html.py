"""Render a report document as one self-contained HTML file.

No scripts, no external resources. Every value from the data is escaped.
Charts are inline SVG, and every charted value also appears in a table.
"""

from __future__ import annotations

import math
from html import escape
from typing import Mapping, Optional, Sequence

from ..benchmark.metrics import NO_FINITE_COST, UNAVAILABLE
from ..benchmark.records import ARM_NAMES

CSS = """
:root{color-scheme:light;--page:#f9f9f9;--surface:#fff;--ink:#191919;--ink2:#666;--grid:#e7e7e7;--axis:#c2c2c2;
--ring:rgba(11,11,11,.1);--notice:#fff6df;--s1:#257de0;--s2:#f47230;--s3:#00b894;--s4:#f2a600}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--page:#0b0b0b;--surface:#191919;--ink:#efefef;--ink2:#9c9c9c;
--grid:#303030;--axis:#474747;--ring:rgba(255,255,255,.1);--notice:#33290f;--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05}}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1040px;margin:0 auto;padding:32px 20px 64px}
h1{font-size:26px;line-height:1.25;margin:0 0 4px}h2{font-size:20px;margin:40px 0 8px}h3{font-size:16px;margin:24px 0 8px}
p{margin:8px 0;max-width:75ch}.sub{color:var(--ink2)}
.card{background:var(--surface);border:1px solid var(--ring);border-radius:8px;padding:16px;margin:12px 0}
.notice{background:var(--notice);border:1px solid var(--ring);border-radius:8px;padding:12px 16px;margin:16px 0;font-weight:600}
.card>h3:first-child{margin-top:0}.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px}
th,td{text-align:left;padding:6px 12px 6px 0;border-bottom:1px solid var(--grid);vertical-align:top}
th{color:var(--ink2);font-weight:600;white-space:nowrap}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
tbody tr:last-child td{border-bottom:0}
.tag{display:inline-block;border:1px solid var(--axis);border-radius:4px;padding:0 6px;font-size:12px;color:var(--ink2);white-space:nowrap}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;overflow-wrap:anywhere}
svg{display:block;width:100%;min-width:520px;max-width:760px;height:auto}
svg text{font:12px system-ui,-apple-system,"Segoe UI",sans-serif;fill:var(--ink2)}svg text.v{fill:var(--ink)}
.grid{stroke:var(--grid)}.axis{stroke:var(--axis)}
.legend{display:flex;flex-wrap:wrap;gap:4px 20px;font-size:13px;color:var(--ink2);margin:4px 0 8px}
.legend svg{display:inline-block;width:28px;min-width:0;height:10px;margin-right:6px;vertical-align:middle}
@media print{body{background:#fff}.card{break-inside:avoid}}
"""

SERIES = {"A": "--s1", "B": "--s2", "C": "--s3", "D": "--s4"}
LABEL_TEXT = {
    "synthetic": "Synthetic data. These records were made up to test the tooling. They are not measurements.",
    "mixed": "Warning: this report mixes synthetic records with measured ones. Do not cite its numbers.",
}
STATUS_TEXT = {
    "success": "Success", "verification_failed": "Verification failed", "abstained": "Abstained", "invalid_rule": "Invalid rule",
    "forbidden_edit": "Forbidden edit", "budget_exhausted": "Budget exhausted", "timeout": "Timeout",
    "infrastructure_error": "Infrastructure error", "not_available": "Not available",
}
ARM_NAMES_SHORT = {k: f"{k} – {v}" for k, v in ARM_NAMES.items()}
PARTITION_TEXT = {"development": "development", "held_out": "held-out"}


def e(value) -> str:
    return escape(str(value), quote=True)


def pct(value: Optional[float]) -> str:
    return "–" if value is None else f"{100 * value:.0f}%"


def points(value: Optional[float]) -> str:
    if value is None:
        return "–"
    text = f"{abs(100 * value):.0f}"
    return "0" if text == "0" else ("+" if value > 0 else "−") + text


def num(value) -> str:
    if value is None:
        return "–"
    return f"{value:,}" if isinstance(value, int) else f"{value:,.3g}"


def usd(value) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return UNAVAILABLE
    return f"${value:,.2f}" if value == 0 or value >= 0.01 else f"${value:.3g}"


def table(headers: Sequence, rows: Sequence[Sequence]) -> str:
    """``headers`` marked ``("text", "n")`` are right-aligned numbers. Cells are raw HTML."""
    kinds = [h[1] if isinstance(h, tuple) else "" for h in headers]
    names = [h[0] if isinstance(h, tuple) else h for h in headers]
    cls = [f' class="{k}"' if k else "" for k in kinds]
    head = "".join(f"<th{c}>{e(n)}</th>" for c, n in zip(cls, names))
    body = "".join("<tr>" + "".join(f"<td{c}>{cell}</td>" for c, cell in zip(cls, row)) + "</tr>" for row in rows)
    return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def tag(text: str) -> str:
    return f'<span class="tag">{e(text)}</span>'


def arm_name(group: Mapping) -> str:
    return f"{e(group['arm'])} – {e(group['arm_name'])}"


# ---------------------------------------------------------------------------
# Charts
# ---------------------------------------------------------------------------


def success_chart(groups: Sequence[Mapping], title: str) -> str:
    """Success rate with its 95% Wilson interval, one row per arm and replicate."""
    rows = []
    for g in groups:
        reps = g["success"]["replicates"]
        for rep, s in reps.items():
            name = f"{g['arm']} – {g['arm_name']}" + (f", replicate {rep}" if len(reps) > 1 else "")
            rows.append((name, s))
    if not rows:
        return ""
    left, right, width, step = 230, 60, 760, 28
    bottom = 8 + step * len(rows)
    x = lambda v: left + v * (width - left - right)  # noqa: E731
    out = [f'<svg viewBox="0 0 {width} {bottom + 24}" role="img" aria-label="{e(title)}">']
    for tick in (0, 0.25, 0.5, 0.75, 1):
        out.append(f'<line class="{"axis" if tick == 0 else "grid"}" x1="{x(tick):.1f}" x2="{x(tick):.1f}" y1="4" y2="{bottom}"/>'
                   f'<text x="{x(tick):.1f}" y="{bottom + 16}" text-anchor="middle">{pct(tick)}</text>')
    for i, (name, s) in enumerate(rows):
        y = 8 + step * i + step / 2
        ci = s["wilson_95"]
        tip = f"{name}: {s['successes']} of {s['n']} ({pct(s['rate'])})"
        tip += f", 95% interval {pct(ci[0])} to {pct(ci[1])}" if ci else f", no interval: {s['interval_omitted']}"
        out.append(f'<g><title>{e(tip)}</title><rect x="0" y="{y - step / 2}" width="{width}" height="{step}" fill="transparent"/>'
                   f'<text class="v" x="{left - 12}" y="{y + 4}" text-anchor="end">{e(name)}</text>')
        if ci:
            out.append(f'<line x1="{x(ci[0]):.1f}" x2="{x(ci[1]):.1f}" y1="{y}" y2="{y}" stroke="var(--s1)" stroke-width="2" stroke-linecap="round"/>')
        out.append(f'<circle cx="{x(s["rate"]):.1f}" cy="{y}" r="5" fill="var(--s1)" stroke="var(--surface)" stroke-width="2"/>'
                   f'<text class="v" x="{width - right + 14}" y="{y + 4}">{s["successes"]}/{s["n"]}</text></g>')
    return f'<div class="scroll">{"".join(out)}</svg></div>'


def _ticks(top: float) -> list:
    raw = top / 4
    base = 10 ** math.floor(math.log10(raw))
    step = next(m * base for m in (1, 2, 2.5, 5, 10) if m * base >= raw * 0.999)
    return [step * i for i in range(math.ceil(top / step - 1e-9) + 1)]


def cost_chart(groups: Sequence[Mapping], replicate: str, title: str) -> str:
    """Cumulative model cost over repositories. Dashed means not measured."""
    series = []
    for g in groups:
        econ = g["economics"].get(replicate)
        if g["arm"] in SERIES and econ and econ["cumulative_llm"] and all(v is not None for v in econ["cumulative_llm"]):
            series.append((g, econ["cumulative_llm"], econ["llm_only_label"]))
    top = max((v for _, values, _ in series for v in values), default=0)
    if top <= 0:
        return ""
    ticks = _ticks(top)
    n_max = max(len(values) for _, values, _ in series)
    width, height, left, right, base = 760, 260, 64, 40, 220
    x = lambda i: left + (width - left - right) * (0.5 if n_max == 1 else (i - 1) / (n_max - 1))  # noqa: E731
    y = lambda v: base - (base - 12) * v / ticks[-1]  # noqa: E731
    legend, out = [], [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{e(title)}">']
    for t in ticks:
        out.append(f'<line class="{"axis" if t == 0 else "grid"}" x1="{left}" x2="{width - right}" y1="{y(t):.1f}" y2="{y(t):.1f}"/>'
                   f'<text x="{left - 8}" y="{y(t) + 4:.1f}" text-anchor="end">{e(usd(t))}</text>')
    for i in sorted({1, n_max} | set(range(1, n_max + 1, max(1, math.ceil(n_max / 10))))):
        out.append(f'<text x="{x(i):.1f}" y="{base + 18}" text-anchor="middle">{i}</text>')
    out.append(f'<text x="{(left + width - right) / 2}" y="{height - 4}" text-anchor="middle">Repositories, in recorded run order</text>')
    for g, values, label in series:
        colour, dash = f"var({SERIES[g['arm']]})", "" if label == "measured" else ' stroke-dasharray="6 4"'
        name = f"{g['arm']} – {g['arm_name']} ({label})"
        pts = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(values, 1))
        out.append(f'<polyline points="{pts}" fill="none" stroke="{colour}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"{dash}/>')
        for i, v in enumerate(values, 1):
            out.append(f'<circle cx="{x(i):.1f}" cy="{y(v):.1f}" r="4" fill="{colour}" stroke="var(--surface)" stroke-width="2">'
                       f'<title>{e(name)}: {e(usd(v))} after {i}</title></circle>')
        legend.append(f'<span><svg viewBox="0 0 28 10" aria-hidden="true"><line x1="1" x2="27" y1="5" y2="5" stroke="{colour}" stroke-width="2"{dash}/></svg>{e(name)}</span>')
    return f'<div class="legend">{"".join(legend)}</div><div class="scroll">{"".join(out)}</svg></div>'


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------


def _success_table(groups) -> str:
    rows = []
    for g in groups:
        if not g["available"]:
            rows.append([arm_name(g), "–", "not available", "–", "–", "–", e("; ".join(g["not_available_reasons"]))])
        for rep, s in g["success"]["replicates"].items():
            ci = s["wilson_95"]
            note = e(s["interval_omitted"] or "")
            if s["infrastructure_errors"]:
                note += ("; " if note else "") + f"{s['infrastructure_errors']} infrastructure error(s) counted as non-success"
            rows.append([arm_name(g), rep, f"{s['successes']}/{s['n']}", pct(s["rate"]),
                         f"{pct(ci[0])} to {pct(ci[1])}" if ci else "–", pct(s["evaluable_only_rate"]), note])
    return table(["Arm", ("Replicate", "n"), ("Successes", "n"), ("Rate", "n"), ("95% interval", "n"),
                  ("Rate without infrastructure errors", "n"), "Notes"], rows)


def _status_table(groups) -> str:
    present = [s for s in STATUS_TEXT if any(s in g["status_counts"] for g in groups)]
    rows = [[arm_name(g), *(str(g["status_counts"].get(s, 0)) for s in present), str(g["runs"])] for g in groups]
    return table(["Arm", *((STATUS_TEXT[s], "n") for s in present), ("Runs", "n")], rows)


def _stage_table(groups) -> str:
    rows = []
    for g in groups:
        for stage, c in g["stages"].items():
            rows.append([arm_name(g), e(stage.replace("_", " ")), f"{c['pass']}/{c['ran']}", pct(c["pass_rate"]),
                         *(str(c[k]) for k in ("fail", "timeout", "error", "not_run", "not_applicable", "no_verification"))])
    return table(["Arm", "Stage", ("Passed / ran", "n"), ("Pass rate", "n"), ("Failed", "n"), ("Timed out", "n"), ("Error", "n"),
                  ("Not run", "n"), ("Not applicable", "n"), ("No verification", "n")], rows)


def _cost_cell(cost: Mapping, label: str) -> str:
    value = cost["value"]
    text = usd(value) if value not in (NO_FINITE_COST, UNAVAILABLE) else value
    return f"{e(text)} {tag(label)}" if cost["status"] == "finite" else e(text)


def _cost_table(groups) -> str:
    rows = []
    for g in groups:
        for rep, x in g["economics"].items():
            spend = x["llm_only"]["spend"]
            total = e(usd(spend["total"]))
            if spend["total"] is None and spend["reported_subtotal"] is not None:
                total += f" ({spend['missing']} unreported; reported part {e(usd(spend['reported_subtotal']))})"
            elif spend["total"] is not None:
                total += " " + tag(x["llm_only_label"])
            rows.append([arm_name(g), rep, f"{x['successes']}/{x['n']}", e(usd(x["rule_cost"])) if g["arm"] in "CD" else "–", total,
                         _cost_cell(x["llm_only"], x["llm_only_label"]), _cost_cell(x["full"], x["full_label"])])
    return table(["Arm", ("Replicate", "n"), ("Successes", "n"), ("Rule cost", "n"), ("Model spend", "n"),
                  ("Model cost per success", "n"), ("Full cost per success", "n")], rows)


def _usage_table(groups) -> str:
    def cell(m):
        if m["total"] is not None:
            return num(m["total"])
        return f"unavailable ({m['missing']} of {m['missing'] + m['reported']} unreported)"
    rows = [[arm_name(g), *(cell(g["usage"][k]) for k in ("calls", "prompt_tokens", "cached_prompt_tokens", "output_tokens", "thinking_tokens")),
             *(cell(g["runtime_s"][k]) for k in ("generation", "application", "verification"))] for g in groups if g["available"]]
    return table(["Arm", ("Calls", "n"), ("Input tokens", "n"), ("Cached input", "n"), ("Output", "n"), ("Thinking", "n"),
                  ("Generation (s)", "n"), ("Application (s)", "n"), ("Verification (s)", "n")], rows)


def _comparison_table(rows) -> str:
    out = []
    for c in rows:
        ci = c["ci_95"]
        verdict = "finding" if c["finding"] else "observed difference only"
        out.append([f"{e(c['first'])} minus {e(c['second'])}", points(c["difference"]), f"{points(ci[0])} to {points(ci[1])}" if ci else "–",
                    str(c["families"]), e(c["note"] or verdict)])
    return table(["Comparison", ("Difference (points)", "n"), ("95% interval", "n"), ("Families", "n"), "Reading"], out)


def _break_even_table(rows) -> str:
    out = []
    for b in rows:
        if b["status"] == "crosses":
            result = f"cheaper from {b['first_cheaper_n']} repositories {tag(b['label'])}"
        elif b["status"] == "no_crossover":
            result = "never cheaper: a direct run costs no more than applying the rule"
        else:
            result = "unavailable: a cost is missing"
        out.append([f"{e(b['molt_arm'])} against {e(b['direct_arm'])}", str(b["replicate"]), e(usd(b["R"])), e(usd(b["L"])), e(usd(b["D"])),
                    str(b["n_observed"]), result + " " + tag(f"inputs: {b['input_label']}")])
    return table(["Arms", ("Replicate", "n"), ("Rule cost R", "n"), ("Direct per repository L", "n"), ("Molt per repository D", "n"),
                  ("Observed repositories", "n"), "Break-even"], out)


def _migration(report, mid, partition) -> str:
    where = lambda x: x["migration_id"] == mid and x["partition"] == partition  # noqa: E731
    groups = [g for g in report["groups"] if where(g)]
    title = f"{mid}, {PARTITION_TEXT[partition]} repositories"
    info = report["migration_info"].get(mid) or {}
    marker = {"synthetic": " " + tag("synthetic data"), "mixed": " " + tag("partly synthetic data")}.get(report["data_label"], "")
    out = [f"<h2>{e(title)}{marker}</h2>"]
    if info:
        out.append('<p class="sub">' + " · ".join(f"{e(k.replace('_', ' ').capitalize())}: {e(v)}" for k, v in sorted(info.items())) + "</p>")
    if partition == "development":
        out.append("<p>Development repositories may have shaped the rules and prompts. These rates do not measure transfer.</p>")
    out.append(f'<div class="card"><h3>Verified repository success</h3>{success_chart([g for g in groups if g["available"]], "Success rate by arm: " + title)}'
               f"{_success_table(groups)}</div>")
    out.append(f'<div class="card"><h3>Outcome of every run</h3>{_status_table(groups)}</div>')
    comparisons = [c for c in report["comparisons"] if where(c)]
    if comparisons:
        out.append(f'<div class="card"><h3>Paired differences</h3>{_comparison_table(comparisons)}</div>')
    for r in filter(where, report["repair_effects"]):
        out.append('<div class="card"><h3>Effect of repair (D against C)</h3>'
                   f"<p>{r['pairs']} paired runs: {len(r['helped'])} helped, {len(r['harmed'])} harmed, {r['unchanged']} unchanged"
                   + (f", {r['unpaired']} unpaired" if r["unpaired"] else "") + ".</p>"
                   + "".join(f"<p>{word}: {e(', '.join(r[key]))}</p>" for word, key in (("Helped", "helped"), ("Harmed", "harmed")) if r[key])
                   + "</div>")
    active = [g for g in groups if g["available"]]
    if active:
        out.append(f'<div class="card"><h3>Verification stages</h3>{_stage_table(active)}</div>')
        charts = []
        for rep in sorted({r for g in active for r in g["economics"]}, key=int):
            chart = cost_chart(active, rep, f"Cumulative model cost, replicate {rep}: {title}")
            if chart:
                charts.append(f'<p class="sub">Cumulative model cost, replicate {rep}</p>{chart}')
        if not charts:
            charts = ['<p class="sub">No cost curve: every known model cost is zero or some costs are unavailable.</p>']
        out.append(f'<div class="card"><h3>Cost</h3>{"".join(charts)}{_cost_table(active)}</div>')
        crossings = [b for b in report["break_even"] if where(b)]
        if crossings:
            out.append(f'<div class="card"><h3>Break-even</h3>{_break_even_table(crossings)}</div>')
        out.append(f'<div class="card"><h3>Model use and time</h3>{_usage_table(active)}</div>')
    return "".join(out)


def _audit(audit: Optional[Mapping]) -> str:
    if not audit:
        return "<h2>Human audit</h2><p>No audit labels were supplied. Success here means executable verification only.</p>"
    rows = []
    for r in audit["rows"]:
        k, errors, confirmed = r["kinds"], r["edit_errors"], r["confirmed_successes"]
        rows.append([e(r["migration_id"]), e(r["arm"]), *(f"{k[n]['labelled']}/{k[n]['sampled']}" for n in ("changed_site", "unchanged_site", "success_repository")),
                     f"{errors['errors']}/{errors['audited_edits']}" if errors else "–",
                     f"{confirmed['confirmed']}/{confirmed['reviewed']} of {confirmed['reported']} reported" if confirmed else "–"])
    note = f" Limitation: {e(audit['limitation'])}." if audit.get("limitation") else ""
    return (f"<h2>Human audit</h2><p>{audit['labelled']} of {audit['items']} sampled items are labelled.{note}</p>"
            f'<div class="card">' + table(["Migration", "Arm", ("Changed sites labelled", "n"), ("Unchanged sites labelled", "n"),
                                             ("Success diffs labelled", "n"), ("Edit errors", "n"), ("Successes confirmed", "n")], rows) + "</div>")


def _mean_table(rows, lead: Sequence[str], keys: Sequence[str]) -> str:
    """One row per arm (and tier), one column per partition that has data."""
    partitions = [p for p in ("held_out", "development") if any(r["partition"] == p for r in rows)]
    index = {(*(str(r[k]) for k in keys), r["partition"]): r["macro_rate"] for r in rows}
    names = sorted({k[:-1] for k in index})
    return table([*lead, *((f"Mean rate, {PARTITION_TEXT[p]}", "n") for p in partitions)],
                 [[*(e(ARM_NAMES_SHORT.get(x, x)) for x in n), *(pct(index.get((*n, p))) for p in partitions)] for n in names])


def _summary(report) -> str:
    out = ['<div class="card"><h3>Mean success rate</h3><p class="sub">Each migration has equal weight. '
           f"Replicates are averaged first.</p>{_mean_table(report['macro'], ['Arm'], ['arm'])}</div>"]
    if report["tiers"]:
        out.append(f'<div class="card"><h3>Mean success rate by tier</h3>{_mean_table(report["tiers"], ["Tier", "Arm"], ["tier", "arm"])}</div>')
    return "".join(out)


NOTES = """<h2>How to read this report</h2>
<p>Success means the patch passed the edit policy, installation, version, syntax, the unchanged test suite and any probe. Arms that are
not available have no score. Infrastructure errors count as non-successes in the main rate.</p>
<p>A difference is called a finding only when its family-level paired-bootstrap 95% interval excludes zero. Overlapping intervals do not
show that two arms are equivalent. Intervals describe the frozen rules and generations, not migrations that were not tested.</p>
<p>Each cost carries a label. <strong>Measured</strong> costs come from run records. <strong>Operator assertion</strong> means the operator
stated that the key is on a free tier; the charge was not observed. <strong>Projected</strong> values depend on an estimate, a declared
compute price or an extrapolation. A missing value is shown as unavailable and is never counted as zero. Break-even assumes constant costs
and says nothing about success rates.</p>"""


def render_html(report: Mapping, title: str = "Molt benchmark report") -> str:
    done = report["completeness"]
    out = [f'<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
           f"<title>{e(title)}</title><style>{CSS}</style></head><body><main><h1>{e(title)}</h1>"]
    counts = f"{done['recorded']} recorded runs"
    if done["assigned"] is not None:
        counts = f"{done['recorded']} of {done['assigned']} assigned runs recorded"
    scope = {"main_study": "main study", "feasibility_pilot": "feasibility pilot, not a full study"}.get(report["study_scope"])
    out.append(f'<p class="sub">{e(counts)}{e(" · " + scope) if scope else ""}</p>')
    if report["data_label"] in LABEL_TEXT:
        out.append(f'<div class="notice" role="note">{LABEL_TEXT[report["data_label"]]}</div>')
    if done["missing"]:
        out.append(f'<div class="notice" role="note">Incomplete: {len(done["missing"])} assigned runs have no result. Rates below cover recorded runs only.</div>')
    if not report["groups"]:
        out.append("<h2>No results</h2><p>No benchmark run has been recorded, so there are no success rates, costs or comparisons to show.</p>")
    else:
        out.append(_summary(report))
        for mid, partition in sorted({(g["migration_id"], g["partition"]) for g in report["groups"]}, key=lambda k: (k[1] != "held_out", k[0])):
            out.append(_migration(report, mid, partition))
        out.append(_audit(report["audit"]))
        out.append(NOTES)
        out.append('<h2>All runs</h2><div class="card">' + table(
            ["Run", "Outcome", ("Cost", "n"), "Cost basis", "Record SHA-256"],
            [[f'<span class="mono">{e(r["run_id"])}</span>', e(STATUS_TEXT[r["terminal_status"]]), e(usd(r["cost_usd"])), e(r["cost_basis"]),
              f'<span class="mono">{r["record_sha256"][:16]}</span>'] for r in report["runs"]]) + "</div>")
    if done["missing"]:
        out.append("<h2>Assigned runs without a result</h2><p class=\"mono\">" + "<br>".join(e(m) for m in done["missing"]) + "</p>")
    inputs = report["inputs"]
    rows = [["Run records", str(inputs["runs"]), f'<span class="mono">{inputs["runs_sha256"]}</span>'],
            ["Cost ledger entries", str(inputs["ledger_entries"]), f'<span class="mono">{inputs["ledger_sha256"]}</span>']]
    if inputs["header_sha256"]:
        rows.append(["Run plan", str(done["assigned"]), f'<span class="mono">{inputs["header_sha256"]}</span>'])
    out.append("<h2>Inputs</h2>" + f'<div class="card">{table(["Input", ("Entries", "n"), "SHA-256"], rows)}'
               f'<p class="sub">Bootstrap seed {report["bootstrap"]["seed"]}, {report["bootstrap"]["iterations"]:,} iterations.</p></div>')
    out.append("</main></body></html>\n")
    return "".join(out)
