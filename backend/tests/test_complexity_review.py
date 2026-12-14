"""Dead code and complexity growth in the code review: the radon, lizard and
vulture parsers, the growth rule, the review_methods.complexity setting and
the runs in the review."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
from test_move_check import _agent, make_project, read_methods
from test_review_session import REVIEW_A, ReviewGW, _run, _setup, _state
from test_static_review import _approvable

from app import complexity_review, review_evidence, review_methods
from app.changed_lines import changed_lines
from app.complexity_review import ComplexityRun
from app.db import session_scope
from app.models import Project
from app.runner import StoryRunner

FIXTURES = Path(__file__).parent / "fixtures" / "complexity"
METHOD = {"enabled": True, "max_cc_growth": 5, "min_confidence": 60}

RADON = json.dumps(
    {
        "a.py": [
            {
                "type": "class", "name": "K", "complexity": 4, "lineno": 8, "endline": 11,
                "methods": [
                    {"type": "method", "classname": "K", "name": "m", "complexity": 3,
                     "lineno": 9, "endline": 11, "closures": []}
                ],
            },
            {"type": "method", "classname": "K", "name": "m", "complexity": 3,
             "lineno": 9, "endline": 11, "closures": []},
            {
                "type": "function", "name": "outer", "complexity": 2, "lineno": 13,
                "endline": 16,
                "closures": [
                    {"type": "function", "name": "inner", "complexity": 1, "lineno": 14,
                     "endline": 15, "closures": []}
                ],
            },
        ],
        "bad.py": {"error": "invalid syntax (<unknown>, line 1)"},
    }
)  # fmt: skip
LIZARD = (
    '4,3,27,1,4,"f@1-4@b.ts","b.ts","f","f ( a )",1,4\n'
    '1,2,14,1,1,"m@5-5@b.ts","b.ts","m","m ( x )",5,5\n'
)
VULTURE = (
    "a.py:1: unused import 'os' (90% confidence)\n"
    "a.py:13: unused function 'unused' (60% confidence)\n"
    'bad.py:1: invalid syntax at "def ("\n'
)


# ---- parsers ------------------------------------------------------------------


def test_parse_radon_flattens_methods_and_closures_and_marks_parse_errors():
    assert complexity_review.parse_radon(RADON) == {
        "a.py": [("K.m", 3, 9, 11), ("outer", 2, 13, 16), ("outer.inner", 1, 14, 15)],
        "bad.py": None,
    }
    assert complexity_review.parse_radon("{}") == {}
    for bad in ("", "Traceback (most recent call last):", "[]", '{"a.py": [{"type": "x"}]}'):
        assert complexity_review.parse_radon(bad) is None


def test_parse_lizard_reads_the_csv_rows():
    assert complexity_review.parse_lizard(LIZARD) == {"b.ts": [("f", 3, 1, 4), ("m", 2, 5, 5)]}
    assert complexity_review.parse_lizard("") == {}
    assert complexity_review.parse_lizard("Traceback (most recent call last):") is None
    assert complexity_review.parse_lizard('1,x,14,1,1,"m","b.ts","m","m",5,5') is None


def test_parse_vulture_keeps_findings_and_skips_syntax_error_lines():
    assert complexity_review.parse_vulture(VULTURE) == [
        ("a.py", 1, "unused import 'os' (90% confidence)"),
        ("a.py", 13, "unused function 'unused' (60% confidence)"),
    ]
    assert complexity_review.parse_vulture("") == []
    assert complexity_review.parse_vulture("Traceback (most recent call last):") is None


# ---- the growth rule ----------------------------------------------------------


def test_cc_growth_reports_only_changed_functions_past_the_threshold():
    base = {"a.py": [("f", 2, 1, 4), ("g", 2, 6, 9), ("h", 2, 11, 14)], "b.py": None}
    head = {
        "a.py": [
            ("f", 7, 1, 10),  # growth 5: at the threshold
            ("g", 8, 12, 20),  # growth 6
            ("h", 9, 22, 30),  # growth 7, but no changed line
            ("new", 7, 32, 40),  # not at base: base 1, growth 6
            ("small", 6, 42, 50),  # not at base: growth 5
        ],
        "b.py": [("f", 9, 1, 9)],  # did not parse at base: skipped
        "c.py": None,  # did not parse at head: skipped
        "d.py": [("f", 9, 1, 9)],  # no changed line
    }
    changed = {"a.py": {2, 20, 32, 45}, "b.py": {1}, "c.py": {1}}
    assert complexity_review.cc_growth(base, head, changed, 5) == [
        ("a.py", "g", 12, 2, 8), ("a.py", "new", 32, 1, 7),
    ]  # fmt: skip
    assert [f[1] for f in complexity_review.cc_growth(base, head, changed, 4)] == [
        "f", "g", "new", "small",
    ]  # fmt: skip


def test_cc_growth_matches_functions_of_one_name_in_source_order():
    base = {"a.ts": [("m", 6, 10, 12), ("m", 1, 1, 3)]}
    head = {"a.ts": [("m", 6, 1, 3), ("m", 6, 10, 12)]}
    assert complexity_review.cc_growth(base, head, {"a.ts": {2, 11}}, 0) == [("a.ts", "m", 1, 1, 6)]


# ---- runs: status rules -------------------------------------------------------


def test_runs_keep_findings_on_changed_lines_and_functions():
    run = complexity_review.vulture_run(3, VULTURE, {"a.py": {13}, "bad.py": {1}})
    assert (run.tool, run.status, run.cause) == ("vulture", "ok", "")
    assert run.findings == [("a.py", 13, "vulture unused function 'unused' (60% confidence)")]
    head = LIZARD.replace("4,3,27", "4,9,27")
    run = complexity_review.cc_run("lizard", (0, LIZARD), (1, head), {"b.ts": {2}}, 5)
    assert (run.tool, run.status) == ("lizard", "ok")
    assert run.findings == [("b.ts", 1, "f cc 3 -> 9")]
    # no base side: every function is new (base 1)
    run = complexity_review.cc_run("radon", None, (0, RADON), {"a.py": {10}}, 1)
    assert run.findings == [("a.py", 9, "K.m cc 1 -> 3")]


@pytest.mark.parametrize(
    ("tool", "rc", "output", "status", "cause"),
    [
        ("vulture", 127, "", "missing", "tool not found"),
        ("vulture", 1, "/usr/bin/python: No module named vulture", "missing", "tool not found"),
        ("vulture", 124, "", "timeout", "timed out"),
        ("vulture", 3, "garbage", "error", "unparseable output"),
        ("vulture", 2, "usage: vulture", "error", "failed (rc 2)"),
        ("radon", 127, "", "missing", "tool not found"),
        ("radon", 1, "/usr/bin/python: No module named radon", "missing", "tool not found"),
        ("radon", 124, "", "timeout", "timed out"),
        ("radon", 0, "garbage", "error", "unparseable output"),
        ("lizard", 127, "", "missing", "tool not found"),
        ("lizard", 124, "", "timeout", "timed out"),
        ("lizard", 1, "Traceback (most recent call last):", "error", "unparseable output"),
        ("lizard", 2, "usage: lizard", "error", "failed (rc 2)"),
    ],
)
def test_failed_run_makes_the_review_incomplete(tool, rc, output, status, cause):
    if tool == "vulture":
        run = complexity_review.vulture_run(rc, output, {})
    else:
        run = complexity_review.cc_run(tool, None, (rc, output), {}, 5)
        # a failed base side fails the run as well
        ok = "{}" if tool == "radon" else ""
        assert complexity_review.cc_run(tool, (rc, output), (0, ok), {}, 5).status == status
    assert (run.tool, run.status, run.cause) == (tool, status, cause)
    flags = review_evidence.SessionFlags()
    assert review_evidence.decide("approved", _approvable(complexity=[run]), flags) == (
        "incomplete", f"complexity: {tool} {cause}",
    )  # fmt: skip
    assert review_evidence.decide("rejected", _approvable(complexity=[run]), flags) == (
        "rejected", None,
    )  # fmt: skip
    section = review_evidence.render_section(review_evidence.Ledger(complexity=[run]))
    assert f"{tool}: incomplete ({cause})" in section.split("### COMPLEXITY", 1)[1]


# ---- ledger: render and decide ------------------------------------------------


def test_render_section_has_the_complexity_section_after_static():
    render = review_evidence.render_section
    off = render(review_evidence.Ledger(complexity_off=True))
    assert off.index("### STATIC FINDINGS") < off.index("### COMPLEXITY")
    assert "### COMPLEXITY\n\noff (review_methods.complexity.enabled = false)" in off
    ledger = _approvable(
        complexity=[
            ComplexityRun("vulture", "ok", "", [("dead.py", 5, "vulture unused function 'x'")]),
            ComplexityRun("radon", "ok", "", [("grow.py", 17, "grows cc 2 -> 8")]),
        ]
    )
    section = render(ledger).split("### COMPLEXITY", 1)[1]
    assert "vulture: 1 findings" in section and "radon: 1 findings" in section
    assert "- `dead.py:5 vulture unused function 'x'`" in section
    assert "- `grow.py:17 grows cc 2 -> 8`" in section
    assert "off (" not in section
    # findings alone do not change the verdict
    flags = review_evidence.SessionFlags()
    assert review_evidence.decide("approved", ledger, flags) == ("approved", None)
    assert review_evidence.decide("approved", _approvable(complexity_off=True), flags) == (
        "approved", None,
    )  # fmt: skip


# ---- review_methods.complexity setting ----------------------------------------


def test_complexity_defaults_off_and_validates():
    assert review_methods.effective(None)["complexity"] == {
        "enabled": False, "max_cc_growth": 5, "min_confidence": 60,
    }  # fmt: skip
    assert review_methods.validate({"complexity": {**METHOD, "max_cc_growth": 0}})
    assert review_methods.validate({"complexity": {"min_confidence": 100}})
    for bad in (
        {"enabled": 1},
        {"max_cc_growth": -1},
        {"max_cc_growth": True},
        {"max_cc_growth": "5"},
        {"min_confidence": 101},
        {"min_confidence": -1},
        {"min_confidence": False},
        {"min_confidence": 60.0},
        {"min_block_lines": 3},
    ):
        with pytest.raises(ValueError):
            review_methods.validate({"complexity": bad})
    on = {**review_methods.DEFAULTS, "complexity": METHOD}
    for loosening in ({"enabled": False}, {"max_cc_growth": 6}, {"min_confidence": 61}):
        assert review_methods.loosens(on, {"complexity": loosening})
    for tightening in ({"enabled": True}, {"max_cc_growth": 4}, {"min_confidence": 59}, METHOD):
        assert not review_methods.loosens(on, {"complexity": tightening})
    assert not review_methods.loosens(review_methods.DEFAULTS, {"complexity": {"enabled": False}})


def test_patch_complexity_validation_and_loosening(client, tmp_path, monkeypatch):
    url = make_project(client, tmp_path)

    def patch(values):
        return client.patch(url, json={"review_methods": {"complexity": values}})

    for bad in ({"enabled": "yes"}, {"max_cc_growth": -1}, {"min_confidence": 101}, True):
        assert patch(bad).status_code == 422
    assert read_methods(client, url) == review_methods.DEFAULTS
    _agent(monkeypatch)
    on = patch({"enabled": True, "max_cc_growth": 3})  # an agent may tighten
    assert on.status_code == 200
    assert on.json()["review_methods"]["complexity"] == {**METHOD, "max_cc_growth": 3}
    for loosening in ({"enabled": False}, {"max_cc_growth": 4}, {"min_confidence": 80}):
        res = patch(loosening)
        assert res.status_code == 403
        assert res.json()["detail"].startswith("human-only action loosen review_methods")
    assert read_methods(client, url)["complexity"] == {**METHOD, "max_cc_growth": 3}
    monkeypatch.undo()
    assert patch({"enabled": False, "max_cc_growth": 9, "min_confidence": 80}).status_code == 200
    assert read_methods(client, url)["complexity"] == {
        "enabled": False, "max_cc_growth": 9, "min_confidence": 80,
    }  # fmt: skip


# ---- the real tools on the fixtures -------------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True,
    ).stdout  # fmt: skip


def _fixture_runs(tmp_path, method=METHOD) -> dict[str, ComplexityRun]:
    """The runs over a repo with fixtures/complexity/base committed and
    fixtures/complexity/head in the working tree."""
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURES / "base", repo)
    (repo / "gone.py").write_text("def gone():\n    return 1\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    shutil.copytree(FIXTURES / "head", repo, dirs_exist_ok=True)
    (repo / "gone.py").unlink()  # a deleted file is skipped
    (repo / "broken.py").write_text("def (\n")  # so is a file that does not parse
    (repo / "blob.bin").write_bytes(b"\x00\x01\x02")
    for skipped in (".venv", "pkg/node_modules", ".fubala-worktrees/s2"):
        (repo / skipped).mkdir(parents=True)
        (repo / skipped / "dead.py").write_text("def excluded():\n    return 1\n")
    _git(repo, "add", "-A")
    diff = _git(repo, "diff", "--cached", "HEAD")
    runs = StoryRunner._complexity_runs(repo, "HEAD", changed_lines(diff), method)
    return {run.tool: run for run in runs}


def test_fixture_unused_function_and_cc_growth_are_reported(tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    runs = _fixture_runs(tmp_path)
    assert list(scratch.iterdir()) == []  # the base contents are removed
    assert {tool: run.status for tool, run in runs.items()} == {
        "vulture": "ok", "radon": "ok", "lizard": "ok",
    }  # fmt: skip
    assert runs["vulture"].findings == [
        ("dead.py", 5, "vulture unused function 'never_called' (60% confidence)")
    ]
    # steady grew by exactly max_cc_growth: not reported
    assert runs["radon"].findings == [
        ("grow.py", 17, "grows cc 2 -> 8"),
        ("grow.py", 35, "fresh cc 1 -> 7"),
    ]
    section = review_evidence.render_section(
        review_evidence.Ledger(complexity=list(runs.values()))
    ).split("### COMPLEXITY", 1)[1]
    assert "- `dead.py:5 vulture unused function 'never_called' (60% confidence)`" in section
    assert "- `grow.py:17 grows cc 2 -> 8`" in section


def test_fixture_typescript_is_measured_by_lizard(tmp_path):
    run = _fixture_runs(tmp_path)["lizard"]
    assert (run.tool, run.status) == ("lizard", "ok")
    assert run.findings == [("shape.ts", 1, "area cc 1 -> 8")]


def test_fixture_thresholds_apply(tmp_path):
    runs = _fixture_runs(tmp_path, {**METHOD, "max_cc_growth": 4, "min_confidence": 61})
    assert runs["vulture"].findings == []
    assert [f[2] for f in runs["radon"].findings] == [
        "steady cc 2 -> 7", "grows cc 2 -> 8", "fresh cc 1 -> 7",
    ]  # fmt: skip


# ---- the code review ----------------------------------------------------------


def _complexity_review(tmp_path, monkeypatch, *, enabled: bool):
    r, wt = _setup(tmp_path, monkeypatch, gw=ReviewGW(review_a=REVIEW_A))
    shutil.copy(FIXTURES / "head" / "dead.py", wt / "dead.py")
    if enabled:
        with session_scope(r.engine) as db:
            db.get(Project, "p1").review_methods = json.dumps({"complexity": {"enabled": True}})
    _run(r)
    return r


def test_review_reports_the_unused_function_under_complexity(tmp_path, monkeypatch):
    r = _complexity_review(tmp_path, monkeypatch, enabled=True)
    _status, verdict, review, _e, _n = _state(r)
    assert verdict == "approved"
    section = review.split("### COMPLEXITY", 1)[1].split("## Verdict turn", 1)[0]
    finding = "- `dead.py:5 vulture unused function 'never_called' (60% confidence)`"
    assert finding in section and "radon: 0 findings" in section
    assert "lizard" not in section  # no changed file for it
    # the verdict turn saw the findings
    assert finding in r.gateway.calls[-1]["last"]


def test_method_off_shows_the_off_line_and_keeps_the_verdict(tmp_path, monkeypatch):
    r = _complexity_review(tmp_path, monkeypatch, enabled=False)
    _status, verdict, review, _e, _n = _state(r)
    assert verdict == "approved"
    assert "### COMPLEXITY\n\noff (review_methods.complexity.enabled = false)" in review
