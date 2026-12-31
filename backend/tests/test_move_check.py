"""The mechanical move check: detector, review_methods setting, code review."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from headless_helpers import (
    TakeInGW,
    use_script_fake,
    wait_for_status,
)
from sqlmodel import Session

from app import auth, move_check, review_evidence, review_methods
from app.main import create_app
from app.models import Project
from app.routers import projects as projects_router

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


# ---- detector -----------------------------------------------------------------


def test_pure_move_reports_no_lines():
    result = move_check.detect(fixture("move_pure.diff"), 3)
    assert result.non_move == []
    assert result.moved_count == 8
    assert result.incomplete is False


def test_move_plus_one_edited_line_reports_exactly_that_line():
    result = move_check.detect(fixture("move_plus_edit.diff"), 3)
    assert result.non_move == [
        ("a.py", "-", 13, "    if total > 10:"),
        ("b.py", "+", 12, "    if total > 11:"),
    ]


def test_whitespace_only_reindent_of_a_moved_block_reports_no_lines():
    assert move_check.detect(fixture("move_reindent.diff"), 3).non_move == []


def test_block_below_the_threshold_is_not_a_move():
    diff = fixture("move_plus_edit.diff")
    # the edit splits the block in 3 + 4 lines: neither half reaches 5
    assert len(move_check.detect(diff, 5).non_move) == 16
    assert move_check.detect("", 3) == move_check.MoveResult()


USED_ONCE = "\n".join(
    [
        "diff --git a/a.py b/a.py",
        "--- a/a.py",
        "+++ b/a.py",
        "@@ -1,3 +1,0 @@",
        "-x = 1",
        "-y = 2",
        "-z = 3",
        "@@ -10,0 +7,3 @@",
        "+x = 1",
        "+y = 2",
        "+z = 3",
        "@@ -20,0 +20,3 @@",
        "+x = 1",
        "+y = 2",
        "+z = 3",
    ]
)


def test_each_line_is_used_once():
    result = move_check.detect(USED_ONCE, 3)
    assert result.moved_count == 3
    assert [(side, text) for _, side, _, text in result.non_move] == [
        ("+", "x = 1"), ("+", "y = 2"), ("+", "z = 3"),
    ]


def test_truncation_marker_marks_the_result_incomplete():
    diff = fixture("move_pure.diff") + "\n\n[... diff truncated at 60000 characters ...]\n"
    assert move_check.detect(diff, 3).incomplete is True


def test_repetitive_diff_stops_at_the_work_budget():
    assert move_check.MAX_COMPARISONS == 200000
    diff = "\n".join(
        ["diff --git a/a.py b/a.py", "--- a/a.py", "+++ b/a.py", "@@ -1,5000 +1,5000 @@"]
        + ["-x = 1"] * 5000
        + ["+x = 1"] * 5000
    )
    result = move_check.detect(diff, 3)
    assert result.over_budget is True
    assert result.incomplete is True
    assert result.non_move == []
    assert result.moved_count == 0


def test_budget_boundary(monkeypatch):
    # the diff costs exactly 4 extend steps
    monkeypatch.setattr(move_check, "MAX_COMPARISONS", 4)
    result = move_check.detect(USED_ONCE, 3)
    assert result.over_budget is False
    assert result.moved_count == 3
    monkeypatch.setattr(move_check, "MAX_COMPARISONS", 3)
    assert move_check.detect(USED_ONCE, 3).over_budget is True


@pytest.mark.parametrize("name", ["move_pure", "move_reindent", "move_plus_edit"])
def test_fixtures_stay_within_the_budget(name):
    assert move_check.detect(fixture(f"{name}.diff"), 3).over_budget is False


# ---- render -------------------------------------------------------------------


def test_render_states():
    render = review_evidence.render_section
    assert "MOVE CHECK" not in render(review_evidence.Ledger())
    off = render(review_evidence.Ledger(move_check_off=True))
    assert "### MOVE CHECK\n\noff (review_methods.move_check.enabled = false)" in off
    result = move_check.MoveResult()
    assert "### MOVE CHECK\n\n0 non-move lines" in render(
        review_evidence.Ledger(move_check=result)
    )
    result = move_check.MoveResult(non_move=[("a.py", "+", 4, "  x = 2")])
    assert "- `a.py:4 + x = 2`" in render(review_evidence.Ledger(move_check=result))
    result = move_check.MoveResult(incomplete=True)
    assert "incomplete (diff truncated; blocks move_only)" in render(
        review_evidence.Ledger(move_check=result)
    )
    result = move_check.MoveResult(incomplete=True, over_budget=True)
    over = render(review_evidence.Ledger(move_check=result))
    assert "incomplete (move check over its work budget; blocks move_only)" in over
    assert "diff truncated" not in over


# ---- review_methods setting ---------------------------------------------------


def test_effective_merges_stored_values_over_the_defaults():
    assert review_methods.effective(None) == review_methods.DEFAULTS
    assert review_methods.effective(Project(name="p", root="/x")) == review_methods.DEFAULTS
    project = Project(name="p", root="/x", review_methods='{"move_check": {"enabled": false}}')
    assert review_methods.effective(project) == {
        **review_methods.DEFAULTS, "move_check": {"enabled": False, "min_block_lines": 3}
    }


def make_project(client, tmp_path) -> str:
    res = client.post("/api/v1/projects", json={"name": "p", "root": str(tmp_path)})
    assert res.status_code in (200, 201), res.text
    return f"/api/v1/projects/{res.json()['id']}"


def read_methods(client, url) -> dict:
    """The project's review_methods as the project read (the list) returns them."""
    rows = client.get("/api/v1/projects").json()
    return next(r for r in rows if url.endswith(r["id"]))["review_methods"]


