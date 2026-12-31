"""Build reports: POST/GET /builds, the builds-only token, tag resolution."""

from __future__ import annotations

import pytest
from sqlmodel import Session, select
from test_auth import Api, _enable, _mint

from app.auth import token_hash, verify_builds_token
from app.main import create_app
from app.models import Build, HumanToken, Project, Repo
from app.routers.builds import resolve_build
from app.settings_store import get_builds_token_hash

SHA = "a" * 40


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "builds.db"))
    with Api(create_app()) as a:
        with Session(a.app.state.engine) as db:
            repo = Repo(name="myrepo", clone_url="https://example.com/o/myrepo.git")
            db.add(repo)
            db.commit()
            db.add(Project(name="p", root="/tmp/p", primary_repo_id=repo.id))
            db.commit()
        yield a


def _body(**kw):
    return {
        "repo": "myrepo",
        "commit_sha": SHA,
        "image": "reg/o/myrepo:T",
        "tag": "T",
        "built_at": "2026-11-27T10:00:00Z",
        **kw,
    }


def _setup(api):
    token = _mint(api.local)
    _enable(api.local)
    api.local.headers.update(_h(token))  # localhost has no rights of its own
    res = api.local.post("/api/v1/auth/builds-token")
    assert res.status_code == 200, res.text
    return token, res.json()["token"]


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def test_verify_builds_token_unit():
    assert verify_builds_token("x", token_hash("x"))
    assert not verify_builds_token("y", token_hash("x"))
    assert not verify_builds_token("x", None)
    assert not verify_builds_token("x", "")
    assert not verify_builds_token("", "")
    assert not verify_builds_token(None, token_hash("x"))


def test_post_then_get_and_resolve(api):
    _, bt = _setup(api)
    res = api.remote.post("/api/v1/builds", json=_body(), headers=_h(bt))
    assert res.status_code == 201, res.text
    rows = api.local.get("/api/v1/builds", params={"repo": "myrepo"}).json()
    assert [(r["tag"], r["commit_sha"]) for r in rows] == [("T", SHA)]
    with Session(api.app.state.engine) as db:
        assert resolve_build(db, "myrepo", "T").commit_sha == SHA
        assert resolve_build(db, "myrepo", "nope") is None


def test_builds_token_only_on_post_builds(api):
    _, bt = _setup(api)
    r = api.remote
    assert r.post("/api/v1/builds", json=_body(), headers=_h(bt)).status_code == 201
    for method, path in (
        ("GET", "/api/v1/builds"),
        ("GET", "/api/v1/stories"),
        ("POST", "/api/v1/auth/builds-token"),
        ("POST", "/mcp"),
    ):
        assert r.request(method, path, headers=_h(bt)).status_code == 401, path


def test_global_token_accepted(api):
    token, _ = _setup(api)
    res = api.remote.post("/api/v1/builds", json=_body(), headers=_h(token))
    assert res.status_code == 201, res.text


def test_no_token_and_wrong_token_refused(api):
    _setup(api)
    assert api.remote.post("/api/v1/builds", json=_body()).status_code == 401
    bad = api.remote.post("/api/v1/builds", json=_body(), headers=_h("nope"))
    assert bad.status_code == 401


def test_idempotent_and_moved_tag(api):
    _, bt = _setup(api)
    r = api.remote
    assert r.post("/api/v1/builds", json=_body(), headers=_h(bt)).status_code == 201
    assert r.post("/api/v1/builds", json=_body(), headers=_h(bt)).status_code == 200
    moved = r.post("/api/v1/builds", json=_body(commit_sha="b" * 40), headers=_h(bt))
    assert moved.status_code == 409
    with Session(api.app.state.engine) as db:
        rows = db.exec(select(Build)).all()
    assert len(rows) == 1 and rows[0].commit_sha == SHA


def test_unknown_repo_404(api):
    _, bt = _setup(api)
    res = api.remote.post("/api/v1/builds", json=_body(repo="zzz"), headers=_h(bt))
    assert res.status_code == 404


def test_list_order_and_limit(api):
    with Session(api.app.state.engine) as db:
        pid = db.exec(select(Project)).first().id
    for i, t in enumerate(("t1", "t2", "t3")):
        res = api.local.post(
            "/api/v1/builds",
            json=_body(tag=t, built_at=f"2026-11-27T10:0{i}:00Z"),
        )
        assert res.status_code == 201, res.text
    rows = api.local.get("/api/v1/builds").json()
    assert [r["tag"] for r in rows] == ["t3", "t2", "t1"]
    assert rows[0]["project_id"] == pid
    assert len(api.local.get("/api/v1/builds?limit=2").json()) == 2
    assert api.local.get("/api/v1/builds?limit=501").status_code == 422


def test_token_stored_hashed_and_not_in_settings(api):
    _, bt = _setup(api)
    assert get_builds_token_hash(api.app.state.engine) == token_hash(bt)
    assert bt not in api.local.get("/api/v1/settings").text
    rotated = api.local.post("/api/v1/auth/builds-token").json()
    assert rotated["rotated"] is True
    old = api.remote.post("/api/v1/builds", json=_body(), headers=_h(bt))
    assert old.status_code == 401


def test_builds_token_rotate_is_human_only(api):
    global_token, _ = _setup(api)
    with Session(api.app.state.engine) as db:
        db.add(HumanToken(label="owner", token_hash=token_hash("fubal_human"), hint=""))
        db.commit()
    res = api.local.post("/api/v1/auth/builds-token")
    assert res.status_code == 403
    assert "rotate builds token" in res.json()["detail"]
    assert api.remote.post("/api/v1/auth/builds-token", headers=_h(global_token)).status_code == 403
    res = api.remote.post("/api/v1/auth/builds-token", headers=_h("fubal_human"))
    assert res.status_code == 200, res.text
    token = res.json()["token"]
    assert token
    assert get_builds_token_hash(api.app.state.engine) == token_hash(token)
