"""Static findings in the code review: the changed-line map, the ruff and mypy
parsers, the review_methods.static setting and the evidence phase."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from test_move_check import _agent, make_project, read_methods
from test_review_session import REVIEW_A, ReviewGW, _incomplete, _run, _setup, _state

from app import review_evidence, review_methods
from app.changed_lines import changed_lines
from app.db import session_scope
from app.models import Project

DIFF = """\
diff --git a/mod.py b/mod.py
index 1111111..2222222 100644
--- a/mod.py
+++ b/mod.py
@@ -1,4 +1,6 @@
+import os
 def keep():
     return 1
-old = 1
+x: int = "a"
+y = 2
 z = 3
@@ -20,2 +22,3 @@ def tail():
     a = 1
+    b = 2
     return a
\\ No newline at end of file
diff --git a/gone.py b/gone.py
deleted file mode 100644
--- a/gone.py
+++ /dev/null
@@ -1,2 +0,0 @@
-a = 1
-b = 2
diff --git a/pkg/new.py b/pkg/new.py
new file mode 100644
--- /dev/null
+++ b/pkg/new.py
@@ -0,0 +1,2 @@
+one = 1
+two = 2
diff --git a/only_removed.py b/only_removed.py
--- a/only_removed.py
+++ b/only_removed.py
@@ -1,2 +1,1 @@
 keep = 1
