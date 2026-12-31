"""Caller identity: human / legacy / agent."""

from __future__ import annotations

import asyncio
import os

import pytest
from fastapi import BackgroundTasks, Depends, Request
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.auth import (
    caller_role,
    human_session_value,
    require_human,
    require_human_token,
    resolve_caller,
    session_value,
    token_hash,
    with_actor_role,
)
from app.db import init_db
from app.main import create_app
from app.models import HumanToken
from app.settings_store import set_api_token

pytestmark = pytest.mark.usefixtures("production_identity")

LEGACY = "fubal_legacy"
HUMAN = "fubal_human"
H = token_hash(HUMAN)
ON = {"api_auth_enabled": True}


def _hdr(bearer=None, cookie=None):
    out = []
    if bearer:
        out.append((b"authorization", f"Bearer {bearer}".encode()))
    if cookie:
        out.append((b"cookie", f"fubala_session={cookie}".encode()))
    return out


def test_resolve_caller_matrix():
    r = resolve_caller
    assert r(_hdr(HUMAN), ON, LEGACY, {H: None}) == ("human", False, None)
    cookie = _hdr(cookie=human_session_value(H))
    assert r(cookie, ON, LEGACY, {H: None}) == ("human", False, None)
    assert r(_hdr(HUMAN), ON, LEGACY, {H: "owner"}) == ("human", False, "owner")
    for settings in (ON, {}):
        assert r(_hdr(LEGACY), settings, LEGACY, {}) == ("legacy", True, None)
        assert r(_hdr(LEGACY), settings, LEGACY, {H: None}) == ("agent", False, None)
        session = _hdr(cookie=session_value(LEGACY))
        assert r(session, settings, LEGACY, {})[0] == "legacy"
        assert r(session, settings, LEGACY, {H: None})[0] == "agent"
    # no credential: nobody with auth on, an agent with auth off
    for headers in ([], _hdr("fubal_wrong")):
        assert r(headers, ON, LEGACY, {})[0] is None
        assert r(headers, {}, LEGACY, {})[0] == "agent"
    # revoked human token: its hash is no longer listed
    assert r(_hdr(HUMAN), ON, LEGACY, {})[0] is None
    assert r(_hdr(cookie=human_session_value(H)), ON, LEGACY, {})[0] is None
    # a forwarded actor decides alone, and only legacy keeps its rights
    actor = {"actor_role": "legacy"}
    assert r([], ON, LEGACY, {}, actor)[0] == "legacy"
    assert r([], ON, LEGACY, {H: None}, actor)[0] == "agent"
    assert r(_hdr(HUMAN), ON, LEGACY, {H: None}, {"actor_role": "human"})[0] == "agent"


def test_caller_role_none_is_agent():
    assert caller_role(None) == "agent"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "id.db"))
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    app = create_app()
    init_db(app.state.engine)
    return app


def _boot(c, secret="s3cret", token=LEGACY):
    return c.post(
        "/api/v1/auth/bootstrap",
        json={"label": "owner", "secret": secret},
        headers={"Authorization": f"Bearer {token}"},
    )


def test_bootstrap_flow(env):
    set_api_token(env.state.engine, LEGACY)
    with TestClient(env) as c:
        assert "FUBALA_OWNER_BOOTSTRAP" not in os.environ
        who = c.get("/api/v1/auth/whoami", headers={"Authorization": f"Bearer {LEGACY}"})
        assert who.json() == {"role": "legacy", "bootstrap": True}
        assert _boot(c, "wrong").status_code == 403
        assert _boot(c, "").status_code == 403
        r = _boot(c)
        assert r.status_code == 200
        token = r.json()["token"]
        assert r.json()["hint"] == token[-4:]
        with Session(env.state.engine) as db:
            rows = db.exec(select(HumanToken)).all()
        assert [x.token_hash for x in rows] == [token_hash(token)]
        assert token not in repr(rows[0].model_dump())
        assert _boot(c).status_code == 409
        auth = {"Authorization": f"Bearer {token}"}
        assert c.get("/api/v1/auth/whoami", headers=auth).json() == {
            "role": "human",
            "bootstrap": False,
        }
        legacy = {"Authorization": f"Bearer {LEGACY}"}
        assert c.get("/api/v1/auth/whoami", headers=legacy).json()["role"] == "agent"
        # human cookie
        s = c.post("/api/v1/auth/session", headers=auth)
        assert s.status_code == 200
        c.cookies.set("fubala_session", s.cookies["fubala_session"])
        assert c.get("/api/v1/auth/whoami").json()["role"] == "human"


def test_legacy_bearer_alone_and_no_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "n.db"))
    monkeypatch.delenv("FUBALA_OWNER_BOOTSTRAP", raising=False)
    app = create_app()
    init_db(app.state.engine)
    set_api_token(app.state.engine, LEGACY)
    with TestClient(app) as c:
        assert _boot(c, "").status_code == 403
        assert _boot(c, "anything").status_code == 403


def test_used_secret_and_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "r.db"))

    def start(secret):
        monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", secret)
        return create_app()

    app = start("one")
    with TestClient(app) as c:
        token = _boot(c, "one", token="x").json()["token"]
    # restart with the used secret: nothing changes
    app = start("one")
    with TestClient(app) as c:
        r = c.get("/api/v1/auth/whoami", headers={"Authorization": f"Bearer {token}"})
        assert r.json()["role"] == "human"
    # a new secret revokes every human token and reopens bootstrap once
    app = start("two")
    with TestClient(app) as c:
        assert c.get("/api/v1/auth/whoami").status_code == 401
        assert _boot(c, "one", token="x").status_code == 403
        assert _boot(c, "two", token="x").status_code == 200
        assert _boot(c, "two", token="x").status_code == 409


