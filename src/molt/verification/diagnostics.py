"""Turn raw command results into structured, conservatively named outcomes.

Rules of thumb: a failing suite is a ``test_failure`` even when collection
also shrank (both facts are kept); ``collection_changed`` is for suites that
claim to pass without evidence that tests passed, while running fewer than they
collected, or while running fewer or skipping more than the old-version
baseline; anything the repository or patch did not cause is an
``infrastructure_error``.
"""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ElementTree
from collections import Counter
from dataclasses import dataclass, field
from typing import Mapping, Optional

from .environment import ExecResult
from .manifest import normalize_name

STAGES = ("policy", "install", "version_check", "syntax", "tests", "probe")
TAIL_CHARS = 4000

SUCCESS = "success"
POLICY_VIOLATION = "policy_violation"
INSTALL_FAILURE = "install_failure"
WRONG_VERSION = "wrong_dependency_version"
SYNTAX_ERROR = "syntax_error"
TEST_FAILURE = "test_failure"
COLLECTION_CHANGED = "collection_changed"
PROBE_FAILURE = "probe_failure"
TIMEOUT = "timeout"
INFRASTRUCTURE_ERROR = "infrastructure_error"
STATUSES = (SUCCESS, POLICY_VIOLATION, INSTALL_FAILURE, WRONG_VERSION, SYNTAX_ERROR, TEST_FAILURE,
            COLLECTION_CHANGED, PROBE_FAILURE, TIMEOUT, INFRASTRUCTURE_ERROR)

SKIP_OUTCOMES = {"skipped", "xfailed"}
_SEVERITY = {"passed": 0, "xfailed": 1, "skipped": 2, "failed": 3, "error": 4}

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_COUNT_WORDS = {
    "passed": "passed", "failed": "failed", "skipped": "skipped", "deselected": "deselected", "xfailed": "xfailed",
    "xpassed": "xpassed", "error": "errors", "errors": "errors",
}
_COUNT = re.compile(r"(\d+) (passed|failed|skipped|deselected|xfailed|xpassed|errors?|warnings?|rerun|subtests passed)\b")
_SUMMARY = re.compile(r"^(?:=+ )?((?:\d+ [a-z ]+?(?:, )?)+|no tests ran)(?: in [\d.]+ ?s(?:econds)?)?(?: \([\d:]+\))?(?: =+)?$")
_COLLECTED = re.compile(r"^(?:collecting \.\.\. )?collected (\d+) items?\b(.*)$", re.MULTILINE)
_OUTSIDE_ITEMS = re.compile(r"(\d+) (?:errors?|skipped)\b")  # whole modules, reported in addition to the items
_XDIST = re.compile(r"\[(\d+) items?\]")
_UNITTEST = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)
_UNITTEST_RESULT = re.compile(r"^(OK|FAILED|NO TESTS RAN)(?: \(([^)]*)\))?\s*$", re.MULTILINE)
_NETWORK = re.compile(
    r"NewConnectionError|Temporary failure in name resolution|Name or service not known|Network is unreachable"
    r"|Temporary failure resolving|Could not resolve host|Could not connect to|Connection timed out"
    r"|ReadTimeoutError|ConnectionResetError|Connection refused|TLS handshake timeout|failed to resolve source metadata"
    r"|Cannot connect to the Docker daemon|failed to connect to the docker API|no space left on device", re.IGNORECASE)
# pip prints one of these per attempt; unless it was the last one, a later attempt may have succeeded.
_RETRY_LINE = re.compile(r"^.*Retrying \(Retry\(total=(\d+).*$", re.MULTILINE)
_MISSING_DIST = re.compile(r"No matching distribution found|Could not find a version that satisfies", re.IGNORECASE)
_MISSING_TOOL = re.compile(r"^\S*python\S*: (?:No module named \S+|can't open file .*)$", re.MULTILINE)


def tail(text: str) -> str:
    return text if len(text) <= TAIL_CHARS else "…" + text[-TAIL_CHARS:]


