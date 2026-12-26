from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import runner as runner_module
from app.db import session_scope
from app.main import create_app
from app.models import Project, Story, StoryStatus, utcnow
from tests.test_delivery_push import _green_statuses, _merge_calls, _race_statuses, note_events
from tests.test_land_order import _hand_driven, _order_fake, _three_landing, _updates
from tests.test_post_merge_pause import (
    _pause,
    get_project,
    run_post_merge,
    set_project,
)


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "resume.db"))
    with TestClient(create_app()) as client:
        runner = client.app.state.story_runner
        client.portal.call(runner.stop)
        with session_scope(runner.engine) as db:
            project = Project(
                name="r",
                root=str(tmp_path),
                landing_paused=True,
                landing_pause_reason="post-merge check red on abc1234",
                landing_paused_at=utcnow(),
                landing_pause_head="abc1234" + "0" * 33,
            )
            db.add(project)
            db.flush()
            story = Story(
                title="s",
                spec="spec",
                project_id=project.id,
                status=StoryStatus.LANDING,
                post_merge_state="red",
            )
            db.add(story)
            db.flush()
            ids = (project.id, story.id)
        yield client, runner, *ids


def _resume(client, pid, **body):
    return client.post(f"/api/v1/projects/{pid}/landing/resume", json=body)


def test_resume_unknown_project_is_404(api):
    client, *_ = api
    assert _resume(client, "nope", by="a", reason="r").status_code == 404


@pytest.mark.parametrize("reason", ["", "   "])
def test_resume_blank_reason_is_422(api, reason):
    client, _runner, pid, _sid = api
    assert _resume(client, pid, by="a", reason=reason).status_code == 422


def test_resume_clears_pause_once_and_keeps_red(api):
    client, runner, pid, sid = api
    res = _resume(client, pid, by="ems", reason="fixed upstream")
    assert res.status_code == 200, res.text
    project = get_project(runner.engine, pid)
    assert project.landing_paused is None
    assert project.landing_pause_reason is None
    assert project.landing_paused_at is None
    assert project.landing_pause_head is None
    detail = client.get(f"/api/v1/stories/{sid}").json()
    notes = [n for n in note_events(detail) if n.get("land_pause_cleared")]
    assert len(notes) == 1
    assert notes[0]["by"] == "ems" and notes[0]["reason"] == "fixed upstream"
    with session_scope(runner.engine) as db:
        assert db.get(Story, sid).post_merge_state == "red"
    # second resume: not paused any more
    again = _resume(client, pid, by="ems", reason="again")
    assert again.status_code == 409
    assert again.json()["detail"] == "landing is not paused"
    assert len([n for n in note_events(client.get(f"/api/v1/stories/{sid}").json())
                if n.get("land_pause_cleared")]) == 1


def test_red_run_after_resume_pauses_again(env):
    runner, engine, root, pid = env
    set_project(engine, pid, post_merge_on_red="pause_landing")
    run_post_merge(runner)
    first = get_project(engine, pid).landing_paused_at
    assert first is not None
    set_project(
        engine, pid, landing_paused=None, landing_pause_reason=None,
        landing_paused_at=None, landing_pause_head=None,
    )
    run_post_merge(runner)
    project = get_project(engine, pid)
    assert project.landing_paused is True
    assert project.landing_paused_at is not None


@pytest.mark.usefixtures("stub_proof")
def test_resume_then_tick_lands_waiting_story(tmp_path, monkeypatch):
    server = _order_fake()
    try:
        with _three_landing(tmp_path, monkeypatch, server, "resume.db") as (
            client, pid, sids, _gw,
        ):
            runner = _hand_driven(client)
            _pause(runner, pid)
            for i in (7, 8, 9):
                server.statuses[f"h{i}"] = _race_statuses()
            runner._poll_landing_sync()
            assert not _merge_calls(server)
            res = _resume(client, pid, by="ems", reason="checked by hand")
            assert res.status_code == 200, res.text
            assert not get_project(runner.engine, pid).landing_paused
            for sid in sids:
                detail = client.get(f"/api/v1/stories/{sid}").json()
                notes = [n for n in note_events(detail) if n.get("land_pause_cleared")]
                assert len(notes) == 1
                assert notes[0]["by"] == "ems" and notes[0]["reason"] == "checked by hand"
            runner._poll_landing_sync()
            assert sum(_updates(server, i) for i in (7, 8, 9)) >= 1, server.requests
            monkeypatch.setattr(runner_module, "LAND_GREEN_UNMERGED_MIN_DWELL", 0.0)
            server.merge_base = "basehead2"
            server.statuses["h7-updated"] = _green_statuses()
            for _ in range(4):
                runner._poll_landing_sync()
            assert any("/pulls/7/merge" in m["path"] for m in _merge_calls(server)), server.requests
    finally:
        server.shutdown()
        server.server_close()