def test_guards_and_actor_role_do_not_inherit(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "g.db"))
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s")
    app = create_app()
    init_db(app.state.engine)
    set_api_token(app.state.engine, LEGACY)
    seen: list[dict] = []

    @app.get("/api/v1/zz-guard", dependencies=[Depends(require_human("act", "ask a human"))])
    def guard() -> dict:
        return {}

    @app.get("/api/v1/zz-token", dependencies=[Depends(require_human_token("act", "use a token"))])
    def guard_token() -> dict:
        return {}

    @app.get("/api/v1/zz-spawn")
    async def spawn(request: Request, tasks: BackgroundTasks) -> dict:
        async def child():
            seen.append(with_actor_role({}, None))

        tasks.add_task(lambda: seen.append(with_actor_role({}, None)))
        await asyncio.create_task(child())
        seen.append(with_actor_role({}, request))
        return {}

    # a built frontend/dist registers the SPA catch-all first; keep it last
    app.router.routes.sort(key=lambda r: getattr(r, "path", "") == "/{full_path:path}")
    with TestClient(app) as c:
        legacy = {"Authorization": f"Bearer {LEGACY}"}
        assert c.get("/api/v1/zz-guard", headers=legacy).status_code == 200
        assert c.get("/api/v1/zz-token", headers=legacy).status_code == 403
        token = _boot(c, "s").json()["token"]
        human = {"Authorization": f"Bearer {token}"}
        r = c.get("/api/v1/zz-guard", headers=legacy)
        assert r.status_code == 403
        assert r.json()["detail"] == "human-only action act: agents are refused; ask a human"
        assert c.get("/api/v1/zz-guard", headers=human).status_code == 200
        assert c.get("/api/v1/zz-token", headers=human).status_code == 200
        assert c.get("/api/v1/zz-spawn", headers=human).status_code == 200
    # order: child task, handler, background task
    assert [e["actor_role"] for e in seen] == ["agent", "human", "agent"]


def _hmac_old(hash_hex: str) -> str:
    import hashlib
    import hmac

    key = hashlib.sha256(b"fubala-session-v1").digest()
    return "h." + hmac.new(key, hash_hex.encode(), hashlib.sha256).hexdigest()


def test_human_session_and_token_management(env):
    set_api_token(env.state.engine, LEGACY)
    with TestClient(env) as c:
        legacy = {"Authorization": f"Bearer {LEGACY}"}
        # bootstrap: legacy Bearer and no credential are refused
        for kw in ({"headers": legacy}, {}):
            assert c.get("/api/v1/auth/human-tokens", **kw).status_code == 403
            assert c.post("/api/v1/auth/human-tokens", json={"label": "x"}, **kw).status_code == 403
            assert c.delete("/api/v1/auth/human-tokens/1", **kw).status_code == 403
        first = _boot(c).json()["token"]
        human = {"Authorization": f"Bearer {first}"}
        # agent after bootstrap
        assert c.get("/api/v1/auth/human-tokens", headers=legacy).status_code == 403
        assert (
            c.post("/api/v1/auth/human-tokens", json={"label": "x"}, headers=legacy).status_code
            == 403
        )
        assert c.delete("/api/v1/auth/human-tokens/1", headers=legacy).status_code == 403
        # issue
        assert (
            c.post("/api/v1/auth/human-tokens", json={"label": " "}, headers=human).status_code
            == 422
        )
        issued = c.post("/api/v1/auth/human-tokens", json={"label": "second"}, headers=human)
        assert issued.status_code == 200
        second = issued.json()["token"]
        assert issued.json()["hint"] == second[-4:]
        with Session(env.state.engine) as db:
            assert second not in repr([r.model_dump() for r in db.exec(select(HumanToken)).all()])
        # cookie differs from the legacy key and resolves to human
        s = c.post("/api/v1/auth/session", headers={"Authorization": f"Bearer {second}"})
        cookie = s.cookies["fubala_session"]
        assert cookie == human_session_value(token_hash(second))
        assert cookie != _hmac_old(token_hash(second))
        c.cookies.set("fubala_session", cookie)
        assert c.get("/api/v1/auth/whoami").json()["role"] == "human"
        # the token value appears nowhere else
        listed = c.get("/api/v1/auth/human-tokens", headers=human)
        assert [i["label"] for i in listed.json()] == ["owner", "second"]
        assert all(
            set(i) == {"id", "label", "hint", "created_at", "revoked_at"} for i in listed.json()
        )
        second_id = issued.json()["id"]
        revoked = c.delete(f"/api/v1/auth/human-tokens/{second_id}", headers=human)
        assert revoked.status_code == 200 and revoked.json()["revoked_at"]
        again = c.delete(f"/api/v1/auth/human-tokens/{second_id}", headers=human)
        assert again.status_code == 200
        responses = [
            listed,
            revoked,
            c.get("/api/v1/auth/whoami", headers=human),
            c.post("/api/v1/auth/session", headers=human),
            c.get("/api/v1/settings", headers=human),
        ]
        for r in responses:
            assert second not in r.text
            assert second not in str(r.headers)
        # revoked: the cookie is no longer human (the session post above replaced the jar)
        c.cookies.clear()
        c.cookies.set("fubala_session", cookie)
        assert c.get("/api/v1/auth/whoami").json()["role"] != "human"
        assert c.delete("/api/v1/auth/human-tokens/9999", headers=human).status_code == 404
        # the last one cannot be revoked
        owner_id = listed.json()[0]["id"]
        assert c.delete(f"/api/v1/auth/human-tokens/{owner_id}", headers=human).status_code == 409