def stage(name: str, status: str, result: Optional[ExecResult] = None, detail: Optional[dict] = None) -> dict:
    """One Stage dict in the shared ``molt.verification.v1`` shape."""
    return {
        "name": name, "status": status,
        "exit_code": None if result is None else result.exit_code,
        "duration_s": None if result is None else result.duration_s,
        "stdout_tail": "" if result is None else tail(result.stdout),
        "stderr_tail": "" if result is None else tail(result.stderr),
        "detail": detail or {},
    }


# --- install ---------------------------------------------------------------


def classify_install_failure(result: ExecResult) -> tuple:
    """(record status, category) for a finished, unsuccessful install."""
    if result.timed_out:
        return TIMEOUT, "timeout"
    text = result.stdout + "\n" + result.stderr
    missing = _MISSING_DIST.search(text)
    # After its last retry pip only says that it found no release, so here the retries are the evidence.
    unreachable_index = missing and "0" in _RETRY_LINE.findall(text)
    if unreachable_index or _NETWORK.search(_RETRY_LINE.sub("", text)):
        return INFRASTRUCTURE_ERROR, "network_or_daemon"
    if missing:
        return INSTALL_FAILURE, "missing_artifact"
    return INSTALL_FAILURE, "install_command_failed"


def canonical_version(version: str) -> str:
    """Compare ``2.0`` and ``2.0.0`` as equal; any other spelling difference stays a difference."""
    version = version.strip().lower()
    if re.fullmatch(r"\d+(\.\d+)*", version):
        version = re.sub(r"(\.0+)+\Z", "", version)
    return version


def version_mismatches(expected: Mapping[str, str], installed: Mapping[str, str]) -> list:
    """Pins whose installed version is absent or different. Keys are normalised names."""
    have = {normalize_name(k): v for k, v in installed.items()}
    return [{"name": name, "expected": want, "installed": have.get(name)}
            for name, want in sorted(expected.items())
            if have.get(name) is None or canonical_version(have[name]) != canonical_version(want)]


def parse_json_result(result: ExecResult) -> Optional[dict]:
    """JSON object printed by one of the harness's in-container scripts, or None."""
    try:
        data = json.loads(result.stdout)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


# --- tests -----------------------------------------------------------------


@dataclass(frozen=True)
class TestCounts:
    __test__ = False  # not a pytest class

    framework: str
    collected: Optional[int]
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    xfailed: int = 0
    xpassed: int = 0
    deselected: int = 0
    unreported: int = 0  # collected items without any outcome: the session stopped early

    @property
    def not_executed(self) -> int:
        return self.skipped + self.xfailed + self.deselected

    def to_dict(self) -> dict:
        return {"framework": self.framework, "collected": self.collected, "passed": self.passed, "failed": self.failed,
                "errors": self.errors, "skipped": self.skipped, "xfailed": self.xfailed, "xpassed": self.xpassed,
                "deselected": self.deselected, "unreported": self.unreported}


def _pytest_counts(text: str) -> Optional[TestCounts]:
    summary = None
    for line in reversed(text.splitlines()):
        line = line.strip()
        match = _SUMMARY.match(line)
        if match and (match.group(1) == "no tests ran" or _COUNT.search(match.group(1))) and (" in " in line or "=" in line):
            summary = match.group(1)
            break
    if summary is None:
        return None
    counts = Counter()
    for number, word in _COUNT.findall(summary):
        if word in _COUNT_WORDS:
            counts[_COUNT_WORDS[word]] += int(number)
    reported = sum(counts[k] for k in ("passed", "failed", "skipped", "xfailed", "xpassed", "errors"))
    header = _COLLECTED.search(text)
    workers = None if header else _XDIST.search(text)
    collected, outside = reported, 0
    if header or workers:
        # The header counts deselected tests; they were found but not selected.
        collected = int((header or workers).group(1)) - counts["deselected"]
    if header:
        outside = sum(int(n) for n in _OUTSIDE_ITEMS.findall(header.group(2)))
    return TestCounts("pytest", collected, **{k: counts[k] for k in _COUNT_WORDS.values()},
                      unreported=max(0, collected - (reported - outside)))


