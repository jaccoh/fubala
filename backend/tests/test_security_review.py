"""Security findings in the code review: the bandit and semgrep parsers, the
review_methods.security setting and the evidence phase."""

from __future__ import annotations

import json
import os

import pytest
from test_move_check import _agent, make_project, read_methods
from test_review_session import REVIEW_A, ReviewGW, _incomplete, _run, _setup, _state
from test_static_review import _approvable

from app import review_evidence, review_methods
from app.db import session_scope
from app.models import Project

CHANGED = {"mod.py": {1, 2, 3}}
B602 = "subprocess call with shell=True identified, security issue."
BANDIT_JSON = json.dumps(
    {
        "errors": [],
        "results": [
            {"filename": "./mod.py", "line_number": 2, "test_id": "B602",
             "issue_severity": "HIGH", "issue_text": B602},
            {"filename": "./mod.py", "line_number": 1, "test_id": "B404",
             "issue_severity": "LOW", "issue_text": "Consider possible security implications."},
            {"filename": "./calc.py", "line_number": 9, "test_id": "B101",
             "issue_severity": "HIGH", "issue_text": "not a changed line"},
        ],
    },
    indent=2,
)  # fmt: skip
SEMGREP_JSON = json.dumps(
    {
        "version": "1.0.0",
        "errors": [],
        "results": [
            {"check_id": "python.lang.shell-true", "path": "mod.py", "start": {"line": 2},
             "extra": {"severity": "ERROR", "message": "shell=True  found"}},
            {"check_id": "python.lang.warn", "path": "mod.py", "start": {"line": 3},
             "extra": {"severity": "WARNING", "message": "medium"}},
            {"check_id": "python.lang.info", "path": "mod.py", "start": {"line": 1},
             "extra": {"severity": "INFO", "message": "low"}},
        ],
    }
)  # fmt: skip


# ---- the parsers ------------------------------------------------------------


def test_parse_bandit_reads_json_and_maps_paths_and_severity():
    assert review_evidence.parse_bandit("[main] INFO\n" + BANDIT_JSON, CHANGED) == [
        ("mod.py", 2, "B602/high", B602),
        ("mod.py", 1, "B404/low", "Consider possible security implications."),
        ("./calc.py", 9, "B101/high", "not a changed line"),
    ]
    assert review_evidence.parse_bandit('{"errors": [], "results": []}') == []
    for bad in ("", "sh: 1: bandit: not found", "{}", '{"results": [{"filename": "x"}]}'):
        assert review_evidence.parse_bandit(bad) is None


def test_parse_semgrep_reads_json_and_maps_severity():
    assert review_evidence.parse_semgrep(SEMGREP_JSON, CHANGED) == [
        ("mod.py", 2, "python.lang.shell-true/high", "shell=True found"),
        ("mod.py", 3, "python.lang.warn/medium", "medium"),
        ("mod.py", 1, "python.lang.info/low", "low"),
    ]
    for bad in ("", "Traceback", "[]", '{"results": [{"path": "x"}]}'):
        assert review_evidence.parse_semgrep(bad) is None


@pytest.mark.parametrize(
    ("min_severity", "bandit", "semgrep"),
    [
        ("low", ["B602/high", "B404/low"], ["shell-true/high", "warn/medium", "info/low"]),
        ("medium", ["B602/high"], ["shell-true/high", "warn/medium"]),
        ("high", ["B602/high"], ["shell-true/high"]),
    ],
)
def test_security_run_keeps_changed_lines_at_or_above_the_threshold(
    min_severity, bandit, semgrep
):
    run = review_evidence.security_run("bandit", 1, BANDIT_JSON, CHANGED, min_severity)
    assert run.status == "ok" and [f[2] for f in run.findings] == bandit
    run = review_evidence.security_run("semgrep", 0, SEMGREP_JSON, CHANGED, min_severity)
    assert run.status == "ok"
    assert [f[2].removeprefix("python.lang.") for f in run.findings] == semgrep


def test_security_run_redacts_a_password_quoted_in_a_finding():
    value = "v" * 24
    output = json.dumps(
        {"results": [
            {"filename": "./mod.py", "line_number": 2, "test_id": "B105",
             "issue_severity": "LOW", "issue_text": f"Possible hardcoded password: '{value}'"},
        ]},
        indent=2,
    )  # fmt: skip
    run = review_evidence.security_run("bandit", 1, output, CHANGED, "low")
    assert run.status == "ok"
    assert [f[:3] for f in run.findings] == [("mod.py", 2, "B105/low")]
    section = review_evidence.render_section(review_evidence.Ledger(security=[run]))
    assert value not in run.findings[0][3]
    assert value not in section


