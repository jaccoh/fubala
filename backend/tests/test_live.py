"""Live B: read running images per live_namespaces (read-only, never raises)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from sqlmodel import Session, SQLModel, create_engine
from test_auth import Api, _enable, _mint

from app import live
from app.main import create_app
from app.models import Build, Project

SHA = "b" * 40


class ApiException(Exception):
    def __init__(self, status: int):
        super().__init__(f"({status})")
        self.status = status


def _dep(name: str, image: str) -> dict:
    return {
        "metadata": {"name": name},
        "spec": {"template": {"spec": {"containers": [{"name": "app", "image": image}]}}},
    }


class FakeReader:
    def __init__(self, data: dict):
        self.data = data

    def list_deployments(self, namespace: str) -> list[dict]:
        value = self.data[namespace]
        if isinstance(value, Exception):
            raise value
        return value


@pytest.fixture(autouse=True)
def _reset():
    yield
    live.set_reader_factory(None)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        p = Project(name="p", root="/tmp/p", live_namespaces=json.dumps(["ns1"]))
        s.add(p)
        s.commit()
        s.add(
            Build(
                project_id=p.id,
                repo="r",
                commit_sha=SHA,
                image="reg/o/app:T1",
                tag="T1",
                built_at=datetime.now(UTC),
            )
        )
        s.commit()
        s.refresh(p)
        yield s, p


def test_image_resolves_to_commit(db):
    s, p = db
    live.set_reader_factory(lambda: FakeReader({"ns1": [_dep("web", "reg/o/app:T1")]}))
    res = live.read_running(s, p)
    assert res.status == "ok"
    assert res.entries == [
        {
            "namespace": "ns1",
            "deployment": "web",
            "container": "app",
            "image_repo": "reg/o/app",
            "tag": "T1",
            "commit_sha": SHA,
            "unknown_reason": None,
        }
    ]


def test_403_is_unknown_without_raising(db):
    s, p = db
    live.set_reader_factory(lambda: FakeReader({"ns1": ApiException(403)}))
    res = live.read_running(s, p)
    assert res.status == "unknown"
    assert res.reason == "rbac forbidden (403) in ns1"


def test_one_namespace_failing_keeps_the_others(db):
    s, p = db
    p.live_namespaces = json.dumps(["bad", "ns1"])
    live.set_reader_factory(
        lambda: FakeReader({"bad": RuntimeError("boom"), "ns1": [_dep("web", "reg/o/app:T1")]})
    )
    res = live.read_running(s, p)
    assert res.status == "ok"
    assert res.entries[0]["unknown_reason"].startswith("read failed in bad")
    assert res.entries[1]["commit_sha"] == SHA


def test_empty_namespaces_is_unknown(db):
    s, p = db
    p.live_namespaces = None
    res = live.read_running(s, p)
    assert (res.status, res.reason) == ("unknown", "no live_namespaces")


def test_no_in_cluster_token_is_unknown(db, monkeypatch):
    s, p = db
    monkeypatch.setattr(live.pods, "in_cluster", lambda: False)
    res = live.read_running(s, p)
    assert (res.status, res.reason) == ("unknown", "no in-cluster token")


def test_tag_without_build_row_and_digest(db):
    s, p = db
    live.set_reader_factory(
        lambda: FakeReader(
            {
                "ns1": [
                    _dep("a", "reg/o/app:NOPE"),
                    _dep("b", "reg/o/app@sha256:abc"),
                    _dep("c", "other/app:T1"),
                ]
            }
        )
    )
    reasons = [e["unknown_reason"] for e in live.read_running(s, p).entries]
    assert reasons == [
        "tag without a build row",
        "no tag (digest or latest-less image)",
        "tag without a build row",
    ]


def test_split_image():
    assert live.split_image("host:5000/o/app:T") == ("host:5000/o/app", "T")
    assert live.split_image("host:5000/o/app") == ("host:5000/o/app", None)
    assert live.split_image("o/app:T@sha256:ab") == ("o/app", None)


def test_live_namespaces_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "live.db"))
    with Api(create_app()) as api:
        token = _mint(api.local)
        _enable(api.local)
        h = {"Authorization": f"Bearer {token}"}
        pid = api.local.post(
            "/api/v1/projects", json={"name": "p", "root": str(tmp_path)}, headers=h
        ).json()["id"]
        res = api.local.patch(
            f"/api/v1/projects/{pid}",
            json={"live_namespaces": [" a ", "b", "a", ""]},
            headers=h,
        )
        assert res.status_code == 200, res.text
        assert res.json()["live_namespaces"] == ["a", "b"]
        got = [p for p in api.local.get("/api/v1/projects", headers=h).json() if p["id"] == pid]
        assert got[0]["live_namespaces"] == ["a", "b"]