def _unittest_counts(text: str) -> Optional[TestCounts]:
    ran, results = _UNITTEST.findall(text), _UNITTEST_RESULT.findall(text)
    if not ran or not results:
        return None
    total = int(ran[-1])
    parts = {k.strip(): int(v) for k, _, v in (p.partition("=") for p in results[-1][1].split(",")) if v.strip().isdigit()}
    failed, errors = parts.get("failures", 0), parts.get("errors", 0)
    skipped, xfailed, xpassed = parts.get("skipped", 0), parts.get("expected failures", 0), parts.get("unexpected successes", 0)
    return TestCounts("unittest", total, max(0, total - failed - errors - skipped - xfailed - xpassed),
                      failed, errors, skipped, xfailed, xpassed)


def parse_test_counts(stdout: str, stderr: str = "") -> Optional[TestCounts]:
    """Counts from the final pytest summary line, or from unittest's report; None when neither is present."""
    clean_out, clean_err = _ANSI.sub("", stdout), _ANSI.sub("", stderr)
    return _pytest_counts(clean_out) or _unittest_counts(clean_err) or _unittest_counts(clean_out)


def parse_junit(data: Optional[bytes]) -> Optional[dict]:
    """``{test id: outcome}`` from a pytest JUnit report; None when missing or unreadable."""
    if not data or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        return None  # pytest never writes a DTD, and entity expansion is an attack surface
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        return None
    outcomes: dict = {}
    for case in root.iter("testcase"):
        outcome = "passed"
        for child in case:
            if child.tag == "error":
                outcome = "error"
            elif child.tag == "failure":
                outcome = "failed"
            elif child.tag == "skipped":
                outcome = "xfailed" if "xfail" in (child.get("type") or "") else "skipped"
        test_id = f"{case.get('classname') or ''}::{case.get('name') or ''}"
        previous = outcomes.get(test_id)
        if previous is None or _SEVERITY[outcome] > _SEVERITY[previous]:
            outcomes[test_id] = outcome
    return outcomes


def counts_from_outcomes(outcomes: Mapping[str, str]) -> TestCounts:
    tally = Counter(outcomes.values())
    return TestCounts("pytest", len(outcomes), tally["passed"], tally["failed"], tally["error"], tally["skipped"],
                      tally["xfailed"])


@dataclass(frozen=True)
class TestAnalysis:
    __test__ = False  # not a pytest class

    status: str  # pass | fail | timeout | error
    record_status: Optional[str]  # None when the stage passed
    detail: dict = field(default_factory=dict)


def compare_with_baseline(counts: Optional[TestCounts], outcomes: Optional[Mapping[str, str]], baseline: Mapping) -> dict:
    """Differences against the ``detail`` of an old-version ``tests`` stage.

    Ids absent now while the total is unchanged are reported but do not count
    as loss: parametrised ids can legitimately embed library-dependent text.
    """
    old_counts, old_outcomes = baseline.get("counts") or {}, baseline.get("outcomes") or {}
    result = {"collection_loss": 0, "extra_not_executed": 0, "missing_tests": [], "newly_skipped": []}
    if counts is not None and counts.collected is not None and old_counts.get("collected") is not None:
        result["collection_loss"] = max(0, old_counts["collected"] - counts.collected)
        before = sum(old_counts.get(k, 0) for k in ("skipped", "xfailed", "deselected"))
        result["extra_not_executed"] = max(0, counts.not_executed - before)
    if outcomes is not None and old_outcomes:
        result["collection_loss"] = max(result["collection_loss"], len(old_outcomes) - len(outcomes))
        result["missing_tests"] = sorted(set(old_outcomes) - set(outcomes))
        result["newly_skipped"] = sorted(t for t, o in outcomes.items()
                                         if o in SKIP_OUTCOMES and old_outcomes.get(t, "skipped") not in SKIP_OUTCOMES)
    return result


