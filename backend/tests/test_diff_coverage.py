"""Diff coverage of the changed non-test Python lines in the code review
(`review_methods.diff_coverage`)."""

from __future__ import annotations

import json
import os
import sys

import pytest
from test_move_check import _agent, make_project, read_methods
from test_review_session import ReviewGW, _incomplete, _run, _setup, _state
from test_static_review import _approvable

from app import review_evidence, review_methods
from app.db import session_scope
from app.models import Project, StoryStatus
from app.runner import StoryRunner

# `fee` gets an `if` whose body no test reaches; the test file never counts
DIFF = """\
diff --git a/app/pay.py b/app/pay.py
--- a/app/pay.py
+++ b/app/pay.py
@@ -1,2 +1,6 @@
 def fee(amount):
+    # big amounts pay double
+    if amount > 100:
+        return amount * 2
+
+    amount += 1
     return amount
diff --git a/tests/test_pay.py b/tests/test_pay.py
--- a/tests/test_pay.py
+++ b/tests/test_pay.py
@@ -1,1 +1,3 @@
 from app.pay import fee
+def test_fee():
+    assert fee(1) == 2
"""
COVERAGE = {
    "files": {
        "app/pay.py": {"executed_lines": [1, 3, 6, 7], "missing_lines": [4]},
        "tests/test_pay.py": {"executed_lines": [1, 2, 3], "missing_lines": []},
    }
}
FLAGS = review_evidence.SessionFlags()


def _measure(min_percent: float = 80, coverage: dict = COVERAGE):
    changed = review_evidence.changed_python_lines(DIFF)
    return review_evidence.diff_coverage(changed, coverage, min_percent)


# ---- the pure functions -----------------------------------------------------------


def test_changed_python_lines_are_the_added_non_test_py_lines():
    assert review_evidence.changed_python_lines(DIFF) == {"app/pay.py": [3, 4, 6]}
    other = DIFF.replace("app/pay.py", "app/pay.ts")
    assert review_evidence.changed_python_lines(other) == {}


def test_fixture_reports_the_untested_branch_and_the_percentage():
    cov = _measure()
    # lines 3, 4 and 6 count; only the `if` body is missing
    assert cov.uncovered == [("app/pay.py", 4)]
    assert cov.total == 3
    assert cov.percent == pytest.approx(200 / 3)
    assert cov.passed is False
    whole = {"files": {"app/pay.py": {"executed_lines": [1, 3, 6, 7], "missing_lines": [4, 9]}}}
    changed = {"app/pay.py": [1, 3, 4, 6]}
    cov = review_evidence.diff_coverage(changed, whole, 75)
    assert (cov.percent, cov.uncovered, cov.passed) == (75.0, [("app/pay.py", 4)], True)


def test_a_line_counts_only_when_coverage_knows_it():
    cov = review_evidence.diff_coverage({"app/pay.py": [3, 4, 5, 99]}, COVERAGE, 50)
    assert (cov.total, cov.percent, cov.passed) == (2, 50.0, True)
    none = review_evidence.diff_coverage({"app/other.py": [1, 2]}, COVERAGE, 80)
    assert (none.percent, none.uncovered, none.passed, none.total) == (100.0, [], True, 0)
    assert none.note == "no changed executable lines"


def test_paths_match_by_suffix_on_a_slash_boundary_longest_first():
    files = {
        "pay.py": {"executed_lines": [], "missing_lines": [1]},
        "app/pay.py": {"executed_lines": [1], "missing_lines": []},
        "xapp/pay.py": {"executed_lines": [], "missing_lines": [1]},
    }
    cov = review_evidence.diff_coverage({"backend/app/pay.py": [1]}, {"files": files}, 80)
    assert (cov.percent, cov.uncovered) == (100.0, [])
    # the report may carry absolute paths
    files = {"/work/repo/app/pay.py": {"executed_lines": [], "missing_lines": [1]}}
    cov = review_evidence.diff_coverage({"app/pay.py": [1]}, {"files": files}, 80)
    assert cov.uncovered == [("app/pay.py", 1)]
    # `notapp/pay.py` does not end with `/app/pay.py`
    files = {"notapp/pay.py": {"executed_lines": [], "missing_lines": [1]}}
    assert review_evidence.diff_coverage({"app/pay.py": [1]}, {"files": files}, 80).total == 0


