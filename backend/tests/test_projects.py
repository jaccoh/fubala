"""Projects and the permission guardrail with live operator decisions."""

import re

import pytest
from sqlmodel import Session

from app.models import Project, Story
from app.schemas import HEAVY_KEYS
from tests.test_story_list_light import count_statements


@pytest.fixture
def two_dirs(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "inside.txt").write_text("inside content")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "notes.txt").write_text("outside content")
    return project, outside


def test_projects_crud(client):
    res = client.post(
        "/api/v1/projects", json={"name": "Fubala", "root": "/tmp", "extra_paths": []}
    )
    assert res.status_code == 201
    project = res.json()
    assert project["name"] == "Fubala" and project["root_exists"]

    listed = client.get("/api/v1/projects").json()
    assert any(p["id"] == project["id"] for p in listed)

    patched = client.patch(
        f"/api/v1/projects/{project['id']}", json={"name": "Fubala 2"}
    ).json()
    assert patched["name"] == "Fubala 2"

    story = client.post(
        "/api/v1/stories",
        json={"title": "in project", "project_id": project["id"]},
    ).json()
    assert story["project_id"] == project["id"]
    assert client.get("/api/v1/projects").json()[0]["story_count"] == 1

    assert client.delete(f"/api/v1/projects/{project['id']}").status_code == 204
    orphan = client.get(f"/api/v1/stories/{story['id']}").json()
    assert orphan["project_id"] is None




def test_fs_browse_lists_directories(tmp_path, monkeypatch, client):
    (tmp_path / "alpha").mkdir()
    (tmp_path / "Beta").mkdir()
    (tmp_path / "file.txt").write_text("x")
    res = client.get("/api/v1/projects/fs/browse", params={"path": str(tmp_path)})
    assert res.status_code == 200
    body = res.json()
    assert body["path"] == str(tmp_path)
    assert body["parent"] is not None
    names = [d["name"] for d in body["dirs"]]
    assert names == ["alpha", "Beta"]  # sorted, files excluded

    bad = client.get("/api/v1/projects/fs/browse", params={"path": str(tmp_path / "file.txt")})
    assert bad.status_code == 400

    home = client.get("/api/v1/projects/fs/browse")
    assert home.status_code == 200 and home.json()["dirs"] is not None


# ---- project executor (v0.10) -------------------------------------------


def test_project_executor_defaults_to_internal(client):
    """Created without executor, a project inherits the internal runner."""
    res = client.post(
        "/api/v1/projects", json={"name": "Default", "root": "/tmp"}
    )
    assert res.status_code == 201
    assert res.json()["executor"] == "internal"


def test_project_executor_set_on_create(client):
    res = client.post(
        "/api/v1/projects",
        json={"name": "Handoff", "root": "/tmp", "executor": "headless"},
    )
    assert res.status_code == 201
    assert res.json()["executor"] == "headless"


def test_project_executor_external_on_create_rejected(client):
    res = client.post(
        "/api/v1/projects",
        json={"name": "Ext", "root": "/tmp", "executor": "external"},
    )
    assert res.status_code == 400
    assert "removed" in res.json()["detail"]


def test_project_executor_invalid_on_create_rejected(client):
    res = client.post(
        "/api/v1/projects",
        json={"name": "Bad", "root": "/tmp", "executor": "sidecar"},
    )
    assert res.status_code == 400
    assert "executor" in res.json()["detail"]


def test_project_executor_toggle_and_validation(client):
    """PATCH can flip the executor; external and unknown values are a 400."""
    project = client.post(
        "/api/v1/projects", json={"name": "Flip", "root": "/tmp"}
    ).json()

    toggled = client.patch(
        f"/api/v1/projects/{project['id']}", json={"executor": "headless"}
    )
    assert toggled.status_code == 200
    assert toggled.json()["executor"] == "headless"

    removed = client.patch(
        f"/api/v1/projects/{project['id']}", json={"executor": "external"}
    )
    assert removed.status_code == 400
    assert "removed" in removed.json()["detail"]

    # and back
    back = client.patch(
        f"/api/v1/projects/{project['id']}", json={"executor": "internal"}
    )
    assert back.status_code == 200
    assert back.json()["executor"] == "internal"

    bad = client.patch(
        f"/api/v1/projects/{project['id']}", json={"executor": "hybrid"}
    )
    assert bad.status_code == 400
    assert "executor" in bad.json()["detail"]

    # a failed patch must not have mutated the stored value
    assert (
        client.get("/api/v1/projects").json()[0]["executor"] == "internal"
    )