-drop = 2
"""
MYPY_MSG = 'Incompatible types in assignment (expression has type "str", variable has type "int")'


# ---- the changed-line map -----------------------------------------------------


def test_changed_lines_maps_paths_to_added_new_side_lines():
    assert changed_lines(DIFF) == {"mod.py": {1, 4, 5, 23}, "pkg/new.py": {1, 2}}
    assert changed_lines("") == {}


# ---- parsers and filter -------------------------------------------------------


def _ruff_json(*items: tuple[str, int, str, str]) -> str:
    return json.dumps(
        [
            {"filename": f, "location": {"row": row, "column": 1}, "code": code, "message": msg}
            for f, row, code, msg in items
        ]
    )


def test_parsers_make_absolute_paths_relative_to_the_changed_paths():
    changed = changed_lines(DIFF)
    out = _ruff_json(
        ("/scratch/x/mod.py", 1, "F401", "`os` imported but unused"),
        ("/scratch/x/pkg/new.py", 2, "E501", "long"),
        ("/scratch/x/other.py", 1, "F401", "unused"),
    )
    assert review_evidence.parse_ruff(out + "\nstderr:\nwarning: [x]\n", changed) == [
        ("mod.py", 1, "F401", "`os` imported but unused"),
        ("pkg/new.py", 2, "E501", "long"),
        ("/scratch/x/other.py", 1, "F401", "unused"),
    ]
    assert review_evidence.parse_ruff("[]") == []
    assert review_evidence.parse_ruff("error: boom") is None
    mypy = (
        f"/scratch/x/mod.py:4:10: error: {MYPY_MSG}  [assignment]\n"
        "mod.py:4:10: note: a note\n"
        "pkg/new.py:1:1: error: no code here\n"
    )
    assert review_evidence.parse_mypy(mypy, changed) == [
        ("mod.py", 4, "assignment", MYPY_MSG),
        ("pkg/new.py", 1, "error", "no code here"),
    ]


def test_finding_on_an_unchanged_line_is_dropped():
    changed = changed_lines(DIFF)
    out = _ruff_json(
        ("/w/mod.py", 1, "F401", "`os` imported but unused"),
        ("/w/mod.py", 2, "E731", "on an unchanged line"),
        ("/w/untouched.py", 1, "F401", "in an unchanged file"),
    )
    run = review_evidence.static_run("ruff", 1, out, changed)
    assert (run.status, run.findings) == ("ok", [("mod.py", 1, "F401", "`os` imported but unused")])
    mypy = f"mod.py:4:10: error: {MYPY_MSG}  [assignment]\nmod.py:3:1: error: old  [misc]\n"
    run = review_evidence.static_run("mypy", 1, mypy, changed)
    assert run.findings == [("mod.py", 4, "assignment", MYPY_MSG)]
    assert review_evidence.filter_findings([("mod.py", 3, "X", "m")], changed) == []


def test_python_paths_keeps_py_and_pyi_only():
    changed = {
        "mod.py": {1, 4},
        "stubs/a.pyi": {2},
        "frontend/x.tsx": {1},
        "README.md": {3},
        "x.pyc": {1},
    }
    assert review_evidence.python_paths(changed) == {"mod.py": {1, 4}, "stubs/a.pyi": {2}}
    assert review_evidence.python_paths({}) == {}


@pytest.mark.parametrize(
    ("tool", "rc", "output", "status"),
    [
        ("ruff", 0, "[]", "ok"),
        ("mypy", 0, "", "ok"),
        ("mypy", 127, "sh: 1: mypy: not found", "missing"),
        ("mypy", 1, "/usr/bin/python: No module named mypy", "missing"),
        ("ruff", 2, "sh: ruff: command not found", "missing"),
        ("ruff", 124, "verify timed out after 5s", "timeout"),
        ("ruff", 2, "error: invalid config", "error"),
        ("ruff", 1, "panicked", "error"),
        ("mypy", 2, "mod.py: error: crash", "error"),
        ("mypy", 1, "something else", "error"),
    ],
)
def test_static_run_status_rules(tool, rc, output, status):
    run = review_evidence.static_run(tool, rc, output, {})
    assert run.status == status
    assert bool(run.cause) == (status != "ok")


# ---- ledger: render and decide ------------------------------------------------


def _approvable(**kw) -> review_evidence.Ledger:
    return review_evidence.Ledger(
        mutations_block=True,
        test_run=review_evidence.TestRun("tests", 0, ["tests/test_x.py"]),
        mutations=[
            review_evidence.MutationRun(review_evidence.Mutation("x.py", 1, "a", "b"), "killed", 1)
        ],
        files_unopened=[],
        **kw,
    )


def test_render_section_always_has_the_static_section():
    render = review_evidence.render_section
    off = render(review_evidence.Ledger(static_off=True))
    assert "### STATIC FINDINGS\n\noff (review_methods.static.enabled = false)" in off
    ledger = review_evidence.Ledger(
        static=[
            review_evidence.StaticRun("ruff", "ok", "", [("mod.py", 1, "F401", "unused")]),
            review_evidence.StaticRun("mypy", "missing", "tool not found"),
        ]
    )
    section = render(ledger).split("### STATIC FINDINGS", 1)[1]
    assert "ruff: 1 findings" in section
    assert "mypy: incomplete (tool not found)" in section
    assert "- `mod.py:1 F401 unused`" in section
    assert "off (" not in section


def test_decide_static_failure_downgrades_an_approval_only():
    flags = review_evidence.SessionFlags()
    ok = review_evidence.StaticRun("ruff", "ok", "", [("mod.py", 1, "F401", "unused")])
    missing = review_evidence.StaticRun("mypy", "missing", "tool not found")
    decide = review_evidence.decide
    assert decide("approved", _approvable(static=[ok]), flags) == ("approved", None)
    assert decide("approved", _approvable(static=[ok, missing]), flags) == (
        "incomplete", "static: mypy tool not found",
    )  # fmt: skip
    assert decide("rejected", _approvable(static=[missing]), flags) == ("rejected", None)


# ---- review_methods.static setting --------------------------------------------


def test_static_defaults_off_and_validates():
    assert review_methods.effective(None)["static"] == {"enabled": False}
    assert review_methods.validate({"static": {"enabled": True}})
    for bad in ({"static": {"enabled": 1}}, {"static": {"min_block_lines": 3}}):
        with pytest.raises(ValueError):
            review_methods.validate(bad)
    on = {**review_methods.DEFAULTS, "static": {"enabled": True}}
    assert review_methods.loosens(on, {"static": {"enabled": False}})
    assert not review_methods.loosens(on, {"static": {"enabled": True}})
    assert not review_methods.loosens(review_methods.DEFAULTS, {"static": {"enabled": False}})


def test_patch_static_validation_and_loosening(client, tmp_path, monkeypatch):
    url = make_project(client, tmp_path)
    for bad in ({"enabled": "yes"}, {"min_block_lines": 3}, True):
        assert client.patch(url, json={"review_methods": {"static": bad}}).status_code == 422
    assert read_methods(client, url) == review_methods.DEFAULTS
    _agent(monkeypatch)

    def patch(enabled):
        return client.patch(url, json={"review_methods": {"static": {"enabled": enabled}}})

    on = patch(True)  # an agent may turn the method on
    assert on.status_code == 200 and on.json()["review_methods"]["static"] == {"enabled": True}
    off = patch(False)
    assert off.status_code == 403
    assert off.json()["detail"].startswith("human-only action loosen review_methods")
    assert read_methods(client, url)["static"] == {"enabled": True}
    monkeypatch.undo()
    assert patch(False).status_code == 200
    assert read_methods(client, url)["static"] == {"enabled": False}


# ---- the evidence phase -------------------------------------------------------

MYPY_OK = f"""#!/bin/sh
echo "$PWD/mod.py:2:10: error: {MYPY_MSG.replace('"', '\\"')}  [assignment]"
echo "$PWD/calc.py:9:1: error: not a changed line  [misc]"
exit 1
"""
MYPY_MISSING = '#!/bin/sh\necho "sh: 1: mypy: not found" >&2\nexit 127\n'


def _static_review(
    tmp_path,
    monkeypatch,
    *,
    mypy: str | None,
    enabled: bool = True,
    test_command: str | None = None,
    files: dict[str, str] | None = None,
):
    """The review of a diff that adds mod.py (an unused import and a type
    error), with the real ruff and a stub `mypy` on PATH. With `files`, the
    diff is exactly those files (the ones _setup wrote are removed). The
    ledgers handed to phase B are kept on `r.ledgers`, the scoped commands
    on `r.scoped` as (command, paths)."""
    r, wt = _setup(tmp_path, monkeypatch, gw=ReviewGW(review_a=REVIEW_A), test_command=test_command)
    if files is None:
        files = {"mod.py": 'import os\nx: int = "a"\n'}
    else:
        (wt / "calc.py").unlink()
        (wt / "check.py").unlink()
        shutil.rmtree(wt / "tests")
    for name, text in files.items():
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text(text)
    if mypy is not None:
        stubs = tmp_path / "stubs"
        stubs.mkdir()
        (stubs / "mypy").write_text(mypy)
        (stubs / "mypy").chmod(0o755)
        # ruff is a dependency: it sits next to the interpreter
        venv_bin = Path(sys.executable).parent
        monkeypatch.setenv("PATH", os.pathsep.join([str(stubs), str(venv_bin), os.environ["PATH"]]))
    if enabled:
        with session_scope(r.engine) as db:
            db.get(Project, "p1").review_methods = json.dumps({"static": {"enabled": True}})
    review_commands = r._review_commands
    r.ledgers = []

    def spy(story_id, ledger, *args, **kw):
        r.ledgers.append(ledger)
        return review_commands(story_id, ledger, *args, **kw)

    r._review_commands = spy
    scope_command = review_evidence.scope_command
    r.scoped = []

    def scope_spy(command, paths):
        r.scoped.append((command, list(paths)))
        return scope_command(command, paths)

    monkeypatch.setattr(review_evidence, "scope_command", scope_spy)
    _run(r)
    return r


def _static_calls(r) -> list[tuple[str, list[str]]]:
    bases = [base for _tool, base in review_evidence.STATIC_COMMANDS]
    return [(command, paths) for command, paths in r.scoped if command in bases]


def test_unused_import_and_type_error_are_reported(tmp_path, monkeypatch):
    r = _static_review(tmp_path, monkeypatch, mypy=MYPY_OK)
    _status, verdict, review, _e, _n = _state(r)
    assert verdict == "approved"
    section = review.split("### STATIC FINDINGS", 1)[1].split("## Verdict turn", 1)[0]
    assert "mypy: 1 findings" in section
    assert "- `mod.py:1 F401 " in section
    assert f"- `mod.py:2 assignment {MYPY_MSG}`" in section
    assert "not a changed line" not in section
    # the verdict turn saw the findings
    assert "- `mod.py:1 F401 " in r.gateway.calls[-1]["last"]


def test_missing_tool_with_the_method_on_is_incomplete(tmp_path, monkeypatch):
    r = _static_review(tmp_path, monkeypatch, mypy=MYPY_MISSING)
    _incomplete(r, "static: mypy tool not found")
    review = _state(r)[2]
    assert "mypy: incomplete (tool not found)" in review
    assert "- `mod.py:1 F401 " in review


def test_method_off_shows_the_off_line_and_runs_no_tool(tmp_path, monkeypatch):
    r = _static_review(tmp_path, monkeypatch, mypy=MYPY_MISSING, enabled=False)
    _status, verdict, review, _e, _n = _state(r)
    assert verdict == "approved"
    assert "### STATIC FINDINGS\n\noff (review_methods.static.enabled = false)" in review


def test_static_runs_without_a_test_command(tmp_path, monkeypatch):
    r = _static_review(tmp_path, monkeypatch, mypy=MYPY_OK, test_command="")
    (ledger,) = r.ledgers
    assert [(s.tool, s.status) for s in ledger.static] == [("ruff", "ok"), ("mypy", "ok")]
    # phase B stops after the static runs: no baseline, no mutation run
    assert ledger.test_run is None
    assert ledger.frontend_test_run is None
    assert ledger.mutations == []
    assert ledger.skipped == []
    assert ledger.no_test_command is True
    _incomplete(r, "the project has no test command")


MOD_PY = 'import os\nx: int = "a"\n'
X_TSX = "export const x = 1;\n"


def test_static_commands_get_the_python_paths_only(tmp_path, monkeypatch):
    r = _static_review(
        tmp_path, monkeypatch, mypy=MYPY_OK, test_command="",
        files={"mod.py": MOD_PY, "frontend/x.tsx": X_TSX},
    )  # fmt: skip
    assert _static_calls(r) == [
        (base, ["mod.py"]) for _tool, base in review_evidence.STATIC_COMMANDS
    ]


def test_no_python_path_runs_no_static_command(tmp_path, monkeypatch):
    r = _static_review(
        tmp_path, monkeypatch, mypy=MYPY_OK, test_command="", files={"frontend/x.tsx": X_TSX}
    )
    assert _static_calls(r) == []
    assert all(ledger.static == [] for ledger in r.ledgers)
    assert "### STATIC FINDINGS\n\nnot run" in _state(r)[2]