def test_coverage_commands():
    probe, wrapped, report = review_evidence.coverage_commands(
        "cd backend && uv run pytest -q tests/test_pay.py"
    )
    assert probe == "cd backend && uv run coverage --version"
    assert wrapped == (
        "cd backend && uv run coverage run --source=. --data-file=.fubala-diffcov "
        "-m pytest -q tests/test_pay.py"
    )
    assert report == (
        "cd backend && uv run coverage json --data-file=.fubala-diffcov "
        "-o .fubala-diffcov.json -q && cat .fubala-diffcov.json"
    )
    probe, wrapped, _ = review_evidence.coverage_commands("pytest -k pytest")
    assert probe == "coverage --version"
    # only the first `pytest` token is replaced
    assert wrapped == (
        "coverage run --source=. --data-file=.fubala-diffcov -m pytest -k pytest"
    )
    assert review_evidence.coverage_commands("make test") is None
    assert review_evidence.coverage_commands("npx vitest run") is None


# ---- ledger: decide and render ----------------------------------------------------


def test_below_the_threshold_an_approval_becomes_changes_requested():
    ledger = _approvable(diff_coverage=_measure(80))
    assert review_evidence.decide("approved", ledger, FLAGS) == (
        "rejected", "diff coverage 66.7% < 80%: app/pay.py:4",
    )  # fmt: skip
    section = review_evidence.render_section(ledger).split("### DIFF COVERAGE", 1)[1]
    assert section == "\n\n66.7% of 3 changed lines (min 80%)\n- `app/pay.py:4`\n"


@pytest.mark.parametrize("min_percent", [200 / 3, 50, 0])
def test_at_or_above_the_threshold_the_approval_stands(min_percent):
    cov = _measure(min_percent)
    assert cov.passed is True
    assert review_evidence.decide("approved", _approvable(diff_coverage=cov), FLAGS) == (
        "approved", None,
    )  # fmt: skip


def test_no_changed_executable_lines_is_100_percent():
    cov = _measure(coverage={"files": {}})
    ledger = _approvable(diff_coverage=cov)
    assert review_evidence.decide("approved", ledger, FLAGS) == ("approved", None)
    assert (
        "### DIFF COVERAGE\n\n100.0% of 0 changed lines (min 80%) - no changed executable lines"
        in review_evidence.render_section(ledger)
    )


def test_method_off_says_off_and_leaves_the_verdict():
    ledger = _approvable(diff_coverage_off=True)
    assert review_evidence.decide("approved", ledger, FLAGS) == ("approved", None)
    assert (
        "### DIFF COVERAGE\n\noff (review_methods.diff_coverage.enabled = false)"
        in review_evidence.render_section(ledger)
    )


@pytest.mark.parametrize(
    "cause", ["coverage not installed", "unsupported test command", "no changed-test run"]
)
def test_method_on_without_a_result_is_incomplete_with_the_cause(cause):
    ledger = _approvable(diff_coverage_error=cause)
    assert review_evidence.decide("approved", ledger, FLAGS) == (
        "incomplete", f"diff coverage: {cause}",
    )  # fmt: skip
    assert f"### DIFF COVERAGE\n\nincomplete ({cause})" in review_evidence.render_section(ledger)


def test_a_reviewer_rejection_stands_and_other_evidence_comes_first():
    ledger = _approvable(diff_coverage_error="coverage not installed")
    assert review_evidence.decide("rejected", ledger, FLAGS) == ("rejected", None)
    ledger = _approvable(diff_coverage=_measure(80))
    assert review_evidence.decide("rejected", ledger, FLAGS) == ("rejected", None)
    ledger.mutations_block = False
    assert review_evidence.decide("approved", ledger, FLAGS)[0] == "incomplete"


# ---- the baseline run under coverage ----------------------------------------------

COMMAND = "uv run pytest -q tests/test_pay.py"
PROBE, WRAPPED, REPORT = review_evidence.coverage_commands(COMMAND)