@pytest.mark.parametrize(
    ("tool", "rc", "output", "status"),
    [
        ("bandit", 0, '{"results": []}', "ok"),
        ("bandit", 1, BANDIT_JSON, "ok"),
        ("semgrep", 0, '{"results": []}', "ok"),
        ("bandit", 127, "", "missing"),
        ("semgrep", 127, "sh: 1: semgrep: not found", "missing"),
        ("bandit", 1, "/usr/bin/python: No module named bandit", "missing"),
        ("semgrep", 124, "verify timed out after 5s", "timeout"),
        ("bandit", 2, BANDIT_JSON, "error"),
        ("semgrep", 1, SEMGREP_JSON, "error"),
        ("semgrep", 2, "registry unreachable", "error"),
        ("bandit", 0, "garbage", "error"),
        ("semgrep", 0, "garbage", "error"),
    ],
)
def test_security_run_status_rules(tool, rc, output, status):
    run = review_evidence.security_run(tool, rc, output, CHANGED, "medium")
    assert run.status == status
    assert bool(run.cause) == (status != "ok")


def test_bandit_is_scoped_to_python_and_semgrep_uses_p_default():
    commands = dict(review_evidence.SECURITY_COMMANDS)
    assert commands["bandit"] == "bandit -f json -q"
    assert "--metrics=off --config p/default" in commands["semgrep"]


# ---- ledger: render and decide ----------------------------------------------


def test_render_section_always_has_the_security_section():
    render = review_evidence.render_section
    off = render(review_evidence.Ledger(security_off=True))
    assert "### SECURITY FINDINGS\n\noff (review_methods.security.enabled = false)" in off
    assert "### SECURITY FINDINGS\n\nnot run" in render(review_evidence.Ledger())
    ledger = review_evidence.Ledger(
        security=[
            review_evidence.StaticRun("bandit", "ok", "", [("mod.py", 2, "B602/high", "shell")]),
            review_evidence.StaticRun("semgrep", "missing", "tool not found"),
        ]
    )
    section = render(ledger).split("### SECURITY FINDINGS", 1)[1]
    assert "bandit: 1 findings\n- `mod.py:2 B602/high shell`" in section
    assert "semgrep: incomplete (tool not found)" in section
    assert "off (" not in section


def test_decide_security_failure_downgrades_an_approval_only():
    flags = review_evidence.SessionFlags()
    ok = review_evidence.StaticRun("bandit", "ok", "", [("mod.py", 2, "B602/high", "shell")])
    missing = review_evidence.StaticRun("semgrep", "missing", "tool not found")
    decide = review_evidence.decide
    assert decide("approved", _approvable(security=[ok]), flags) == ("approved", None)
    assert decide("approved", _approvable(security=[ok, missing]), flags) == (
        "incomplete", "security: semgrep tool not found",
    )  # fmt: skip
    assert decide("rejected", _approvable(security=[missing]), flags) == ("rejected", None)


# ---- review_methods.security setting ----------------------------------------


def test_security_defaults_off_and_validates():
    default = {"enabled": False, "min_severity": "medium"}
    assert review_methods.effective(None)["security"] == default
    assert review_methods.validate({"security": {"enabled": True, "min_severity": "high"}})
    for bad in ("critical", "HIGH", 2, None, ["low"]):
        with pytest.raises(ValueError):
            review_methods.validate({"security": {"min_severity": bad}})
    on = {**review_methods.DEFAULTS, "security": {"enabled": True, "min_severity": "medium"}}
    assert review_methods.loosens(on, {"security": {"enabled": False}})
    assert review_methods.loosens(on, {"security": {"min_severity": "low"}})
    assert not review_methods.loosens(on, {"security": {"min_severity": "medium"}})
    assert not review_methods.loosens(on, {"security": {"min_severity": "high"}})


def test_patch_security_validation_and_loosening(client, tmp_path, monkeypatch):
    url = make_project(client, tmp_path)

    def patch(**values):
        return client.patch(url, json={"review_methods": {"security": values}})

    assert patch(min_severity="critical").status_code == 422
    assert patch(enabled="yes").status_code == 422
    assert read_methods(client, url) == review_methods.DEFAULTS
    _agent(monkeypatch)
    on = patch(enabled=True, min_severity="high")  # an agent may turn it on and raise it
    assert on.status_code == 200
    assert on.json()["review_methods"]["security"] == {"enabled": True, "min_severity": "high"}
    for loosening in ({"min_severity": "medium"}, {"enabled": False}):
        refused = patch(**loosening)
        assert refused.status_code == 403
        assert refused.json()["detail"].startswith("human-only action loosen review_methods")
    assert read_methods(client, url)["security"] == {"enabled": True, "min_severity": "high"}
    monkeypatch.undo()
    assert patch(min_severity="low").status_code == 200
    assert read_methods(client, url)["security"] == {"enabled": True, "min_severity": "low"}


