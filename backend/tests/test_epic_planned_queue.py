"""Planned-epic queue guard: backlog -> queued is refused unless urgent."""

from sqlmodel import Session
from test_epic_activation import _seed
from test_mcp_http import app_client, call, call_raw  # noqa: F401

from app.models import Epic, Story, StoryStatus

SPEC = "## Goal\nx\n"


def _setup(c, state="planned", status=StoryStatus.BACKLOG, **extra):
    _seed(c.app.state.engine, {}, [("e1", "Epic One", state, [], extra)])
    with Session(c.app.state.engine) as db:
        s = Story(title="S", status=status, epic_id="e1", spec=SPEC)
        db.add(s)
        db.commit()
        return s.id


def _queue(c, sid):
    return c.post(f"/api/v1/stories/{sid}/queue")


def test_a_refused_with_reason(app_client):  # noqa: F811
    sid = _setup(app_client)
    r = _queue(app_client, sid)
    assert r.status_code == 409
    d = r.json()["detail"]
    assert "e1" in d and "Epic One" in d and "activate" in d and "urgent" in d


def test_b_urgent_queued(app_client):  # noqa: F811
    c = app_client
    sid = _setup(c)
    assert c.patch(f"/api/v1/stories/{sid}", json={"priority": "urgent"}).status_code == 200
    r = _queue(c, sid)
    assert r.status_code == 200 and r.json()["status"] == "queued"


def test_c_after_activate(app_client):  # noqa: F811
    c = app_client
    sid = _setup(c)
    assert c.post("/api/v1/epics/e1/activate").status_code == 200
    r = _queue(c, sid)
    assert r.status_code == 200 and r.json()["status"] == "queued"


def test_d_maintenance(app_client):  # noqa: F811
    c = app_client
    sid = _setup(c, is_maintenance=True)
    r = _queue(c, sid)
    assert r.status_code == 200 and r.json()["status"] == "queued"


def test_e_reject_requeues(app_client):  # noqa: F811
    c = app_client
    sid = _setup(c, state="active", status=StoryStatus.HUMAN_REVIEW)
    with Session(c.app.state.engine) as db:
        db.get(Epic, "e1").state = "planned"
        db.commit()
    r = c.post(f"/api/v1/stories/{sid}/reject", json={"reason": "redo"})
    assert r.status_code == 200 and r.json()["status"] == "queued"


def test_f_mcp_text(app_client):  # noqa: F811
    sid = _setup(app_client)
    text = call(app_client, "story_action", {"story_id": sid, "action": "queue"})
    assert "Epic One" in text and "urgent" in text


def test_g_retry_from_backlog_refused(app_client):  # noqa: F811
    c = app_client
    sid = _setup(c)
    r = c.post(f"/api/v1/stories/{sid}/retry", json={"stage": "queued"})
    assert r.status_code == 409
    assert c.get(f"/api/v1/stories/{sid}").json()["status"] == "backlog"


def test_h_retry_from_failed_allowed(app_client):  # noqa: F811
    c = app_client
    sid = _setup(c, status=StoryStatus.FAILED)
    r = c.post(f"/api/v1/stories/{sid}/retry", json={"stage": "queued"})
    assert r.status_code == 200 and r.json()["status"] == "queued"


def test_i_park_from_backlog(app_client):  # noqa: F811
    c = app_client
    sid = _setup(c)
    until = "2099-01-01T00:00:00Z"
    r = c.patch(f"/api/v1/stories/{sid}", json={"wait_until": until, "wait_reason": "later"})
    assert r.status_code == 409
    body = {"wait_until": until, "wait_reason": "later", "wait_then": "backlog"}
    r = c.patch(f"/api/v1/stories/{sid}", json=body)
    assert r.status_code == 200