def _baseline(answers: dict, command: str = COMMAND, budget: float = 60.0):
    """`_coverage_baseline` against canned (rc, output) per command: the
    result, the ledger and the commands run, in order."""
    ran: list[str] = []

    def run_tests(cmd: str, timeout: float) -> tuple[int, str]:
        ran.append(cmd)
        return answers.get(cmd, (0, ""))

    ledger = review_evidence.Ledger(diff_coverage_error="no changed-test run")
    changed = review_evidence.changed_python_lines(DIFF)
    rc, out, seconds = StoryRunner._coverage_baseline(
        run_tests, command, budget, ledger, (changed, 80)
    )
    assert seconds >= 0
    return (rc, out), ledger, ran


def test_baseline_under_coverage_records_the_result_and_cleans_up():
    result, ledger, ran = _baseline(
        {WRAPPED: (0, "1 passed"), REPORT: (0, json.dumps(COVERAGE) + "\nstderr:\nnoise")}
    )
    assert result == (0, "1 passed")
    assert ran == [PROBE, WRAPPED, REPORT, review_evidence.COVERAGE_CLEANUP]
    assert ledger.diff_coverage_error == ""
    assert ledger.diff_coverage.uncovered == [("app/pay.py", 4)]
    assert ledger.diff_coverage.min_percent == 80


def test_missing_coverage_runs_the_unwrapped_baseline():
    result, ledger, ran = _baseline(
        {PROBE: (1, "error: Failed to spawn: `coverage`"), COMMAND: (1, "1 failed")}
    )
    # the baseline is the plain command's result, red included
    assert result == (1, "1 failed")
    assert ran == [PROBE, COMMAND, review_evidence.COVERAGE_CLEANUP]
    assert ledger.diff_coverage is None
    assert ledger.diff_coverage_error == "coverage not installed"


@pytest.mark.parametrize(
    "output", ["/usr/bin/python: No module named coverage", "sh: 1: coverage: not found"]
)
def test_a_wrapped_run_without_coverage_is_rerun_unwrapped(output):
    result, ledger, ran = _baseline({WRAPPED: (1, output), COMMAND: (0, "1 passed")})
    assert result == (0, "1 passed")
    assert ran == [PROBE, WRAPPED, COMMAND, review_evidence.COVERAGE_CLEANUP]
    assert ledger.diff_coverage is None
    assert ledger.diff_coverage_error == "coverage not installed"


@pytest.mark.parametrize(
    ("report", "cause"),
    [
        ((2, "No data to report."), "coverage report failed (rc 2)"),
        ((124, "verify timed out after 5s"), "coverage report timed out"),
        ((0, "not json"), "unparsable coverage JSON"),
        ((0, '{"meta": {}}'), "unparsable coverage JSON"),
    ],
)
def test_a_failed_report_is_an_error_and_keeps_the_baseline(report, cause):
    result, ledger, ran = _baseline({WRAPPED: (0, "1 passed"), REPORT: report})
    assert result == (0, "1 passed")
    assert ledger.diff_coverage is None
    assert ledger.diff_coverage_error == cause
    assert ran[-1] == review_evidence.COVERAGE_CLEANUP


def test_probe_timeout_and_unsupported_command_fall_back():
    result, ledger, ran = _baseline({PROBE: (124, ""), COMMAND: (0, "ok")})
    assert result == (0, "ok")
    assert ledger.diff_coverage_error == "coverage probe timed out"
    result, ledger, ran = _baseline({"make test": (0, "ok")}, command="make test")
    assert result == (0, "ok")
    assert ran == ["make test"]
    assert ledger.diff_coverage_error == "unsupported test command"


def test_cleanup_runs_when_the_baseline_raises():
    ran: list[str] = []

    def run_tests(cmd: str, timeout: float) -> tuple[int, str]:
        ran.append(cmd)
        if cmd == WRAPPED:
            raise RuntimeError("pod gone")
        return 0, ""

    with pytest.raises(RuntimeError):
        StoryRunner._coverage_baseline(
            run_tests, COMMAND, 60.0, review_evidence.Ledger(), ({}, 80)
        )
    assert ran == [PROBE, WRAPPED, review_evidence.COVERAGE_CLEANUP]


