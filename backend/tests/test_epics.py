"""Epics and story dependencies."""

import time

from sqlmodel import Session, select

from app.models import EpicProject


def create_story(client, **body) -> dict:
    return client.post("/api/v1/stories", json={"title": "S", **body}).json()


def wait_for_status(client, story_id: str, want: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    story = None
    while time.time() < deadline:
        story = client.get(f"/api/v1/stories/{story_id}").json()
        if story["status"] == want:
            return story
        time.sleep(0.05)
    assert story is not None
    raise AssertionError(f"never reached {want}, last: {story['status']}")


# ---- epics ---------------------------------------------------------------


def test_epic_crud_and_story_membership(client, tmp_path):
    root = tmp_path / "alpha"
    root.mkdir()
    client.post("/api/v1/projects", json={"name": "alpha", "root": str(root)})
    epic = client.post("/api/v1/epics", json={"title": "Auth overhaul"}).json()
    assert epic["story_count"] == 0

    story = create_story(client, epic_id=epic["id"])
    assert story["epic_id"] == epic["id"]

    listed = client.get("/api/v1/epics").json()
    assert listed[0]["story_count"] == 1 and listed[0]["done_count"] == 0

    patched = client.patch(f"/api/v1/epics/{epic['id']}", json={"title": "Auth v2"}).json()
    assert patched["title"] == "Auth v2"

    # deleting keeps stories; they move to the project's maintenance epic
    assert client.delete(f"/api/v1/epics/{epic['id']}").status_code == 204
    moved = client.get(f"/api/v1/stories/{story['id']}").json()
    assert moved["epic_id"] and moved["epic_id"] != epic["id"]


def _proj(client, tmp_path, name) -> str:
    root = tmp_path / name
    root.mkdir()
    return client.post("/api/v1/projects", json={"name": name, "root": str(root)}).json()["id"]


def _links(client, epic_id) -> dict:
    with Session(client.app.state.engine) as db:
        rows = db.exec(select(EpicProject).where(EpicProject.epic_id == epic_id)).all()
    return {r.project_id: r.rank for r in rows}


def test_create_with_two_projects_links_at_last_rank(client, tmp_path):
    a = _proj(client, tmp_path, "alpha")
    b = _proj(client, tmp_path, "beta")
    client.post("/api/v1/epics", json={"title": "x", "projects": [a]})
    client.post("/api/v1/epics", json={"title": "y", "projects": [a]})
    res = client.post("/api/v1/epics", json={"title": "e", "projects": ["alpha", b, b]})
    assert res.status_code == 201, res.text
    epic = res.json()
    assert epic["state"] == "planned" and epic["is_maintenance"] is False
    assert _links(client, epic["id"]) == {a: 3, b: 1}
    assert epic["projects"] == sorted(
        [
            {"project_id": a, "rank": 3, "story_count": 0, "done_count": 0},
            {"project_id": b, "rank": 1, "story_count": 0, "done_count": 0},
        ],
        key=lambda p: p["project_id"],
    )
    assert client.post("/api/v1/epics", json={"title": "e", "projects": []}).status_code == 422


def test_create_without_projects_defaults_only_with_one_project(client, tmp_path):
    a = _proj(client, tmp_path, "alpha")
    ok = client.post("/api/v1/epics", json={"title": "e"})
    assert ok.status_code == 201 and list(_links(client, ok.json()["id"])) == [a]
    _proj(client, tmp_path, "beta")
    res = client.post("/api/v1/epics", json={"title": "e"})
    assert res.status_code == 422
    assert "alpha" in res.json()["detail"] and "beta" in res.json()["detail"]


def test_patch_projects_refuses_removal_with_stories_and_appends(client, tmp_path):
    a = _proj(client, tmp_path, "alpha")
    b = _proj(client, tmp_path, "beta")
    other = client.post("/api/v1/epics", json={"title": "o", "projects": [b]}).json()
    epic = client.post("/api/v1/epics", json={"title": "e", "projects": [a]}).json()
    create_story(client, project_id=a, epic_id=epic["id"])
    res = client.patch(f"/api/v1/epics/{epic['id']}", json={"projects": [b]})
    assert res.status_code == 409 and "1" in res.json()["detail"]
    assert _links(client, epic["id"]) == {a: 1}
    res = client.patch(f"/api/v1/epics/{epic['id']}", json={"projects": [a, b]})
    assert res.status_code == 200, res.text
    assert _links(client, epic["id"]) == {a: 1, b: 2}
    assert other["projects"][0]["rank"] == 1


def test_maintenance_epic_projects_are_fixed(client, tmp_path):
    a = _proj(client, tmp_path, "alpha")
    b = _proj(client, tmp_path, "beta")
    story = create_story(client, project_id=a)
    maint = story["epic_id"]
    assert client.patch(f"/api/v1/epics/{maint}", json={"projects": [a, b]}).status_code == 409


def test_list_epics_carry_state_and_projects(client, tmp_path):
    a = _proj(client, tmp_path, "alpha")
    create_story(client, project_id=a)
    client.post("/api/v1/epics", json={"title": "e"})
    listed = client.get("/api/v1/epics").json()
    assert len(listed) == 2
    for e in listed:
        assert {"state", "is_maintenance", "projects"} <= set(e)


def test_delete_moves_stories_to_maintenance_and_protects_it(client, tmp_path):
    root = tmp_path / "alpha"
    root.mkdir()
    pid = client.post("/api/v1/projects", json={"name": "alpha", "root": str(root)}).json()["id"]
    epic = client.post("/api/v1/epics", json={"title": "e"}).json()
    story = create_story(client, project_id=pid, epic_id=epic["id"])
    assert client.delete(f"/api/v1/epics/{epic['id']}").status_code == 204
    moved = client.get(f"/api/v1/stories/{story['id']}").json()
    maint = next(e for e in client.get("/api/v1/epics").json() if e["id"] == moved["epic_id"])
    assert maint["title"] == "maintenance"
    res = client.delete(f"/api/v1/epics/{maint['id']}")
    assert res.status_code == 409 and "cannot be deleted" in res.json()["detail"]
    for state in ("done", "archived"):
        res = client.patch(f"/api/v1/epics/{maint['id']}", json={"status": state})
        assert res.status_code == 409 and "cannot be closed" in res.json()["detail"]


def test_delete_epic_removes_epic_projects_rows(client, tmp_path):
    root = tmp_path / "alpha"
    root.mkdir()
    pid = client.post("/api/v1/projects", json={"name": "alpha", "root": str(root)}).json()["id"]
    b = client.post("/api/v1/epics", json={"title": "b"}).json()
    k = client.post("/api/v1/epics", json={"title": "k"}).json()
    story = create_story(client, project_id=pid, epic_id=b["id"])
    create_story(client, project_id=pid, epic_id=k["id"])

    def links(epic_id):
        with Session(client.app.state.engine) as db:
            return db.exec(select(EpicProject).where(EpicProject.epic_id == epic_id)).all()

    assert links(b["id"])
    k_before = [(r.id, r.rank) for r in links(k["id"])]
    assert k_before
    assert client.delete(f"/api/v1/epics/{b['id']}").status_code == 204
    assert links(b["id"]) == []
    assert [(r.id, r.rank) for r in links(k["id"])] == k_before
    moved = client.get(f"/api/v1/stories/{story['id']}").json()
    maint = next(e for e in client.get("/api/v1/epics").json() if e["id"] == moved["epic_id"])
    assert maint["title"] == "maintenance"
    assert links(maint["id"])


# ---- dependencies ----------------------------------------------------------


def test_dependency_validation(client):
    a = create_story(client)
    b = create_story(client, depends_on=[a["id"]])
    assert b["depends_on"] == [a["id"]]

    detail = client.get(f"/api/v1/stories/{b['id']}").json()
    assert detail["blocking"][0]["id"] == a["id"]

    # unknown dep, self dep, direct cycle, transitive cycle
    res = client.post("/api/v1/stories", json={"title": "x", "depends_on": ["nope"]})
    assert res.status_code == 400
    res = client.patch(f"/api/v1/stories/{a['id']}", json={"depends_on": [a["id"]]})
    assert res.status_code == 400 and "itself" in res.json()["detail"]
    res = client.patch(f"/api/v1/stories/{a['id']}", json={"depends_on": [b["id"]]})
    assert res.status_code == 400 and "cycle" in res.json()["detail"]
    c = create_story(client, depends_on=[b["id"]])
    res = client.patch(f"/api/v1/stories/{a['id']}", json={"depends_on": [c["id"]]})
    assert res.status_code == 400 and "cycle" in res.json()["detail"]


def test_scheduler_skips_blocked_stories(client):
    a = create_story(client, title="unblock first", kind="info")
    b = create_story(client, title="blocked one", depends_on=[a["id"]])
    client.post(f"/api/v1/stories/{a['id']}/queue")
    client.post(f"/api/v1/stories/{b['id']}/queue")

    # a runs to human_review; b must still be queued (dependency unfinished)
    wait_for_status(client, a["id"], "human_review")
    assert client.get(f"/api/v1/stories/{b['id']}").json()["status"] == "queued"

    # finish a (info story: approve completes) -> b becomes eligible
    client.post(f"/api/v1/stories/{a['id']}/approve", json={"by": "t"})
    b_done = wait_for_status(client, b["id"], "human_review")
    assert b_done["status"] == "human_review"


def test_blocking_list_shows_only_unfinished(client):
    a = create_story(client)
    b = create_story(client, depends_on=[a["id"]])
    client.patch(f"/api/v1/stories/{a['id']}", json={"status": "backlog"})  # no-op guard
    detail = client.get(f"/api/v1/stories/{b['id']}").json()
    assert len(detail["blocking"]) == 1


def test_failed_dependency_cascades_to_dependents(client, monkeypatch, tmp_path):
    # force an immediate provider failure for the prerequisite
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.providers import GatewayError

    class BoomGateway:
        async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None):
            raise GatewayError("[echo] kaput")
            yield  # pragma: no cover

    # per-test DB (tmp_path is worker-unique under xdist; a fixed /tmp path
    # would collide between workers and between parallel stories)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "cascade.db"))
    with TestClient(create_app(gateway=BoomGateway())) as c:
        c.patch("/api/v1/settings", json={"story_poll_interval": 0.05})
        a = c.post("/api/v1/stories", json={"title": "root"}).json()
        b = c.post("/api/v1/stories", json={"title": "child", "depends_on": [a["id"]]}).json()
        d = c.post("/api/v1/stories", json={"title": "grandchild", "depends_on": [b["id"]]}).json()
        running = c.post("/api/v1/stories", json={"title": "unrelated"}).json()

        # queue the dependent FIRST: the cascade fires once, when a fails (a
        # tick after a is queued). If b were queued after that pass — possible
        # when a xdist-loaded worker stretches the gap between the two POSTs
        # past the 50ms poll — the cascade would never see b queued and it
        # would sit queued forever.
        c.post(f"/api/v1/stories/{b['id']}/queue")
        c.post(f"/api/v1/stories/{a['id']}/queue")

        # the cascade to dependents happens right after the prerequisite's
        # failure lands — poll for it instead of asserting immediately (a
        # slow tick could still be mid-cascade)
        child = wait_for_status(c, b["id"], "blocked")
        grandchild = wait_for_status(c, d["id"], "blocked")
        assert "dependency failed: root" in child["error"]
        assert grandchild["status"] == "blocked"  # transitive cascade
        assert c.get(f"/api/v1/stories/{running['id']}").json()["status"] == "backlog"