def test_project_executor_toggle_never_rewrites_stories(client):
    """Inheritance is read-time: existing story rows keep their NULL
    (inherit) or concrete (override) values when the project flips."""
    project = client.post(
        "/api/v1/projects", json={"name": "Stable", "root": "/tmp"}
    ).json()
    inheriting = client.post(
        "/api/v1/stories",
        json={"title": "inherit story", "project_id": project["id"]},
    ).json()
    override = client.post(
        "/api/v1/stories",
        json={
            "title": "override story",
            "project_id": project["id"],
            "execution": "internal",
        },
    ).json()

    assert (
        client.patch(
            f"/api/v1/projects/{project['id']}", json={"executor": "headless"}
        ).status_code
        == 200
    )

    stories = {s["id"]: s for s in client.get("/api/v1/stories").json()}
    assert stories[inheriting["id"]]["execution_override"] is None
    assert stories[inheriting["id"]]["execution"] == "headless"
    assert stories[override["id"]]["execution_override"] == "internal"
    assert stories[override["id"]]["execution"] == "internal"


def _project_row(client, pid):
    return next(p for p in client.get("/api/v1/projects").json() if p["id"] == pid)


def test_project_weight_and_max_slots_defaults_and_patch(client):
    pid = client.post("/api/v1/projects", json={"name": "ws", "root": "/tmp"}).json()["id"]
    row = _project_row(client, pid)
    assert row["weight"] == 1 and row["max_slots"] is None

    res = client.patch(f"/api/v1/projects/{pid}", json={"weight": 2, "max_slots": 1})
    assert res.status_code == 200
    row = _project_row(client, pid)
    assert row["weight"] == 2 and row["max_slots"] == 1

    assert client.patch(f"/api/v1/projects/{pid}", json={"weight": 0}).status_code == 422
    assert client.patch(f"/api/v1/projects/{pid}", json={"max_slots": 0}).status_code == 422

    res = client.patch(f"/api/v1/projects/{pid}", json={"weight": None, "max_slots": None})
    assert res.status_code == 200
    row = _project_row(client, pid)
    assert row["weight"] == 1 and row["max_slots"] is None


def test_project_weight_and_max_slots_migrate_legacy_db(tmp_path, monkeypatch):
    import legacy_schema
    from fastapi.testclient import TestClient

    from app.main import create_app

    db_path = tmp_path / "legacy.db"
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(db_path))
    with TestClient(create_app(gateway=object())) as c:
        pid = c.post("/api/v1/projects", json={"name": "old", "root": "/tmp"}).json()["id"]
    legacy_schema.drop_columns("projects", ["weight", "max_slots"])
    with TestClient(create_app(gateway=object())) as c:
        row = _project_row(c, pid)
    assert row["weight"] == 1 and row["max_slots"] is None


def test_permissions_routes_are_gone(client):
    # With frontend/dist built, the SPA catch-all answers unknown GETs with 200,
    # so check the route table, and the 404 only for what the catch-all ignores.
    paths = {getattr(r, "path", "") for r in client.app.routes}
    assert not any(p.startswith("/api/v1/permissions") for p in paths)
    r = client.get("/api/v1/permissions/pending")
    assert r.status_code == 404 or "text/html" in r.headers.get("content-type", "")
    r = client.post("/api/v1/permissions/x/decide", json={"decision": "approve"})
    assert r.status_code in (404, 405)


@pytest.mark.parametrize(
    "raw",
    [
        "https://git.example.com/api/v1",
        "https://git.example.com/api/v1/",
        "https://git.example.com/",
    ],
)
def test_pr_api_base_is_normalised_on_create_and_patch(client, raw):
    want = "https://git.example.com"
    created = client.post(
        "/api/v1/projects", json={"name": "n", "root": "/tmp", "pr_api_base": raw}
    ).json()
    assert created["pr_api_base"] == want
    patched = client.patch(
        f"/api/v1/projects/{created['id']}", json={"pr_api_base": "https://x.test"}
    ).json()
    assert patched["pr_api_base"] == "https://x.test"
    patched = client.patch(
        f"/api/v1/projects/{created['id']}", json={"pr_api_base": raw}
    ).json()
    assert patched["pr_api_base"] == want
    cleared = client.patch(
        f"/api/v1/projects/{created['id']}", json={"pr_api_base": None}
    ).json()
    assert cleared["pr_api_base"] is None


def test_post_merge_settings_default_off(client):
    project = client.post("/api/v1/projects", json={"name": "pm", "root": "/tmp"}).json()
    assert project["post_merge_command"] is None
    assert project["post_merge_on_red"] == "alert"
    assert project["post_merge_active"] is False


def test_post_merge_command_patch_stores_and_blank_clears(client):
    pid = client.post("/api/v1/projects", json={"name": "pm", "root": "/tmp"}).json()["id"]
    res = client.patch(f"/api/v1/projects/{pid}", json={"post_merge_command": " make gate "})
    assert res.status_code == 200
    assert res.json()["post_merge_command"] == "make gate"
    assert res.json()["post_merge_active"] is True
    row = _project_row(client, pid)
    assert row["post_merge_command"] == "make gate" and row["post_merge_active"] is True

    # a patch that does not name the field leaves it alone
    client.patch(f"/api/v1/projects/{pid}", json={"name": "pm 2"})
    assert _project_row(client, pid)["post_merge_command"] == "make gate"

    for blank in ("", "  ", None):
        client.patch(f"/api/v1/projects/{pid}", json={"post_merge_command": "make gate"})
        res = client.patch(f"/api/v1/projects/{pid}", json={"post_merge_command": blank})
        assert res.status_code == 200
        row = _project_row(client, pid)
        assert row["post_merge_command"] is None and row["post_merge_active"] is False