def analyse_tests(result: ExecResult, junit: Optional[bytes] = None, *, min_collected: Optional[int] = None,
                  baseline: Optional[Mapping] = None, keep_outcomes: bool = False,
                  patched: bool = False) -> TestAnalysis:
    """Classify one test run. ``baseline`` is the ``detail`` of the old-version ``tests`` stage.

    A ``patched`` run that would pass needs something to compare its collection
    with; without a baseline or ``min_collected`` it is a harness error.
    """
    if result.timed_out:
        return TestAnalysis("timeout", TIMEOUT, {"category": "timeout"})
    outcomes = parse_junit(junit)
    counts = parse_test_counts(result.stdout, result.stderr) or (counts_from_outcomes(outcomes) if outcomes else None)
    detail: dict = {
        "counts": None if counts is None else counts.to_dict(),
        "test_ids_sha256": None if outcomes is None else
        hashlib.sha256("\n".join(sorted(outcomes)).encode("utf-8", "surrogatepass")).hexdigest(),
        "failed_tests": sorted(t for t, o in (outcomes or {}).items() if o in ("failed", "error")),
        "baseline": "compared" if baseline is not None else "absent",
        "min_collected": min_collected,
    }
    if keep_outcomes:
        detail["outcomes"] = outcomes
    if baseline is not None:
        detail["comparison"] = compare_with_baseline(counts, outcomes, baseline)
    if missing_tool(result):
        return TestAnalysis("error", INFRASTRUCTURE_ERROR, {**detail, "category": "missing_artifact"})

    problems = _collection_problems(counts, detail.get("comparison"), min_collected)
    detail["collection_problems"] = problems
    if result.exit_code == 5 and counts is not None and not counts.collected:
        return TestAnalysis("fail", COLLECTION_CHANGED, {**detail, "category": "no_tests_collected"})
    if result.exit_code != 0:
        category = "killed" if result.exit_code in (137, -9) else "tests_failed"
        if counts is not None and counts.framework == "pytest" and result.exit_code in (2, 3, 4):
            category = {2: "collection_error", 3: "internal_error", 4: "usage_or_conftest_error"}[result.exit_code]
        return TestAnalysis("fail", TEST_FAILURE, {**detail, "category": category})
    if counts is not None and counts.failed + counts.errors:
        return TestAnalysis("fail", TEST_FAILURE, {**detail, "category": "failures_despite_exit_0"})
    if problems:
        return TestAnalysis("fail", COLLECTION_CHANGED, {**detail, "category": "collection_changed"})
    if patched and baseline is None and min_collected is None:
        return TestAnalysis("error", INFRASTRUCTURE_ERROR,
                            {**detail, "category": "baseline_missing", "code": "baseline_missing"})
    return TestAnalysis("pass", None, detail)


def _collection_problems(counts, comparison, min_collected) -> list:
    if counts is None:
        return ["no test counts were reported"]
    problems = []
    if not counts.collected:
        problems.append("no tests were collected")
    elif not counts.passed + counts.xpassed:
        problems.append("no test passed")
    if counts.unreported:
        problems.append(f"{counts.unreported} collected tests produced no outcome")
    if min_collected is not None and (counts.collected or 0) < min_collected:
        problems.append(f"collected {counts.collected}, manifest expects at least {min_collected}")
    if comparison:
        if comparison["collection_loss"]:
            problems.append(f"{comparison['collection_loss']} fewer tests collected than the old-version baseline")
        skipped = max(comparison["extra_not_executed"], len(comparison["newly_skipped"]))
        if skipped:
            problems.append(f"{skipped} tests newly skipped, xfailed or deselected")
    return problems


def missing_tool(result: ExecResult) -> bool:
    """The command could not start: missing executable, script or runner module."""
    if result.exit_code in (126, 127):
        return True
    return result.exit_code in (1, 2) and not result.stdout.strip() and bool(_MISSING_TOOL.search(result.stderr.strip()))