def _agent(monkeypatch):
    monkeypatch.setattr(projects_router, "caller_role", lambda request: "agent")
    monkeypatch.setattr(auth, "caller_role", lambda request: "agent")


@pytest.mark.parametrize(
    "patch",
    [
        {"unknown_method": {"enabled": True}},
        {"move_check": True},
        {"move_check": {"threshold": 3}},
        {"move_check": {"enabled": "yes"}},
        {"move_check": {"enabled": 1}},
        {"move_check": {"min_block_lines": 0}},
        {"move_check": {"min_block_lines": "3"}},
        {"move_check": {"min_block_lines": True}},
    ],
)
def test_invalid_shapes_get_422(client, tmp_path, patch):
    url = make_project(client, tmp_path)
    assert client.patch(url, json={"review_methods": patch}).status_code == 422
    assert read_methods(client, url) == review_methods.DEFAULTS


def test_read_returns_effective_and_patch_merges(client, tmp_path):
    url = make_project(client, tmp_path)
    assert read_methods(client, url) == review_methods.DEFAULTS
    res = client.patch(url, json={"review_methods": {"move_check": {"min_block_lines": 5}}})
    assert res.status_code == 200
    assert res.json()["review_methods"] == {
        **review_methods.DEFAULTS, "move_check": {"enabled": True, "min_block_lines": 5}
    }


def test_agent_may_only_tighten(client, tmp_path, monkeypatch):
    url = make_project(client, tmp_path)
    client.patch(url, json={"review_methods": {"move_check": {"enabled": False}}})
    _agent(monkeypatch)

    def patch(values):
        return client.patch(url, json={"review_methods": {"move_check": values}})

    on = patch({"enabled": True})
    assert on.status_code == 200 and on.json()["review_methods"]["move_check"]["enabled"]
    raised = patch({"min_block_lines": 4})
    assert raised.status_code == 200
    assert raised.json()["review_methods"]["move_check"]["min_block_lines"] == 4
    off = patch({"enabled": False})
    assert off.status_code == 403
    assert "ask the owner" in off.json()["detail"]
    assert off.json()["detail"].startswith("human-only action loosen review_methods")
    assert patch({"min_block_lines": 3}).status_code == 403
    # a tightening field does not carry a loosening one through
    assert patch({"enabled": False, "min_block_lines": 9}).status_code == 403
    assert read_methods(client, url) == {
        **review_methods.DEFAULTS, "move_check": {"enabled": True, "min_block_lines": 4}
    }


