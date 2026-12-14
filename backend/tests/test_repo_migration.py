"""Startup backfill of a primary repo for every existing project."""

import json
import re
import subprocess
from types import SimpleNamespace

import legacy_schema
from fastapi.testclient import TestClient
from sqlmodel import select

from app.db import session_scope
from app.main import create_app
from app.models import Project, Repo, Story, StoryStatus


def _git(path, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=path, check=True,
        capture_output=True,
    )


def _repo(path, origin=None) -> str:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("x\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "i")
    if origin is not None:
        _git(path, "remote", "add", "origin", str(origin))
        _git(path, "push", "-q", "origin", "main")
        _git(path, "fetch", "-q", "origin")
        _git(path, "remote", "set-head", "origin", "--auto")
    return str(path)


def _bare(path):
    path.mkdir(parents=True)
    _git(path, "init", "-q", "--bare", "-b", "main")
    return path


def _boot(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "m.db"))
    return TestClient(create_app(gateway=object()))


def _repos(client):
    with session_scope(client.app.state.engine) as db:
        return {r.id: SimpleNamespace(**r.model_dump()) for r in db.exec(select(Repo)).all()}, {
            p.id: p.primary_repo_id for p in db.exec(select(Project)).all()
        }


def _project(client, project_id):
    return next(p for p in client.get("/api/v1/projects").json() if p["id"] == project_id)


def _make_projects(client, tmp_path):
    bare = _bare(tmp_path / "origin.git")
    with_origin = _repo(tmp_path / "a" / "app", origin=bare)
    no_origin = _repo(tmp_path / "b" / "app")
    solo = _repo(tmp_path / "solo")
    ids = {}
    for key, root in (("origin", with_origin), ("clash", no_origin), ("solo", solo)):
        ids[key] = client.post("/api/v1/projects", json={"name": key, "root": root}).json()["id"]
    return ids, {"origin": with_origin, "clash": no_origin, "solo": solo}, bare


def test_two_runs_leave_one_repo_per_project(tmp_path, monkeypatch):
    with _boot(tmp_path, monkeypatch) as client:
        ids, roots, bare = _make_projects(client, tmp_path)
    with _boot(tmp_path, monkeypatch) as client:
        repos1, prim1 = _repos(client)
    with _boot(tmp_path, monkeypatch) as client:
        repos2, prim2 = _repos(client)
    assert prim1 == prim2
    assert all(prim1[i] for i in ids.values())
    assert len(repos1) == len(repos2) == 3
    by_id = repos2
    origin = by_id[prim2[ids["origin"]]]
    assert origin.clone_url == str(bare)
    assert origin.default_branch == "main"
    assert origin.write_allowed is True
    assert origin.local_path == roots["origin"]


def test_project_without_origin_is_local_only(tmp_path, monkeypatch):
    with _boot(tmp_path, monkeypatch) as client:
        ids, roots, _ = _make_projects(client, tmp_path)
    with _boot(tmp_path, monkeypatch) as client:
        repos, prim = _repos(client)
    solo = repos[prim[ids["solo"]]]
    assert solo.clone_url == ""
    assert solo.local_path == roots["solo"]
    assert solo.default_branch == "main"
    assert solo.name == "solo"


def test_same_basename_gets_numbered_suffix(tmp_path, monkeypatch):
    with _boot(tmp_path, monkeypatch) as client:
        ids, _, _ = _make_projects(client, tmp_path)
    with _boot(tmp_path, monkeypatch) as client:
        repos, prim = _repos(client)
    names = {repos[prim[ids["origin"]]].name, repos[prim[ids["clash"]]].name}
    assert names == {"app", "app-2"}


def test_project_api_keeps_every_old_field(tmp_path, monkeypatch):
    with _boot(tmp_path, monkeypatch) as client:
        ids, _, _ = _make_projects(client, tmp_path)
        before = _project(client, ids["solo"])
    with _boot(tmp_path, monkeypatch) as client:
        after = _project(client, ids["solo"])
    assert set(before) <= set(after)
    assert "primary_repo_id" not in after
    # `live` is derived from the repo rows, which the migration creates
    before.pop("live"), after.pop("live")
    assert before == after