def test_retry_after_infra_failure_reopens_cascade(client, monkeypatch, tmp_path):
    """An infrastructure failure cascades like any other; the retry restores
    the dependents exactly as a cancel-and-retry does (same _fail path)."""
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.providers import GatewayError

    class InfraBoomGateway:
        async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None):
            # "authenticationerror"/"api key" are INFRA_MARKERS: the story
            # fails with the "infrastructure: " prefix, not a requeue
            raise GatewayError("[echo] AuthenticationError: invalid api key")
            yield  # pragma: no cover

    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "infra-cascade.db"))
    with TestClient(create_app(gateway=InfraBoomGateway())) as c:
        c.patch("/api/v1/settings", json={"story_poll_interval": 0.05})
        root = c.post("/api/v1/stories", json={"title": "root"}).json()
        b = c.post(
            "/api/v1/stories", json={"title": "child", "depends_on": [root["id"]]}
        ).json()
        d = c.post(
            "/api/v1/stories", json={"title": "grandchild", "depends_on": [b["id"]]}
        ).json()
        c.post(f"/api/v1/stories/{b['id']}/queue")
        c.post(f"/api/v1/stories/{root['id']}/queue")

        root_final = wait_for_status(c, root["id"], "failed")
        assert root_final["error"].startswith("infrastructure: ")
        child = wait_for_status(c, b["id"], "blocked")
        grandchild = wait_for_status(c, d["id"], "blocked")
        assert child["error"] == "dependency failed: root"
        assert grandchild["error"] == "dependency failed: child"

        # scheduler HARD-off so the assertions below cannot race a fresh run
        # of the retried root (which would fail again on the same gateway)
        c.portal.call(c.app.state.story_runner.stop)

        out = c.post(f"/api/v1/stories/{root['id']}/retry", json={"stage": "queued"}).json()
        assert out["status"] == "queued" and out["error"] is None

        assert c.get(f"/api/v1/stories/{b['id']}").json()["status"] == "queued"
        restored = c.get(f"/api/v1/stories/{d['id']}").json()
        assert restored["status"] == "backlog" and restored["error"] is None
        notes = [e["data"] for e in restored["events"] if e["kind"] == "note"]
        assert any("re-opened: child was retried" in t for t in notes), notes