def test_human_may_loosen(client, tmp_path):
    url = make_project(client, tmp_path)
    off = client.patch(url, json={"review_methods": {"move_check": {"enabled": False}}})
    assert off.status_code == 200
    assert off.json()["review_methods"]["move_check"]["enabled"] is False
    lower = client.patch(url, json={"review_methods": {"move_check": {"min_block_lines": 1}}})
    assert lower.status_code == 200
    assert lower.json()["review_methods"]["move_check"]["min_block_lines"] == 1


BAD_STORED = '{"move_check": {"min_block_lines": "x"}}'


def store_methods(client, url, value: str) -> None:
    """Write `value` to the project's review_methods column, past the API."""
    with Session(client.app.state.engine) as db:
        db.get(Project, url.rsplit("/", 1)[1]).review_methods = value
        db.commit()


def stored_methods(client, url) -> str | None:
    with Session(client.app.state.engine) as db:
        return db.get(Project, url.rsplit("/", 1)[1]).review_methods


def test_effective_drops_a_bad_stored_field():
    project = Project(name="p", root="/x", review_methods=BAD_STORED)
    assert review_methods.effective(project)["move_check"]["min_block_lines"] == 3
    project = Project(
        name="p",
        root="/x",
        review_methods='{"move_check": {"enabled": "yes", "min_block_lines": 7}}',
    )
    # the bad field gets its default, the valid sibling is kept
    assert review_methods.effective(project)["move_check"] == {
        "enabled": True, "min_block_lines": 7
    }


def test_bad_stored_field_reads_as_default_and_patch_stores_a_valid_dict(client, tmp_path):
    url = make_project(client, tmp_path)
    store_methods(client, url, BAD_STORED)
    assert read_methods(client, url)["move_check"]["min_block_lines"] == 3
    res = client.patch(url, json={"review_methods": {"move_check": {"enabled": False}}})
    assert res.status_code == 200
    stored = review_methods.validate_merged(json.loads(stored_methods(client, url)))
    assert stored["move_check"] == {"enabled": False, "min_block_lines": 3}


def test_agent_tightening_a_bad_stored_row_gets_200(client, tmp_path, monkeypatch):
    url = make_project(client, tmp_path)
    store_methods(client, url, BAD_STORED)
    _agent(monkeypatch)
    res = client.patch(url, json={"review_methods": {"move_check": {"min_block_lines": 4}}})
    assert res.status_code == 200
    assert res.json()["review_methods"]["move_check"]["min_block_lines"] == 4


def test_validate_merged():
    assert review_methods.validate_merged(review_methods.DEFAULTS) == review_methods.DEFAULTS
    with pytest.raises(ValueError, match="min_block_lines must be an int >= 1"):
        review_methods.validate_merged(
            {**review_methods.DEFAULTS, "move_check": {"enabled": True, "min_block_lines": "x"}}
        )
    with pytest.raises(ValueError, match="unknown review method 'nope'"):
        review_methods.validate_merged({**review_methods.DEFAULTS, "nope": {"enabled": True}})
    with pytest.raises(ValueError, match="review_methods.static must be an object"):
        review_methods.validate_merged({**review_methods.DEFAULTS, "static": True})


def test_validate_merged_failure_gets_422_and_stores_nothing(client, tmp_path, monkeypatch):
    url = make_project(client, tmp_path)
    client.patch(url, json={"review_methods": {"move_check": {"min_block_lines": 5}}})
    before = stored_methods(client, url)

    def refuse(methods):
        raise ValueError("review_methods.move_check: refused")

    monkeypatch.setattr(review_methods, "validate_merged", refuse)
    res = client.patch(url, json={"review_methods": {"move_check": {"min_block_lines": 6}}})
    assert res.status_code == 422
    assert res.json()["detail"] == "review_methods.move_check: refused"
    assert stored_methods(client, url) == before
    assert read_methods(client, url)["move_check"]["min_block_lines"] == 5


# ---- code review --------------------------------------------------------------

BLOCK = (
    "def helper(a, b):\n    total = a + b\n    scale = 2\n    if total > 10:\n"
    "        return total * scale\n    if total < 0:\n        return 0\n    return total\n"
)
REST = "def keep():\n    return 1\n\n\ndef tail():\n    return 2\n\n\ndef last():\n    return 3\n"
EDITED = REST + "\n\n" + BLOCK.replace("total > 10", "total > 11")
MARKER = REST + "\n\n" + BLOCK + "# [... diff truncated at 60000 characters ...]\n"