def test_post_merge_on_red_accepts_only_known_values(client):
    for value in ("alert", "pause_landing"):
        res = client.post(
            "/api/v1/projects",
            json={"name": value, "root": "/tmp", "post_merge_command": "  ",
                  "post_merge_on_red": value},
        )
        assert res.status_code == 201
        assert res.json()["post_merge_on_red"] == value
        assert res.json()["post_merge_command"] is None
        assert res.json()["post_merge_active"] is False
    pid = res.json()["id"]
    for value in ("alert", "pause_landing"):
        res = client.patch(f"/api/v1/projects/{pid}", json={"post_merge_on_red": value})
        assert res.status_code == 200
        assert _project_row(client, pid)["post_merge_on_red"] == value
    for bad in ("stop", ""):
        assert client.patch(
            f"/api/v1/projects/{pid}", json={"post_merge_on_red": bad}
        ).status_code == 422
        assert client.post(
            "/api/v1/projects", json={"name": "bad", "root": "/tmp", "post_merge_on_red": bad}
        ).status_code == 422
    assert _project_row(client, pid)["post_merge_on_red"] == "pause_landing"
    # an explicit null clears it back to the default
    res = client.patch(f"/api/v1/projects/{pid}", json={"post_merge_on_red": None})
    assert res.json()["post_merge_on_red"] == "alert"


def test_post_merge_active_is_false_while_the_merge_train_is_on(client, tmp_path):
    project = client.post(
        "/api/v1/projects",
        json={
            "name": "train",
            "root": str(tmp_path),
            "delivery": "push",
            "pr_api_base": "http://127.0.0.1:1",
            "pr_repo": "acme/app",
            "pr_base_branch": "main",
            "pr_token_file": str(tmp_path / "token.txt"),
            "post_merge_command": "make gate",
        },
    ).json()
    assert project["post_merge_command"] == "make gate"
    assert project["post_merge_active"] is True
    res = client.patch(f"/api/v1/projects/{project['id']}", json={"merge_train": True})
    assert res.status_code == 200, res.text
    assert res.json()["merge_train"] is True
    assert res.json()["post_merge_command"] == "make gate"
    assert res.json()["post_merge_active"] is False
    res = client.patch(f"/api/v1/projects/{project['id']}", json={"merge_train": False})
    assert res.json()["post_merge_active"] is True


def test_land_job_defaults_true_and_round_trips(client, tmp_path):
    project = client.post("/api/v1/projects", json={"name": "lj", "root": str(tmp_path)}).json()
    assert project["land_job"] is True
    res = client.patch(f"/api/v1/projects/{project['id']}", json={"land_job": False})
    assert res.status_code == 200, res.text
    assert res.json()["land_job"] is False
    res = client.patch(f"/api/v1/projects/{project['id']}", json={"land_job": True})
    assert res.json()["land_job"] is True


def test_mcp_update_project_documents_land_job():
    from app import mcp_tools

    assert "land_job" in mcp_tools.update_project.__doc__
    assert "Gitea only" in mcp_tools.update_project.__doc__


def test_project_list_reads_no_heavy_story_column(client):
    # scheduler hard-off: its polling would add statements
    client.portal.call(client.app.state.story_runner.stop)
    long = dict.fromkeys(
        ("description", "acceptance", "spec", "spec_history", "verify_result", "ai_review"),
        "x" * 500,
    )
    with Session(client.app.state.engine) as db:
        for pid, count in (("one", 1), ("three", 3)):
            db.add(Project(id=pid, name=pid, root=f"/nonexistent/{pid}"))
            for i in range(count):
                db.add(Story(title=f"{pid} {i}", project_id=pid, **long))
        db.commit()
    heavy = re.compile(rf"stories\.({'|'.join(HEAVY_KEYS)})\b")

    with count_statements(client.app.state.engine) as statements:
        res = client.get("/api/v1/projects")

    assert res.status_code == 200
    assert {p["id"]: p["story_count"] for p in res.json()} == {"one": 1, "three": 3}
    assert any("stories." in s for s in statements)
    assert [s for s in statements if heavy.search(s)] == []


def test_project_says_whether_a_verify_command_is_set(client, tmp_path):
    client.patch("/api/v1/settings", json={"verify_command": ""})
    project = client.post("/api/v1/projects", json={"name": "v", "root": str(tmp_path)}).json()
    assert project["verify_command_set"] is False
    url = f"/api/v1/projects/{project['id']}"
    assert client.patch(url, json={"verify_command": "true"}).json()["verify_command_set"] is True
    assert client.patch(url, json={"verify_command": ""}).json()["verify_command_set"] is False
    client.patch("/api/v1/settings", json={"verify_command": "true"})
    listed = client.get("/api/v1/projects").json()
    assert [p["verify_command_set"] for p in listed if p["id"] == project["id"]] == [True]