# ---- the evidence phase -----------------------------------------------------

# the stubs log their argv: the off test proves that no tool ran
BANDIT_OK = f"""#!/bin/sh
echo "bandit $*" >> "$STUB_LOG"
cat <<'JSON'
{BANDIT_JSON}
JSON
exit 1
"""
SEMGREP_OK = """#!/bin/sh
echo "semgrep $*" >> "$STUB_LOG"
echo '{"version": "1.0.0", "errors": [], "results": []}'
"""
SEMGREP_MISSING = '#!/bin/sh\necho "sh: 1: semgrep: not found" >&2\nexit 127\n'


def _security_review(tmp_path, monkeypatch, *, semgrep: str = SEMGREP_OK, methods=None):
    """The review of a diff that adds mod.py (a subprocess call with
    shell=True) and notes.txt, with stub `bandit` and `semgrep` on PATH."""
    r, wt = _setup(tmp_path, monkeypatch, gw=ReviewGW(review_a=REVIEW_A))
    (wt / "mod.py").write_text("import subprocess\nsubprocess.run(cmd, shell=True)\n")
    (wt / "notes.txt").write_text("not python\n")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, script in (("bandit", BANDIT_OK), ("semgrep", semgrep)):
        # the child env is an allow list: the log path goes into the stub itself
        (stubs / name).write_text(script.replace("$STUB_LOG", str(tmp_path / "stub.log")))
        (stubs / name).chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([str(stubs), os.environ["PATH"]]))
    if methods is None:
        methods = {"security": {"enabled": True}}
    with session_scope(r.engine) as db:
        db.get(Project, "p1").review_methods = json.dumps(methods)
    _run(r)
    return r


def _stub_log(tmp_path) -> list[str]:
    log = tmp_path / "stub.log"
    return log.read_text().splitlines() if log.exists() else []


def test_shell_true_is_reported_and_the_low_finding_is_not(tmp_path, monkeypatch):
    r = _security_review(tmp_path, monkeypatch)
    _status, verdict, review, _e, _n = _state(r)
    assert verdict == "approved"
    section = review.split("### SECURITY FINDINGS", 1)[1].split("## Verdict turn", 1)[0]
    assert "bandit: 1 findings" in section
    assert f"- `mod.py:2 B602/high {B602}`" in section
    assert "B404" not in section  # below the default threshold (medium)
    assert "not a changed line" not in section
    assert "semgrep: 0 findings" in section
    # bandit got the changed .py paths only, semgrep every changed path
    bandit, semgrep = _stub_log(tmp_path)
    assert bandit.startswith("bandit -f json -q ") and "notes.txt" not in bandit
    assert "mod.py" in bandit and "mod.py" in semgrep and "notes.txt" in semgrep
    # the verdict turn saw the findings
    assert "- `mod.py:2 B602/high " in r.gateway.calls[-1]["last"]


def test_threshold_low_lists_the_low_finding(tmp_path, monkeypatch):
    methods = {"security": {"enabled": True, "min_severity": "low"}}
    r = _security_review(tmp_path, monkeypatch, methods=methods)
    review = _state(r)[2]
    assert "bandit: 2 findings" in review
    assert "- `mod.py:1 B404/low " in review


def test_missing_semgrep_with_the_method_on_is_incomplete(tmp_path, monkeypatch):
    r = _security_review(tmp_path, monkeypatch, semgrep=SEMGREP_MISSING)
    _incomplete(r, "security: semgrep tool not found")
    review = _state(r)[2]
    assert "semgrep: incomplete (tool not found)" in review
    assert "- `mod.py:2 B602/high " in review


def test_method_off_shows_the_off_line_and_runs_no_tool(tmp_path, monkeypatch):
    r = _security_review(tmp_path, monkeypatch, semgrep=SEMGREP_MISSING, methods={})
    _status, verdict, review, _e, _n = _state(r)
    assert verdict == "approved"
    assert "### SECURITY FINDINGS\n\noff (review_methods.security.enabled = false)" in review
    assert _stub_log(tmp_path) == []