def test_delete_repo_guards(tmp_path, monkeypatch):
    with _boot(tmp_path, monkeypatch) as client:
        ids, _, _ = _make_projects(client, tmp_path)
    with _boot(tmp_path, monkeypatch) as client:
        repos, prim = _repos(client)
        primary_id = prim[ids["solo"]]
        r = client.delete(f"/api/v1/repos/{primary_id}")
        assert r.status_code == 409
        assert ids["solo"] in r.json()["detail"]

        extra = client.post(
            "/api/v1/repos",
            json={"name": "extra", "clone_url": "https://example.com/x.git"},
        ).json()
        client.patch(f"/api/v1/projects/{ids['solo']}", json={"extra_repo_ids": [extra["id"]]})
        assert client.delete(f"/api/v1/repos/{extra['id']}").status_code == 409
        client.patch(f"/api/v1/projects/{ids['solo']}", json={"extra_repo_ids": []})

        story = client.post(
            "/api/v1/stories", json={"title": "s", "project_id": ids["solo"]}
        ).json()
        with session_scope(client.app.state.engine) as db:
            row = db.get(Story, story["id"])
            row.repo_pins = json.dumps({"extra": "abc"})
            db.add(row)
        assert client.delete(f"/api/v1/repos/{extra['id']}").status_code == 409
        with session_scope(client.app.state.engine) as db:
            row = db.get(Story, story["id"])
            row.status = StoryStatus.DONE
            db.add(row)
        assert client.delete(f"/api/v1/repos/{extra['id']}").status_code == 204


def _strip_to_legacy_schema():
    """Rewrite the DB as the pre-backfill schema: no primary_repo_id, no local_path."""
    eng = legacy_schema.engine()
    sqlite = eng.dialect.name == "sqlite"
    if not sqlite:
        eng.dispose()
        legacy_schema.drop_columns("projects", ["primary_repo_id"])
    else:
        # SQLite cannot DROP COLUMN a foreign-key column: rebuild the table
        try:
            with eng.connect() as conn:
                conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
                sql = conn.exec_driver_sql(
                    "SELECT sql FROM sqlite_master WHERE name='projects'"
                ).scalar()
                indexes = [
                    r[0]
                    for r in conn.exec_driver_sql(
                        "SELECT sql FROM sqlite_master WHERE type='index' "
                        "AND tbl_name='projects' AND sql IS NOT NULL"
                    )
                ]
                sql = re.sub(r"\n?\s*primary_repo_id [^,\n]*,", "", sql)
                sql = re.sub(
                    r",\s*FOREIGN KEY\(primary_repo_id\) REFERENCES repos \(id\)", "", sql
                )
                assert "primary_repo_id" not in sql
                cols = [
                    c[1]
                    for c in conn.exec_driver_sql("PRAGMA table_info(projects)")
                    if c[1] != "primary_repo_id"
                ]
                col_list = ", ".join(cols)
                conn.exec_driver_sql(
                    sql.replace("CREATE TABLE projects", "CREATE TABLE projects_legacy", 1)
                )
                conn.exec_driver_sql(
                    f"INSERT INTO projects_legacy ({col_list}) SELECT {col_list} FROM projects"
                )
                conn.exec_driver_sql("DROP TABLE projects")
                conn.exec_driver_sql("ALTER TABLE projects_legacy RENAME TO projects")
                for ddl in indexes:
                    conn.exec_driver_sql(ddl)
                conn.commit()
        finally:
            eng.dispose()
    legacy_schema.drop_columns("repos", ["local_path"])
    assert "primary_repo_id" not in legacy_schema.columns("projects")
    assert "local_path" not in legacy_schema.columns("repos")


def test_legacy_db_without_new_columns_boots_and_backfills(tmp_path, monkeypatch):
    plain = tmp_path / "notgit"
    plain.mkdir()
    with _boot(tmp_path, monkeypatch) as client:
        ids, roots, bare = _make_projects(client, tmp_path)
        ids["plain"] = client.post(
            "/api/v1/projects", json={"name": "plain", "root": str(plain)}
        ).json()["id"]
        roots["plain"] = str(plain)
        keep = client.post(
            "/api/v1/repos",
            json={
                "name": "keep",
                "clone_url": "https://example.com/k.git",
                "default_branch": "dev",
            },
        ).json()
    _strip_to_legacy_schema()

    with _boot(tmp_path, monkeypatch) as client:
        repos1, prim1 = _repos(client)
    assert "primary_repo_id" in legacy_schema.columns("projects")
    assert "local_path" in legacy_schema.columns("repos")

    assert set(prim1) == set(ids.values())
    assert all(prim1.values())
    assert len(set(prim1.values())) == len(ids)
    assert len(repos1) == len(ids) + 1
    kept = repos1[keep["id"]]
    assert (kept.name, kept.clone_url, kept.default_branch) == (
        "keep", "https://example.com/k.git", "dev",
    )
    assert kept.local_path is None
    assert kept.id not in prim1.values()
    plain_repo = repos1[prim1[ids["plain"]]]
    assert plain_repo.clone_url == ""
    assert plain_repo.local_path == roots["plain"]
    assert repos1[prim1[ids["origin"]]].clone_url == str(bare)

    with _boot(tmp_path, monkeypatch) as client:
        repos2, prim2 = _repos(client)
    assert prim2 == prim1
    assert repos2 == repos1
