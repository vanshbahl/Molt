"""Classification of command results. Outputs are synthetic but follow real tool formats."""

import pytest

from molt.verification import diagnostics as diag
from molt.verification.environment import ExecResult


def result(exit_code=0, stdout="", stderr="", timed_out=False):
    return ExecResult(("cmd",), None if timed_out else exit_code, stdout, stderr, 0.1, timed_out)


def junit(**outcomes):
    child = {"passed": "", "failed": "<failure/>", "error": "<error/>", "skipped": '<skipped type="pytest.skip"/>',
             "xfailed": '<skipped type="pytest.xfail"/>'}
    cases = "".join(f'<testcase classname="t" name="{n}">{child[o]}</testcase>' for n, o in outcomes.items())
    return f"<testsuites><testsuite>{cases}</testsuite></testsuites>".encode()


@pytest.mark.parametrize("text,expected", [
    ("collected 4 items\n\n==== 2 passed, 1 failed, 1 skipped in 0.12s ====\n", (4, 2, 1, 0, 1)),
    ("..\n2 passed in 0.01s\n", (2, 2, 0, 0, 0)),
    ("\x1b[32m\x1b[1m3 passed\x1b[0m\x1b[32m in 0.01s\x1b[0m\n", (3, 3, 0, 0, 0)),
    ("collected 5 items / 2 deselected / 3 selected\n==== 3 passed, 2 deselected, 1 warning in 65.10s (0:01:05) ====\n", (3, 3, 0, 0, 0)),
    ("collected 1 item / 1 error\n=== 1 error in 0.05s ===\n", (1, 0, 0, 1, 0)),
    ("==== no tests ran in 0.00s ====\n", (0, 0, 0, 0, 0)),
    ("4 workers [8 items]\n==== 8 passed in 1.00s ====\n", (8, 8, 0, 0, 0)),
])
def test_pytest_counts(text, expected):
    c = diag.parse_test_counts(text)
    assert (c.collected, c.passed, c.failed, c.errors, c.skipped) == expected


def test_last_summary_line_wins_and_prose_is_ignored():
    assert diag.parse_test_counts("9 passed in 1.0s\nlog\n1 failed in 2.0s\n").failed == 1
    for text in ("", "all good", "processed 3 passed items", "3 passed"):
        assert diag.parse_test_counts(text) is None


def test_unittest_counts():
    c = diag.parse_test_counts("", "Ran 7 tests in 0.01s\n\nFAILED (failures=1, errors=2, skipped=1)\n")
    assert (c.framework, c.collected, c.passed, c.failed, c.errors, c.skipped) == ("unittest", 7, 3, 1, 2, 1)
    assert diag.parse_test_counts("", "Ran 2 tests in 0.01s\n\nOK\n").passed == 2


def test_junit_parsing():
    assert diag.parse_junit(junit(a="passed", b="xfailed", c="error")) == {"t::a": "passed", "t::b": "xfailed", "t::c": "error"}
    assert diag.parse_junit(None) is None and diag.parse_junit(b"<broken") is None
    assert diag.parse_junit(b'<!DOCTYPE x [<!ENTITY a "b">]><x/>') is None


def baseline(**outcomes):
    parsed = diag.parse_junit(junit(**outcomes))
    return {"counts": diag.counts_from_outcomes(parsed).to_dict(), "outcomes": parsed}


def test_clean_pass_against_baseline():
    a = diag.analyse_tests(result(0, "2 passed in 0.1s"), junit(a="passed", b="passed"),
                           min_collected=2, baseline=baseline(a="passed", b="passed"))
    assert (a.status, a.record_status) == ("pass", None)
    assert a.detail["comparison"]["missing_tests"] == [] and a.detail["baseline"] == "compared"


def test_collection_loss_and_new_skips_are_not_a_pass():
    lost = diag.analyse_tests(result(0, "1 passed in 0.1s"), junit(a="passed"), baseline=baseline(a="passed", b="passed"))
    assert lost.record_status == diag.COLLECTION_CHANGED and lost.detail["comparison"]["missing_tests"] == ["t::b"]
    for outcome, summary in (("skipped", "1 passed, 1 skipped in 0.1s"), ("xfailed", "1 passed, 1 xfailed in 0.1s")):
        skipped = diag.analyse_tests(result(0, summary), junit(a="passed", b=outcome), baseline=baseline(a="passed", b="passed"))
        assert skipped.record_status == diag.COLLECTION_CHANGED
        assert skipped.detail["comparison"]["newly_skipped"] == ["t::b"]


