"""Live tracking: landed_sha, tags resolved by the forge, rollback, ask states, backfill."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine, select
from test_live import FakeReader, _dep
from test_live_mark import _commit, _git

from app import finish, live, live_backfill, pr, train
from app import mcp_tools as mcp
from app.forge import forge_for
from app.models import (
    Build,
    Epic,
    EpicProject,
    Project,
    Repo,
    Story,
    StoryEvent,
    StoryKind,
    StoryStatus,
    TrainBatch,
    utcnow,
)
from app.my_work import AskStates, build_my_work, unfinished_owner_ask
from app.pr import TransientPullRequestError


@pytest.fixture(autouse=True)
def _reset():
    yield
    live.set_reader_factory(None)


class FakeForge:
    """workflow_run of a {run id: run | None | exception} table."""

    def __init__(self):
        self.runs: dict[int, object] = {}
        self.calls: list[int] = []
        self.pulls: dict[int, object] = {}
        self.pull_calls: list[int] = []

    def get_pull(self, base_url, repo, token, index, timeout):
        self.pull_calls.append(index)
        pull = self.pulls[index]
        if isinstance(pull, Exception):
            raise pull
        return pull

    def workflow_run(self, base_url, repo, token, run_id, timeout):
        self.calls.append(run_id)
        run = self.runs.get(run_id)
        if isinstance(run, Exception):
            raise run
        return run

    def push_env(self, api_base, token):
        return None


def _run_info(sha, event="push", at="2030-01-02T23:00:00Z"):
    return {"head_sha": sha, "event": event, "started_at": at}


class World:
    def __init__(self, tmp_path, monkeypatch, engine):
        self.engine = engine
        self.origin = tmp_path / "origin.git"
        self.work = tmp_path / "work"
        self.work.mkdir()
        _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(self.origin))
        _git(self.work, "init", "-q", "-b", "main")
        _git(self.work, "remote", "add", "origin", str(self.origin))
        _git(self.work, "config", "user.name", "t")
        _git(self.work, "config", "user.email", "t@t")
        self.old = _commit(self.work, "a")
        _git(self.work, "push", "-q", "origin", "main")
        token = tmp_path / "token"
        token.write_text("tok\n")
        self.forge = FakeForge()
        monkeypatch.setattr(live, "forge_for", lambda project: self.forge)
        with Session(engine) as db:
            repo = Repo(name="app", clone_url=str(self.origin), local_path=str(self.work))
            db.add(repo)
            db.commit()
            project = Project(
                id="p1",
                name="p",
                root=str(self.work),
                coordinator="X",
                delivery="push",
                live_namespaces=json.dumps(["ns"]),
                primary_repo_id=repo.id,
                pr_api_base="http://forge.invalid",
                pr_repo="o/app",
                pr_base_branch="main",
                pr_token_file=str(token),
            )
            db.add(project)
            db.commit()

    def land_by_train(self, db, sid="s1") -> str:
        """A member of a merged batch PR, landed through train._land_batch."""
        _git(self.work, "checkout", "-q", "-b", f"fubala/{sid}")
        sha = _commit(self.work, sid)
        _git(self.work, "push", "-q", "origin", f"fubala/{sid}", f"{sha}:refs/heads/main")
        _git(self.work, "checkout", "-q", "main")
        _git(self.work, "merge", "-q", "--ff-only", sha)
        batch = TrainBatch(id=f"b-{sid}", project_id="p1", story_ids=json.dumps([sid]),
                           base_sha=self.old)
        db.add(batch)
        db.add(Story(id=sid, title=sid, project_id="p1", status=StoryStatus.LANDING,
                     train_batch_id=batch.id, approved_sha=sha, pushed_sha=sha,
                     asked_by="owner"))
        db.commit()
        train._land_batch(db, db.get(Project, "p1"), batch)
        return sha

    def run(self, db, tag):
        live.set_reader_factory(lambda: FakeReader({"ns": [_dep("d", f"reg/app:{tag}")]}))
        project = db.get(Project, "p1")
        live.check_live(db, project)
        db.refresh(project)
        return json.loads(project.live_check)["repos"]["app"]

    def report(self, db, sha, tag):
        db.add(Build(project_id="p1", repo="app", commit_sha=sha, image=f"reg/app:{tag}",
                     tag=tag, built_at=utcnow()))
        db.commit()


@pytest.fixture
def world(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    SQLModel.metadata.create_all(engine)
    return World(tmp_path, monkeypatch, engine)


def _marks(db, sid="s1"):
    story = db.get(Story, sid)
    db.refresh(story)
    return story.live_at is not None, story.live_version


@pytest.mark.parametrize("reported", [True, False])
def test_train_landed_story_goes_live_rolls_back_and_forward(world, reported):
    old_tag, new_tag, next_tag = "20300103-1", "20300103-2", "20300103-3"
    with Session(world.engine) as db:
        sha = world.land_by_train(db)
        assert db.get(Story, "s1").status == StoryStatus.DONE
        assert db.get(Story, "s1").landed_sha == sha
        later = _commit(world.work, "c")
        _git(world.work, "push", "-q", "origin", "main")
        if reported:
            for commit, tag in ((world.old, old_tag), (sha, new_tag), (later, next_tag)):
                world.report(db, commit, tag)
        else:
            world.forge.runs = {
                1: _run_info(world.old), 2: _run_info(sha), 3: _run_info(later)
            }
        world.run(db, old_tag)
        assert _marks(db) == (False, None)
        world.run(db, new_tag)
        assert _marks(db) == (True, new_tag)
        world.run(db, next_tag)
        assert _marks(db) == (True, new_tag)  # kept: still contained
        calls = len(world.forge.calls)
        world.run(db, old_tag)
        assert _marks(db) == (False, None)
        assert len(world.forge.calls) == calls
        world.run(db, new_tag)
        assert _marks(db) == (True, new_tag)
        cleared = [
            json.loads(e.data) for e in db.exec(select(StoryEvent)).all()
            if "live_cleared" in e.data
        ]
        assert [c["live_version"] for c in cleared] == [new_tag]
        assert world.forge.calls == ([] if reported else [1, 2, 3])


@pytest.mark.parametrize(
    "run",
    [
        None,
        {"head_sha": "SHA", "event": "pull_request", "started_at": "2030-01-03T01:00:00Z"},
        {"head_sha": "SHA", "event": "push", "started_at": "2030-01-01T23:00:00Z"},
        {"head_sha": "abc123", "event": "push", "started_at": "2030-01-03T01:00:00Z"},
    ],
)
def test_unusable_run_makes_no_build_row(world, run):
    with Session(world.engine) as db:
        if run and run["head_sha"] == "SHA":
            run = {**run, "head_sha": world.old}
        world.forge.runs = {7: run}
        assert world.run(db, "20300103-7")["status"] == "unknown"
        assert db.exec(select(Build)).all() == []


# Run 7507 of ems, the land job: a pull_request run whose head_sha is the PR head.
# Full shas come from the fixture repo; the start time on 2026-12-26 is chosen.
_TAG_7507 = "20261226-7507"


def _run_7507(head, path="test.yaml@refs/pull/1350/head"):
    return pr.run_facts({"event": "pull_request", "path": path, "head_sha": head,
                         "started_at": "2026-12-26T10:00:00Z"})


def test_landing_run_of_a_merged_pr_gives_the_merge_commit(world):
    with Session(world.engine) as db:
        head = world.land_by_train(db)
        merge = _commit(world.work, "merge")
        _git(world.work, "push", "-q", "origin", "main")
        world.forge.runs = {7507: _run_7507(head)}
        world.forge.pulls = {1350: {"merged": True, "merge_commit_sha": merge}}
        assert world.run(db, _TAG_7507)["status"] == "ok"
        assert [b.commit_sha for b in db.exec(select(Build)).all()] == [merge]
        assert _marks(db) == (True, _TAG_7507)


@pytest.mark.parametrize(
    "path, pull, pull_calls",
    [
        ("test.yaml@refs/pull/1350/head", {"merged": False, "merge_commit_sha": "SHA"}, [1350]),
        ("test.yaml@refs/pull/1350/head", 404, [1350]),
        ("test.yaml@refs/heads/main", None, []),
    ],
)
def test_landing_run_without_a_merged_pr_makes_no_build_row(world, path, pull, pull_calls):
    with Session(world.engine) as db:
        if pull == 404:
            pull = pr.PullRequestError("not found")
            pull.http_status = 404
        elif pull:
            pull = {**pull, "merge_commit_sha": world.old}
        world.forge.runs = {7507: _run_7507(world.old, path)}
        world.forge.pulls = {1350: pull}
        state = world.run(db, _TAG_7507)
        assert state["status"] == "unknown"
        assert "forge lookup failed" not in state["reason"]
        assert db.exec(select(Build)).all() == []
        assert world.forge.pull_calls == pull_calls


@pytest.mark.parametrize("state", ["shadow", "off"])
def test_api_shows_a_deployed_shadow_or_off_ask_as_such(client, state):
    with Session(client.app.state.engine) as db:
        db.add(Project(id="pa", name="pa", root="/tmp/pa", coordinator="X"))
        db.add(Story(id="s", title="s", project_id="pa", status=StoryStatus.DONE,
                     asked_by="owner", live_at=utcnow(), live_when_state=state))
        db.commit()
    assert client.get("/api/v1/stories/s").json()["live_state"] == state
    view = client.get("/api/v1/my_work", params={"as": "owner"}).json()
    assert _states(view["your_asks"]) == {"s": state}
    assert view["finished_asks"] == []


def test_timeout_missing_commit_and_unread_cluster_change_no_mark(world):
    with Session(world.engine) as db:
        sha = world.land_by_train(db)
        world.report(db, sha, "20300103-1")
        world.run(db, "20300103-1")
        world.forge.runs = {9: TransientPullRequestError("timed out")}
        state = world.run(db, "20300103-9")
        assert state["status"] == "unknown" and "20300103-9" in state["reason"]
        world.report(db, "0" * 40, "20300103-4")
        state = world.run(db, "20300103-4")
        assert state["status"] == "unknown" and "20300103-4" in state["reason"]
        live.set_reader_factory(lambda: FakeReader({"ns": RuntimeError("boom")}))
        live.check_live(db, db.get(Project, "p1"))
        assert _marks(db) == (True, "20300103-1")


def test_unresolvable_landed_sha_does_not_block_other_stories(world):
    with Session(world.engine) as db:
        sha = world.land_by_train(db)
        db.add(Story(id="gone", title="g", project_id="p1", status=StoryStatus.DONE,
                     landed_sha="f" * 40, live_at=utcnow(), live_version="v0"))
        db.commit()
        world.report(db, sha, "20300103-1")
        assert world.run(db, "20300103-1")["status"] == "ok"
        assert _marks(db) == (True, "20300103-1")
        assert _marks(db, "gone") == (True, "v0")


def test_set_final_leaves_a_target_branch_story_without_landed_sha(world):
    with Session(world.engine) as db:
        db.add(Epic(id="e", title="e", target_branch="proto/x"))
        for sid, epic in (("main", None), ("proto", "e")):
            db.add(Story(id=sid, title=sid, project_id="p1", epic_id=epic))
        db.commit()
        proof = finish.Proof(True, sha=world.old, branch="main")
        for sid, expected in (("main", world.old), ("proto", None)):
            story = db.get(Story, sid)
            assert finish.set_final(db, story, StoryStatus.DONE, proof=proof)
            assert story.landed_sha == expected


def _view(db, name="owner", days=0):
    return build_my_work(db, name, utcnow() + timedelta(days=days))


def _states(rows):
    return {r["id"]: r["state"] for r in rows}


def test_shadow_ask_and_mcp_text(world):
    with Session(world.engine) as db:
        sha = world.land_by_train(db)
        world.report(db, sha, "20300103-1")
        world.run(db, "20300103-1")
        story = db.get(Story, "s1")
        story.live_when_state, story.live_when = "shadow", "enforce"
        story.live_when_since = utcnow()
        story.live_when_by = utcnow().date() - timedelta(days=1)
        db.commit()
        view = _view(db)
        since = utcnow().date().isoformat()
        assert view["your_asks"][0]["state_detail"] == (
            f"in production, still in shadow since {since}"
        )
        assert view["finished_asks"] == []
        assert f"still in shadow since {since}" in mcp._render_my_work(view)
        kinds = {i["kind"]: i for i in _view(db, "X")["items"]}
        assert kinds["live_decision"]["overdue"] is True
        story.live_when_state = "live"
        db.commit()
        assert _states(_view(db)["finished_asks"]) == {"s1": "live"}


def test_states_of_epic_info_prep_and_superseded_asks(world):
    with Session(world.engine) as db:
        old = utcnow() - timedelta(days=30)
        db.add(Epic(id="e", title="e", status="done", asked_by="owner", fulfilled_at=old))
        db.add(EpicProject(epic_id="e", project_id="p1"))

        def add(sid, **kw):
            values = {"project_id": "p1", "status": StoryStatus.DONE, **kw}
            db.add(Story(id=sid, title=sid, **values))

        add("c1", epic_id="e", live_at=utcnow())
        add("c2", epic_id="e")
        add("doc", epic_id="e", kind=StoryKind.INFO)
        add("info", kind=StoryKind.INFO, asked_by="owner", fulfilled_at=old)
        add("prep", kind=StoryKind.PREP, asked_by="owner")
        add("child", depends_on=json.dumps(["prep"]), status=StoryStatus.BACKLOG)
        add("sup", status=StoryStatus.SUPERSEDED, asked_by="owner")
        db.add(StoryEvent(story_id="sup", kind="status", data=json.dumps(
            {"to": "superseded", "superseded_by": "c1"})))
        db.commit()
        view = _view(db)
        assert _states(view["your_asks"]) == {"e": "merged", "info": "merged", "prep": "building"}
        assert _states(view["finished_asks"]) == {"sup": "live"}
        assert unfinished_owner_ask(db, db.get(Epic, "e")) == "merged"
        assert unfinished_owner_ask(db, db.get(Story, "info")) == "merged"
        db.get(Story, "c2").live_at = utcnow()
        db.commit()
        assert _states(_view(db)["finished_asks"]) == {"sup": "live", "e": "live"}
        db.get(Story, "c2").live_at = None
        db.commit()
        assert "e" in _states(_view(db)["your_asks"])


def test_code_ask_without_namespaces_says_why(world):
    with Session(world.engine) as db:
        db.get(Project, "p1").live_namespaces = None
        db.add(Story(id="s", title="s", project_id="p1", status=StoryStatus.DONE,
                     asked_by="owner"))
        db.commit()
        row = _view(db)["your_asks"][0]
        assert (row["state"], row["state_detail"]) == ("merged", "no live_namespaces")
        assert unfinished_owner_ask(db, db.get(Story, "s")) == "merged"


@pytest.mark.parametrize("kind", [StoryKind.CODE, StoryKind.TASK])
def test_idle_owner_ask_is_overdue_after_seven_days(world, kind):
    with Session(world.engine) as db:
        db.add(Story(id="s", title="s", project_id="p1", asked_by="owner", kind=kind,
                     status=StoryStatus.WAITING))
        db.commit()
        for days, overdue in ((6, False), (8, True)):
            items = _view(db, "X", days)["items"]
            late = [i for i in items if i["kind"] == "stale_ask" and i.get("overdue")]
            assert bool(late) is overdue
        assert "for 8 days" in late[0]["action"]


def test_api_live_when_and_drop_ask(client):
    with Session(client.app.state.engine) as db:
        db.add(Project(id="pa", name="pa", root="/tmp/pa", coordinator="X"))
        db.commit()
    sid = client.post(
        "/api/v1/stories", json={"title": "t", "project_id": "pa", "asked_by": "owner"}
    ).json()["id"]
    url = f"/api/v1/stories/{sid}"
    body = {"state": "shadow", "reason": "r", "by": "X"}
    assert client.post(f"{url}/live_when", json=body).status_code == 422
    body |= {"live_when": "enforce", "by_date": "2030-01-01"}
    assert client.post(f"{url}/live_when", json={**body, "by": "Y"}).status_code == 403
    first = client.post(f"{url}/live_when", json=body).json()
    assert first["live_when_state"] == "shadow" and first["live_when_since"]
    again = client.post(f"{url}/live_when", json=body).json()
    assert again["live_when_since"] == first["live_when_since"]
    for reason in ("", "  "):
        res = client.post(f"{url}/drop_ask", json={"reason": reason, "by": "X"})
        assert res.status_code == 400
    assert client.post(f"{url}/drop_ask", json={"reason": "r", "by": "Y"}).status_code == 403
    res = client.post(f"{url}/drop_ask", json={"reason": "not worth it", "by": "owner"})
    assert res.status_code == 200, res.text
    view = client.get("/api/v1/my_work", params={"as": "owner"}).json()
    assert view["your_asks"] == []
    assert view["finished_asks"][0]["state_detail"] == "not worth it"


def test_mcp_drop_ask_takes_exactly_one_target():
    assert "exactly one" in asyncio.run(mcp.drop_ask("r", "X"))
    assert "exactly one" in asyncio.run(mcp.drop_ask("r", "X", story_id="a", epic_id="b"))


def test_backfill_dry_run_writes_nothing_and_apply_is_idempotent(world, capsys):
    with Session(world.engine) as db:
        sha = world.land_by_train(db)
        story = db.get(Story, "s1")
        story.landed_sha = story.merged_sha = None
        story.base_ref = world.old
        db.add(Story(id="nobase", title="n", project_id="p1", status=StoryStatus.DONE,
                     pushed_sha=sha))
        db.add(Story(id="inbase", title="i", project_id="p1", status=StoryStatus.DONE,
                     pushed_sha=world.old, base_ref=world.old))
        db.commit()
    world.forge.runs = {2: _run_info(sha)}
    live.set_reader_factory(lambda: FakeReader({"ns": [_dep("d", "reg/app:20300103-2")]}))

    def snapshot():
        with Session(world.engine) as db:
            stories = [
                (s.id, s.landed_sha, s.live_at, s.live_version, s.updated_at)
                for s in db.exec(select(Story).order_by(Story.id)).all()
            ]
            builds = [b.tag for b in db.exec(select(Build)).all()]
            events = len(db.exec(select(StoryEvent)).all())
            return stories, builds, events, db.get(Project, "p1").live_check

    before = snapshot()
    live_backfill.backfill(world.engine, apply=False)
    assert snapshot() == before
    out = capsys.readouterr().out
    assert "p: live 1, shadow 0, off 0, not_live 0, unknown 2" in out
    assert "app: live_check ok" in out
    live_backfill.backfill(world.engine, apply=True)
    after = snapshot()
    marks = {row[0]: row[1:4] for row in after[0]}
    assert marks["s1"][0] == sha and marks["s1"][2] == "20300103-2"
    assert marks["nobase"] == marks["inbase"] == (None, None, None)
    assert [row[4] for row in after[0]] == [row[4] for row in before[0]]
    assert after[1] == ["20300103-2"] and after[2:] == before[2:]
    live_backfill.backfill(world.engine, apply=True)
    assert snapshot() == after


def test_gitea_forge_has_workflow_run():
    assert callable(forge_for(Project(name="g", root="/tmp/g")).workflow_run)


def test_ask_states_reads_superseded_status_events_once(world):
    with Session(world.engine) as db:
        db.add(Story(id="nxt-story", title="n", project_id="p1", status=StoryStatus.DONE,
                     live_at=utcnow()))
        db.add(Story(id="sup-story", title="s", project_id="p1",
                     status=StoryStatus.SUPERSEDED, asked_by="owner"))
        db.add(StoryEvent(story_id="sup-story", kind="status", data=json.dumps(
            {"to": "superseded", "superseded_by": "nxt-story"})))
        db.commit()
        stories = list(db.exec(select(Story)).all())
        ask = next(s for s in stories if s.id == "sup-story")
        reads = []

        def record(conn, cursor, statement, parameters, context, executemany):
            if "FROM story_events" in statement and "sup-story" in parameters:
                reads.append(statement)

        event.listen(world.engine, "before_cursor_execute", record)
        try:
            states = AskStates(db, stories, [ask])
        finally:
            event.remove(world.engine, "before_cursor_execute", record)
        assert len(reads) == 1
        assert states.of(ask).state == "live"


@pytest.mark.parametrize(
    ("case", "counts"),
    [
        ("new_proof_old_running", "live 0, shadow 0, off 0, not_live 1, unknown 0"),
        ("rolled_back", "live 0, shadow 0, off 0, not_live 1, unknown 0"),
        ("new_proof_shadow", "live 0, shadow 1, off 0, not_live 0, unknown 0"),
    ],
)
def test_backfill_dry_run_counts(world, capsys, case, counts):
    old_tag, new_tag = "20300103-1", "20300103-2"
    with Session(world.engine) as db:
        sha = world.land_by_train(db)
        if case == "rolled_back":
            world.report(db, world.old, old_tag)
            world.report(db, sha, new_tag)
            world.run(db, new_tag)
            assert _marks(db) == (True, new_tag)
        else:
            story = db.get(Story, "s1")
            story.landed_sha = story.merged_sha = None
            story.base_ref = world.old
            if case == "new_proof_shadow":
                story.live_when_state = "shadow"
            db.commit()
    world.forge.runs = {1: _run_info(world.old), 2: _run_info(sha)}
    running = new_tag if case == "new_proof_shadow" else old_tag
    live.set_reader_factory(lambda: FakeReader({"ns": [_dep("d", f"reg/app:{running}")]}))

    def snapshot():
        with Session(world.engine) as db:
            rows = [
                [row.model_dump() for row in db.exec(select(model).order_by(model.id)).all()]
                for model in (Story, Build, StoryEvent)
            ]
            return rows, db.get(Project, "p1").live_check

    before = snapshot()
    live_backfill.backfill(world.engine, apply=False)
    assert snapshot() == before
    out = capsys.readouterr().out
    assert f"p: {counts}" in out
    assert "app: live_check ok" in out