# ---- the code review ----------------------------------------------------------------

PYTEST_STUB = f"#!/bin/sh\nexec {sys.executable} check.py\n"
# calc.py line 2 (`return a + b`) is the changed line no test runs
COVERAGE_STUB = f"""#!/bin/sh
case "$1" in
  --version) exit 0 ;;
  run) touch .fubala-diffcov; exec {sys.executable} check.py ;;
  json) echo '{{"files": {{"calc.py": {{"executed_lines": [1], "missing_lines": [2]}}}}}}' \\
    > .fubala-diffcov.json ;;
esac
"""


def _review(tmp_path, monkeypatch, *, method: dict | None, coverage: bool = True):
    """The review of _setup's diff with a stub `pytest` (and `coverage`) first
    on PATH; the ledgers handed to phase B are kept on `r.ledgers`."""
    r, _wt = _setup(tmp_path, monkeypatch, gw=ReviewGW(), test_command="pytest -q")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, text in (("pytest", PYTEST_STUB), ("coverage", COVERAGE_STUB)):
        if name == "pytest" or coverage:
            (stubs / name).write_text(text)
            (stubs / name).chmod(0o755)
    # no real coverage behind the stubs: a minimal PATH
    monkeypatch.setenv("PATH", os.pathsep.join([str(stubs), "/usr/bin", "/bin"]))
    if method is not None:
        with session_scope(r.engine) as db:
            db.get(Project, "p1").review_methods = json.dumps({"diff_coverage": method})
    review_commands = r._review_commands
    r.ledgers = []

    def spy(story_id, ledger, *args, **kw):
        r.ledgers.append(ledger)
        return review_commands(story_id, ledger, *args, **kw)

    r._review_commands = spy
    _run(r)
    return r


def test_review_below_the_threshold_requests_changes(tmp_path, monkeypatch):
    r = _review(tmp_path, monkeypatch, method={"enabled": True})
    status, verdict, review, _e, notes = _state(r)
    # changes requested: back to the coder, with the lines as the reason
    assert (status, verdict) == (StoryStatus.QUEUED, "rejected")
    cause = "diff coverage 50.0% < 80%: calc.py:2"
    assert any(n.get("code_review_reject") and n["reason"] == cause for n in notes)
    assert f"VERDICT: CHANGES REQUESTED - {cause}" in review
    assert "### DIFF COVERAGE\n\n50.0% of 2 changed lines (min 80%)\n- `calc.py:2`" in review
    (ledger,) = r.ledgers
    # the ledger keeps the plain command; the mutation still ran
    assert ledger.test_run.command == "pytest -q tests/test_calc.py"
    assert ledger.test_run.passed
    assert [m.status for m in ledger.mutations] == ["killed"]


def test_review_at_the_threshold_approves(tmp_path, monkeypatch):
    r = _review(tmp_path, monkeypatch, method={"enabled": True, "min_percent": 50})
    _status, verdict, review, _e, _n = _state(r)
    assert verdict == "approved"
    assert "### DIFF COVERAGE\n\n50.0% of 2 changed lines (min 50%)\n- `calc.py:2`" in review


def test_review_without_coverage_is_incomplete_and_keeps_the_baseline(tmp_path, monkeypatch):
    r = _review(tmp_path, monkeypatch, method={"enabled": True}, coverage=False)
    _incomplete(r, "diff coverage: coverage not installed")
    assert "### DIFF COVERAGE\n\nincomplete (coverage not installed)" in _state(r)[2]
    (ledger,) = r.ledgers
    # the baseline and the mutation are those of the unwrapped command
    assert (ledger.test_run.command, ledger.test_run.rc) == ("pytest -q tests/test_calc.py", 0)
    assert [m.status for m in ledger.mutations] == ["killed"]
    assert ledger.skipped == []


