"""A blocked dependency chain can be untangled without DELETE, and DELETE
refuses a story that still has live dependents."""

import json

from db_rows import force_row
from test_failed_lane import _supersede_client, _supersede_settings

API = "/api/v1/stories"


def _story(client, db_path, title, status, depends_on=()):
    """External stories are never picked up, so the forced status holds."""
    sid = client.post(API, json={"title": title, "execution": "headless"}).json()["id"]
    force_row(
        db_path,
        "stories",
        sid,
        status=status,
        execution="external",
        depends_on=json.dumps(list(depends_on)),
        error="dependency failed: A" if status == "blocked" else None,
    )
    return sid


def _get(client, sid):
    return client.get(f"{API}/{sid}").json()


def _chain(client, db_path):
    a = _story(client, db_path, "A", "failed")
    b = _story(client, db_path, "B", "blocked", [a])
    c = _story(client, db_path, "C", "blocked", [b])
    return a, b, c


def test_blocked_chain_untangles_without_delete(tmp_path, monkeypatch):
    client, repo, db_path = _supersede_client(tmp_path, monkeypatch, "chain")
    with client:
        _supersede_settings(client, repo)
        a, b, c = _chain(client, db_path)

        # a still-blocked story can have depends_on edited and stays blocked
        edited = client.patch(f"{API}/{c}", json={"depends_on": [b]})
        assert edited.status_code == 200, edited.text
        assert _get(client, c)["status"] == "blocked"

        # supersede C as a blocked story
        done = client.post(f"{API}/{c}/supersede", json={"reason": "r", "by": "t"})
        assert done.status_code == 200, done.text
        assert done.json()["status"] == "superseded"

        # unqueue B: back to backlog, stale error cleared
        out = client.post(f"{API}/{b}/unqueue")
        assert out.status_code == 200, out.text
        assert out.json()["status"] == "backlog"
        assert out.json()["error"] is None

        # re-point B away from A, then supersede A
        patched = client.patch(f"{API}/{b}", json={"depends_on": []})
        assert patched.status_code == 200, patched.text
        assert _get(client, b)["depends_on"] == []
        sup = client.post(f"{API}/{a}/supersede", json={"reason": "r", "by": "t"})
        assert sup.status_code == 200, sup.text
        assert sup.json()["status"] == "superseded"


def test_patch_blocked_story_changes_depends_on(tmp_path, monkeypatch):
    client, repo, db_path = _supersede_client(tmp_path, monkeypatch, "patch_deps")
    with client:
        _supersede_settings(client, repo)
        x = _story(client, db_path, "X", "failed")
        y = _story(client, db_path, "Y", "failed")
        b = _story(client, db_path, "B", "blocked", [x])
        resp = client.patch(f"{API}/{b}", json={"depends_on": [y]})
        assert resp.status_code == 200, resp.text
        got = _get(client, b)
        assert got["depends_on"] == [y]
        assert got["status"] == "blocked"


def test_supersede_blocked_story(tmp_path, monkeypatch):
    client, repo, db_path = _supersede_client(tmp_path, monkeypatch, "sup_blocked")
    with client:
        _supersede_settings(client, repo)
        _, b, _ = _chain(client, db_path)
        resp = client.post(f"{API}/{b}/supersede", json={"reason": "r", "by": "t"})
        # B has live dependent C: the inline check still refuses
        assert resp.status_code == 409
        assert "live dependents" in resp.json()["detail"]


def test_delete_refuses_live_dependents(tmp_path, monkeypatch):
    client, repo, db_path = _supersede_client(tmp_path, monkeypatch, "del_live")
    with client:
        _supersede_settings(client, repo)
        a, b, _ = _chain(client, db_path)
        resp = client.delete(f"{API}/{a}")
        assert resp.status_code == 409
        assert b in resp.json()["detail"]
        assert client.get(f"{API}/{a}").status_code == 200


def test_delete_allowed_when_dependents_are_finished(tmp_path, monkeypatch):
    client, repo, db_path = _supersede_client(tmp_path, monkeypatch, "del_done")
    with client:
        _supersede_settings(client, repo)
        a = _story(client, db_path, "A", "failed")
        _story(client, db_path, "B", "done", [a])
        _story(client, db_path, "C", "superseded", [a])
        resp = client.delete(f"{API}/{a}")
        assert resp.status_code == 204, resp.text
        assert client.get(f"{API}/{a}").status_code == 404