def test_skip_swapped_for_another_is_still_detected():
    a = diag.analyse_tests(result(0, "1 passed, 1 skipped in 0.1s"), junit(a="skipped", b="passed"),
                           baseline=baseline(a="passed", b="skipped"))
    assert a.record_status == diag.COLLECTION_CHANGED and a.detail["comparison"]["newly_skipped"] == ["t::a"]


def test_renamed_parameter_ids_are_reported_without_failing():
    a = diag.analyse_tests(result(0, "1 passed in 0.1s"), junit(new="passed"), baseline=baseline(old="passed"))
    assert a.record_status is None and a.detail["comparison"]["missing_tests"] == ["t::old"]


def test_count_only_comparison_works_without_junit():
    a = diag.analyse_tests(result(0, "2 passed, 1 deselected in 0.1s"), None, baseline=baseline(a="passed", b="passed", c="passed"))
    assert a.record_status == diag.COLLECTION_CHANGED


def test_minimum_collection():
    assert diag.analyse_tests(result(0, "2 passed in 0.1s"), min_collected=3).record_status == diag.COLLECTION_CHANGED
    assert diag.analyse_tests(result(0, "silent"), min_collected=3).record_status == diag.COLLECTION_CHANGED
    assert diag.analyse_tests(result(5, "no tests ran in 0.0s")).record_status == diag.COLLECTION_CHANGED


def test_a_pass_needs_evidence_of_a_passed_test():
    silent = diag.analyse_tests(result(0, "custom script ok"))
    assert silent.record_status == diag.COLLECTION_CHANGED
    assert silent.detail["counts"] is None and silent.detail["baseline"] == "absent"
    for summary in ("3 skipped in 0.1s", "3 xfailed in 0.1s"):
        a = diag.analyse_tests(result(0, summary), min_collected=3)
        assert a.record_status == diag.COLLECTION_CHANGED and a.detail["collection_problems"] == ["no test passed"]
    assert diag.analyse_tests(result(0, "3 xpassed in 0.1s")).record_status is None


def test_patched_run_without_any_collection_reference_is_not_a_success():
    passing = result(0, "3 passed in 0.1s")
    a = diag.analyse_tests(passing, patched=True)
    assert (a.status, a.record_status) == ("error", diag.INFRASTRUCTURE_ERROR)
    assert a.detail["code"] == a.detail["category"] == "baseline_missing" and a.detail["baseline"] == "absent"
    assert diag.analyse_tests(passing, patched=True, min_collected=3).record_status is None
    assert diag.analyse_tests(passing, patched=True, baseline=baseline(a="passed")).record_status is None
    assert diag.analyse_tests(passing).record_status is None  # unmodified trees establish the baseline
    assert diag.analyse_tests(result(1, "1 failed in 0.1s"), patched=True).record_status == diag.TEST_FAILURE


@pytest.mark.parametrize("header", ["collected 10 items", "collecting ... collected 10 items", "2 workers [10 items]",
                                    "collected 12 items / 2 deselected / 10 selected"])
def test_session_that_stops_early_with_exit_0(header):
    summary = "3 passed, 2 deselected in 0.1s" if "deselected" in header else "3 passed in 0.1s"
    a = diag.analyse_tests(result(0, f"{header}\n\n{summary}\n"), min_collected=10)
    assert a.record_status == diag.COLLECTION_CHANGED and a.detail["counts"]["unreported"] == 7


def test_module_level_skips_do_not_stand_in_for_missing_outcomes():
    complete = "collected 2 items / 1 skipped\n\n2 passed, 1 skipped in 0.1s\n"
    assert diag.parse_test_counts(complete).unreported == 0
    assert diag.parse_test_counts(complete.replace("2 passed", "1 passed")).unreported == 1


def test_fewer_junit_cases_than_the_baseline_is_a_loss():
    a = diag.analyse_tests(result(0, "2 passed in 0.1s"), junit(a="passed"), baseline=baseline(a="passed", b="passed"))
    assert a.record_status == diag.COLLECTION_CHANGED and a.detail["comparison"]["collection_loss"] == 1