def run_review(tmp_path, monkeypatch, change_type, content, enabled=True) -> dict:
    """A story whose coder rewrites a.py to `content`, run up to the code gate
    with a reviewer that says APPROVED."""
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / "a.py").write_text(BLOCK + "\n\n" + REST)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
        cwd=repo,
        check=True,
    )
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "move.db"))
    gateway = TakeInGW(write_path="a.py", write_content=content)
    use_script_fake(tmp_path, monkeypatch, gateway)
    with TestClient(create_app(gateway=gateway)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": str(repo),
                "write_tools_enabled": True,
                "default_model": "echo/dev",
            },
        )
        project = client.post("/api/v1/projects", json={"name": "p", "root": str(repo)}).json()
        if not enabled:
            res = client.patch(
                f"/api/v1/projects/{project['id']}",
                json={"review_methods": {"move_check": {"enabled": False}}},
            )
            assert res.status_code == 200
        story = client.post(
            "/api/v1/stories",
            json={
                "title": "move helper",
                "execution": "headless",
                "change_type": change_type,
                "project_id": project["id"],
            },
        ).json()
        url = f"/api/v1/stories/{story['id']}"
        client.post(f"{url}/queue")
        for step in ("spec", "code"):
            cur = wait_for_status(client, story["id"], ("human_review", "failed"))
            assert cur["status"] == "human_review", (step, cur.get("error"))
            if step == "spec":
                client.post(f"{url}/approve", json={"by": "tester"})
        return client.get(url).json()


def test_move_only_story_with_an_edited_line_is_rejected(tmp_path, monkeypatch, legacy_review):
    detail = run_review(tmp_path, monkeypatch, "move_only", EDITED)
    assert detail["ai_verdict"] == "rejected"
    section = detail["ai_review"].split("### MOVE CHECK", 1)[1]
    assert "- `a.py:4 - if total > 10:`" in section
    assert "- `a.py:16 + if total > 11:`" in section
    assert section.count("- `a.py:") == 2


def test_refactor_story_lists_the_line_but_is_not_rejected(tmp_path, monkeypatch, legacy_review):
    detail = run_review(tmp_path, monkeypatch, "refactor", EDITED)
    assert detail["ai_verdict"] == "approved"
    assert "+ if total > 11:`" in detail["ai_review"].split("### MOVE CHECK", 1)[1]


def test_move_only_story_with_a_truncated_diff_is_rejected(tmp_path, monkeypatch, legacy_review):
    detail = run_review(tmp_path, monkeypatch, "move_only", MARKER)
    assert detail["ai_verdict"] == "rejected"
    section = detail["ai_review"].split("### MOVE CHECK", 1)[1]
    assert "incomplete (diff truncated; blocks move_only)" in section


def test_move_only_story_over_the_work_budget_is_rejected(tmp_path, monkeypatch, legacy_review):
    monkeypatch.setattr(move_check, "MAX_COMPARISONS", 0)
    detail = run_review(tmp_path, monkeypatch, "move_only", REST + "\n\n" + BLOCK)
    assert detail["ai_verdict"] == "rejected"
    section = detail["ai_review"].split("### MOVE CHECK", 1)[1]
    assert "incomplete (move check over its work budget; blocks move_only)" in section


def test_normal_story_has_no_move_check_section(tmp_path, monkeypatch, legacy_review):
    detail = run_review(tmp_path, monkeypatch, "normal", EDITED)
    assert detail["ai_verdict"] == "approved"
    assert "MOVE CHECK" not in detail["ai_review"]


def test_move_check_off_does_not_reject_and_says_off(tmp_path, monkeypatch, legacy_review):
    detail = run_review(tmp_path, monkeypatch, "move_only", EDITED, enabled=False)
    assert detail["ai_verdict"] == "approved"
    assert "off (review_methods.move_check.enabled = false)" in detail["ai_review"].split(
        "### MOVE CHECK", 1
    )[1]