def test_review_with_the_method_off_says_off(tmp_path, monkeypatch):
    r = _review(tmp_path, monkeypatch, method=None)
    _status, verdict, review, _e, _n = _state(r)
    assert verdict == "approved"
    assert "### DIFF COVERAGE\n\noff (review_methods.diff_coverage.enabled = false)" in review
    (ledger,) = r.ledgers
    assert ledger.diff_coverage is None and ledger.diff_coverage_error == ""


def test_review_without_changed_tests_has_no_coverage_result(tmp_path, monkeypatch):
    r, _wt = _setup(tmp_path, monkeypatch, gw=ReviewGW(), with_tests=False)
    with session_scope(r.engine) as db:
        db.get(Project, "p1").review_methods = json.dumps(
            {"diff_coverage": {"enabled": True}}
        )
    _run(r)
    assert _state(r)[1] == "incomplete"
    assert "### DIFF COVERAGE\n\nincomplete (no changed-test run)" in _state(r)[2]


# ---- review_methods setting -------------------------------------------------------


def test_default_is_off_at_80_percent():
    assert review_methods.DEFAULTS["diff_coverage"] == {"enabled": False, "min_percent": 80}
    assert review_methods.effective(None)["mutation"] == review_methods.DEFAULTS["mutation"]


@pytest.mark.parametrize("value", [0, 100, 80, 72.5])
def test_validate_accepts_a_percentage(value):
    patch = {"diff_coverage": {"enabled": True, "min_percent": value}}
    assert review_methods.validate(patch) == patch


@pytest.mark.parametrize(
    "values",
    [
        {"min_percent": -1},
        {"min_percent": 100.5},
        {"min_percent": True},
        {"min_percent": "80"},
        {"min_percent": None},
        {"enabled": 1},
        {"threshold": 80},
    ],
)
def test_validate_refuses(values):
    with pytest.raises(ValueError, match="diff_coverage"):
        review_methods.validate({"diff_coverage": values})


def test_loosens_on_off_and_on_a_lower_min_percent():
    current = review_methods.effective(None)
    current["diff_coverage"] = {"enabled": True, "min_percent": 80}

    def loosens(values):
        return review_methods.loosens(current, {"diff_coverage": values})

    assert loosens({"enabled": False})
    assert loosens({"min_percent": 79.9})
    assert loosens({"enabled": True, "min_percent": 0})
    assert not loosens({"min_percent": 80})
    assert not loosens({"min_percent": 90})
    assert not loosens({"enabled": True})
    current["diff_coverage"]["enabled"] = False
    assert not loosens({"enabled": False})


def test_api_patch_round_trip(client, tmp_path):
    url = make_project(client, tmp_path)
    assert read_methods(client, url)["diff_coverage"] == {"enabled": False, "min_percent": 80}
    res = client.patch(
        url, json={"review_methods": {"diff_coverage": {"enabled": True, "min_percent": 72.5}}}
    )
    assert res.status_code == 200
    expected = {
        **review_methods.DEFAULTS, "diff_coverage": {"enabled": True, "min_percent": 72.5}
    }
    assert res.json()["review_methods"] == expected
    assert read_methods(client, url) == expected
    bad = client.patch(url, json={"review_methods": {"diff_coverage": {"min_percent": 101}}})
    assert bad.status_code == 422
    assert read_methods(client, url) == expected


def test_agent_may_not_lower_min_percent(client, tmp_path, monkeypatch):
    url = make_project(client, tmp_path)
    client.patch(url, json={"review_methods": {"diff_coverage": {"enabled": True}}})
    _agent(monkeypatch)

    def patch(values):
        return client.patch(url, json={"review_methods": {"diff_coverage": values}})

    lower = patch({"min_percent": 50})
    assert lower.status_code == 403
    assert lower.json()["detail"].startswith("human-only action loosen review_methods")
    assert patch({"enabled": False}).status_code == 403
    assert patch({"min_percent": 90}).status_code == 200
    assert read_methods(client, url)["diff_coverage"] == {"enabled": True, "min_percent": 90}


def test_the_coverage_run_drops_the_xdist_flags():
    _, wrapped, _ = review_evidence.coverage_commands(
        "uv run pytest -q -n auto --maxprocesses=4 tests/test_pay.py"
    )
    assert wrapped.endswith("-m pytest -q tests/test_pay.py")