def test_empty_unittest_run_is_the_same_on_every_python():
    old = diag.analyse_tests(result(0, "", "Ran 0 tests in 0.000s\n\nOK\n"))
    new = diag.analyse_tests(result(5, "", "Ran 0 tests in 0.000s\n\nNO TESTS RAN\n"))
    assert old.record_status == new.record_status == diag.COLLECTION_CHANGED


def test_failures_keep_their_meaning_even_when_collection_shrinks():
    a = diag.analyse_tests(result(2, "collected 0 items / 1 error\n=== 1 error in 0.1s ==="), junit(mod="error"),
                           min_collected=5, baseline=baseline(a="passed", b="passed"))
    assert a.record_status == diag.TEST_FAILURE and a.detail["category"] == "collection_error"
    assert a.detail["collection_problems"]
    assert diag.analyse_tests(result(1, "1 failed in 0.1s")).detail["category"] == "tests_failed"
    assert diag.analyse_tests(result(137, "")).detail["category"] == "killed"
    assert diag.analyse_tests(result(0, "1 failed, 1 passed in 0.1s")).record_status == diag.TEST_FAILURE


def test_missing_tool_is_infrastructure():
    for r in (result(127, "", "exec: \"nope\": not found"), result(1, "", "/usr/local/bin/python: No module named pytest\n"),
              result(2, "", "python: can't open file '/work/run.py': [Errno 2] No such file or directory\n")):
        assert diag.analyse_tests(r).record_status == diag.INFRASTRUCTURE_ERROR
    traceback = result(1, "", "Traceback (most recent call last):\nModuleNotFoundError: No module named 'jwt.foo'\n")
    assert diag.analyse_tests(traceback).record_status == diag.TEST_FAILURE


def test_timeout():
    assert diag.analyse_tests(result(timed_out=True)).record_status == diag.TIMEOUT


def retry(total):
    return (f"#9 1.2 WARNING: Retrying (Retry(total={total}, connect=None)) after connection broken by "
            "'NewConnectionError('Temporary failure in name resolution')': /simple/x/\n")


def test_install_classification():
    cases = [
        (result(100, "", "  Temporary failure resolving 'deb.debian.org'\nE: Unable to locate package gcc"),
         diag.INFRASTRUCTURE_ERROR, "network_or_daemon"),
        (result(128, "", "fatal: unable to access: Could not resolve host: example.invalid"),
         diag.INFRASTRUCTURE_ERROR, "network_or_daemon"),
        # Recovered retries say nothing about a later failure; exhausted ones explain the missing release.
        (result(1, retry(4) + "error: command 'gcc' failed"), diag.INSTALL_FAILURE, "install_command_failed"),
        (result(1, retry(0) + "error: command 'gcc' failed"), diag.INSTALL_FAILURE, "install_command_failed"),
        (result(1, retry(4) + "ERROR: No matching distribution found for x==9"), diag.INSTALL_FAILURE, "missing_artifact"),
        (result(1, retry(1) + retry(0) + "ERROR: No matching distribution found for x==9"),
         diag.INFRASTRUCTURE_ERROR, "network_or_daemon"),
        (result(1, "ERROR: No matching distribution found for x==9"), diag.INSTALL_FAILURE, "missing_artifact"),
        (result(1, "", "error: command 'gcc' failed"), diag.INSTALL_FAILURE, "install_command_failed"),
        (result(1, "Temporary failure in name resolution\nERROR: No matching distribution found"),
         diag.INFRASTRUCTURE_ERROR, "network_or_daemon"),
        (result(timed_out=True), diag.TIMEOUT, "timeout"),
    ]
    for r, status, category in cases:
        assert diag.classify_install_failure(r) == (status, category)


def test_versions():
    assert diag.canonical_version("2.0") == diag.canonical_version("2.0.0") != diag.canonical_version("2.0.1")
    assert diag.canonical_version("1.10") != diag.canonical_version("1.1")
    assert diag.version_mismatches({"pyjwt": "2.0", "a-b": "1"}, {"PyJWT": "2.0.0", "A_b": "2"}) == [
        {"name": "a-b", "expected": "1", "installed": "2"}]
    assert diag.version_mismatches({"gone": "1"}, {})[0]["installed"] is None


def test_tail_is_bounded():
    s = diag.stage("tests", "fail", result(1, "x" * 10000))
    assert len(s["stdout_tail"]) == diag.TAIL_CHARS + 1 and s["exit_code"] == 1
