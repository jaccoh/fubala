"""Live C: landed_sha, the live sweep (live_at, live_check) and my_work kind not_live."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta

import pytest
from sqlmodel import Session, SQLModel, create_engine
from test_auth import Api, _enable, _mint
from test_live import FakeReader, _dep

from app import live
from app.main import create_app
from app.models import Build, Project, Repo, Story, StoryEvent, StoryStatus, utcnow
from app.my_work import build_my_work


def _git(path, *args) -> str:
    out = subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    )
    return out.stdout.strip()


def _commit(path, name) -> str:
    (path / name).write_text(name)
    _git(path, "add", name)
    _git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", name)
    return _git(path, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def _reset():
    yield
    live.set_reader_factory(None)


@pytest.fixture
def world(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    old = _commit(tmp_path, "a")
    new = _commit(tmp_path, "b")
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        primary = Repo(name="app", clone_url="x", local_path=str(tmp_path))
        extra = Repo(name="lib", clone_url="y")
        s.add(primary)
        s.add(extra)
        s.commit()
        p = Project(
            name="p",
            root=str(tmp_path),
            coordinator="X",
            live_namespaces=json.dumps(["ns"]),
            primary_repo_id=primary.id,
            extra_repo_ids=json.dumps([extra.id]),
        )
        s.add(p)
        s.commit()
        s.refresh(p)
        s.add(
            Build(
                project_id=p.id, repo="app", commit_sha=old, image="reg/app:T1", tag="T1",
                built_at=utcnow(),
            )
        )
        s.commit()
        yield s, p, old, new


def _story(s, p, sha, hours_ago, sid):
    story = Story(
        id=sid, title=f"t-{sid}", project_id=p.id, status=StoryStatus.DONE, landed_sha=sha
    )
    s.add(story)
    s.add(
        StoryEvent(
            story_id=sid,
            kind="status",
            data=json.dumps({"to": StoryStatus.DONE}),
            created_at=utcnow() - timedelta(hours=hours_ago),
        )
    )
    s.commit()
    return story


def _run(s, p, tag="T1", image=None):
    live.set_reader_factory(lambda: FakeReader({"ns": [_dep("d", image or f"reg/app:{tag}")]}))
    live.check_live(s, p)
    s.refresh(p)


def _items(s):
    return [i for i in build_my_work(s, "X", utcnow())["items"] if i["kind"] == "not_live"]


def test_unknown_extra_repo_shows_newest_build_of_another_project(world):
    s, p, old, new = world
    q = Project(name="q", root="/tmp/q", coordinator="X")
    s.add(q)
    s.commit()
    s.refresh(q)
    now = utcnow()
    s.add(Build(project_id=q.id, repo="lib", commit_sha=old, image="reg/lib:L0", tag="L0",
                built_at=now - timedelta(hours=2)))
    s.add(Build(project_id=q.id, repo="lib", commit_sha=new, image="reg/lib:L1", tag="L1",
                built_at=now))
    s.commit()
    items = {i["repo"]: i for i in _items(s)}
    assert items["lib"]["newest_build"]["tag"] == "L1"


def test_older_running_commit_lists_past_grace_only(world):
    s, p, old, new = world
    _story(s, p, new, 30, "late")
    _story(s, p, new, 1, "fresh")
    _run(s, p)
    items = {i["repo"]: i for i in _items(s)}
    assert [x["id"] for x in items["app"]["stories"]] == ["late"]
    since = datetime.fromisoformat(items["app"]["stories"][0]["since"])
    assert timedelta(hours=29) < utcnow() - since < timedelta(hours=31)
    assert items["app"]["unknown"] is False
    assert items["app"]["newest_build"]["tag"] == "T1"
    assert items["app"]["running_image"] == "reg/app:T1"
    assert s.get(Story, "late").live_at is None


def test_running_commit_marks_live_and_clears_item(world):
    s, p, old, new = world
    _story(s, p, old, 30, "same")
    _story(s, p, new, 30, "later")
    s.add(
        Build(project_id=p.id, repo="app", commit_sha=new, image="reg/app:T2", tag="T2",
              built_at=utcnow())
    )
    s.commit()
    _run(s, p, "T2")
    assert s.get(Story, "same").live_at is not None
    assert s.get(Story, "later").live_at is not None
    assert [i["repo"] for i in _items(s) if not i["unknown"]] == []


def test_repo_without_source_appears_once_unknown(world):
    s, p, old, new = world
    p.live_namespaces = None
    s.add(p)
    _story(s, p, new, 30, "late")
    s.commit()
    live.check_live(s, p)
    s.refresh(p)
    items = _items(s)
    assert sorted(i["repo"] for i in items) == ["app", "lib"]
    assert all(i["unknown"] for i in items)
    primary = next(i for i in items if i["repo"] == "app")
    assert primary["stories"] == [] and primary["unknown_count"] == 1
    assert primary["reason"] == "no live_namespaces"


def test_never_checked_project_is_unknown_per_repo(world):
    s, p, old, new = world
    assert sorted(i["repo"] for i in _items(s)) == ["app", "lib"]


def test_extra_repo_is_separate_item_and_projects_do_not_collapse(world):
    s, p, old, new = world
    other = Project(name="q", root="/tmp/q", coordinator="X")
    s.add(other)
    s.commit()
    _run(s, p)
    keys = {(i["project_id"], i["repo"]) for i in _items(s)}
    assert (p.id, "lib") in keys
    other_repo = Repo(name="solo", clone_url="z")
    s.add(other_repo)
    s.commit()
    other.primary_repo_id = other_repo.id
    s.add(other)
    s.commit()
    keys = {(i["project_id"], i["repo"]) for i in _items(s)}
    assert (other.id, "solo") in keys and (p.id, "lib") in keys


def test_missing_commit_in_clone_is_unknown_not_live_not_marked(world):
    s, p, old, new = world
    _story(s, p, new, 30, "late")
    s.add(
        Build(project_id=p.id, repo="app", commit_sha="c" * 40, image="reg/app:T9", tag="T9",
              built_at=utcnow())
    )
    s.commit()
    _run(s, p, "T9")
    state = json.loads(p.live_check)["repos"]["app"]
    assert state["status"] == "unknown"
    assert s.get(Story, "late").live_at is None


def test_live_grace_default_and_api_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "mark.db"))
    with Api(create_app()) as api:
        token = _mint(api.local)
        _enable(api.local)
        h = {"Authorization": f"Bearer {token}"}
        res = api.local.post(
            "/api/v1/projects", json={"name": "z", "root": str(tmp_path)}, headers=h
        )
        assert res.status_code in (200, 201), res.text
        assert res.json()["live_grace_h"] == 24
        pid = res.json()["id"]
        res = api.local.patch(f"/api/v1/projects/{pid}", json={"live_grace_h": 6}, headers=h)
        assert res.status_code == 200, res.text
        assert res.json()["live_grace_h"] == 6


@pytest.mark.usefixtures("stub_proof")
def test_forge_merged_path_stores_merge_commit_sha(world, tmp_path, monkeypatch):
    from app import forge, runner

    s, p, old, new = world
    token = tmp_path / "tok"
    token.write_text("t")
    p.pr_api_base, p.pr_repo, p.pr_token_file = "http://g", "o/r", str(token)
    story = Story(
        id="gl", title="t", project_id=p.id, status=StoryStatus.HUMAN_REVIEW, pr_index=3,
        error="land failed: x",
    )
    s.add(p)
    s.add(story)
    s.commit()

    class Fake:
        def get_pull(self, *a, **k):
            return {"merged": True, "merge_commit_sha": new}

    monkeypatch.setattr(forge, "forge_for", lambda project: Fake())
    runner._watch_one_gate_landing(s, story)
    s.refresh(story)
    assert story.status == StoryStatus.DONE
    assert story.landed_sha == new
