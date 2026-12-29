"""Review cadence: review_every setting, the landed-commit counter, the status route."""

from __future__ import annotations

import json
import subprocess
from datetime import timedelta

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app import review_cadence
from app.main import _backfill_review_baselines
from app.models import Project, Repo, ReviewCycle, Story, TrainBatch, utcnow
from app.routers import projects as projects_router


def git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(path, name):
    (path / name).write_text(name)
    git(path, "add", name)
    git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", name)
    return git(path, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "work"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    commit(path, "a")
    return path


def set_origin(path, ref="main"):
    git(path, "update-ref", "refs/remotes/origin/main", ref)


def make_project(engine, path, baseline=None, every=15):
    with Session(engine) as db:
        r = Repo(name=f"r-{path.name}", clone_url="", local_path=str(path))
        db.add(r)
        db.flush()
        p = Project(
            name="p",
            root=str(path),
            primary_repo_id=r.id,
            review_baseline_sha=baseline,
            review_every=every,
        )
        db.add(p)
        db.commit()
        return p.id


def count(engine, pid):
    with Session(engine) as db:
        return review_cadence.count_since(db.get(Project, pid), db)


def test_first_parent_count_ignores_merged_commits(client, repo):
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "s1")
    commit(repo, "s2")
    git(repo, "checkout", "-q", "main")
    commit(repo, "m1")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
        "merge", "--no-ff", "-qm", "merge", "side")
    set_origin(repo)
    assert int(git(repo, "rev-list", "--count", f"{base}..main")) == 4
    res = count(client.app.state.engine, make_project(client.app.state.engine, repo, base))
    assert res["status"] == "ok"
    assert res["commits_since"] == 2  # m1 + the merge


def test_count_starts_from_last_done_cycle(client, repo):
    engine = client.app.state.engine
    base = git(repo, "rev-parse", "HEAD")
    mid = commit(repo, "b")
    commit(repo, "c")
    set_origin(repo)
    pid = make_project(engine, repo, base)
    with Session(engine) as db:
        db.add(ReviewCycle(project_id=pid, from_sha=base, to_sha=mid, status="done",
                           completed_at=utcnow()))
        db.commit()
    res = count(engine, pid)
    assert res["commits_since"] == 1
    assert res["baseline_sha"] == mid


def test_force_pushed_baseline_counts_from_merge_base(client, repo):
    engine = client.app.state.engine
    root = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "-b", "old")
    old = commit(repo, "old1")
    git(repo, "checkout", "-q", "main")
    commit(repo, "n1")
    commit(repo, "n2")
    set_origin(repo)
    res = count(engine, make_project(engine, repo, old))
    assert res["status"] == "ok"
    assert res["commits_since"] == 2
    assert res["note"]
    assert root


def test_unavailable_never_raises(client, tmp_path, repo):
    engine = client.app.state.engine
    missing = tmp_path / "nope"
    pid = make_project(engine, missing, "abc")
    res = count(engine, pid)
    assert res["status"] == "unavailable"
    # repo exists but has no origin ref
    pid2 = make_project(engine, repo, git(repo, "rev-parse", "HEAD"))
    assert count(engine, pid2)["status"] == "unavailable"
    with Session(engine) as db:
        assert db.exec(select(ReviewCycle)).all() == []


def _agent(monkeypatch):
    monkeypatch.setattr(projects_router, "caller_role", lambda request: "agent")


def test_agent_may_only_lower(client, repo, monkeypatch):
    pid = make_project(client.app.state.engine, repo, "abc")
    _agent(monkeypatch)
    url = f"/api/v1/projects/{pid}"
    ok = client.patch(url, json={"review_every": 5})
    assert ok.status_code == 200 and ok.json()["review_every"] == 5
    for value in (0, 20):
        res = client.patch(url, json={"review_every": value})
        assert res.status_code == 403
        assert res.json()["detail"].startswith("human-only action review_every")


def test_human_may_set_zero_and_raise(client, repo):
    pid = make_project(client.app.state.engine, repo, "abc")
    url = f"/api/v1/projects/{pid}"
    assert client.patch(url, json={"review_every": 0}).json()["review_every"] == 0
    assert client.patch(url, json={"review_every": 20}).json()["review_every"] == 20
    assert client.patch(url, json={"review_every": -1}).status_code == 422


def test_enabling_stamps_null_baseline(client, repo):
    set_origin(repo)
    pid = make_project(client.app.state.engine, repo, None, every=0)
    res = client.patch(f"/api/v1/projects/{pid}", json={"review_every": 10})
    assert res.status_code == 200
    with Session(client.app.state.engine) as db:
        assert db.get(Project, pid).review_baseline_sha == git(repo, "rev-parse", "HEAD")


def test_backfill_stamps_head_without_cycle(client, repo):
    engine = client.app.state.engine
    set_origin(repo)
    pid = make_project(engine, repo, None)
    _backfill_review_baselines(engine)
    _backfill_review_baselines(engine)
    with Session(engine) as db:
        p = db.get(Project, pid)
        assert p.review_baseline_sha == git(repo, "rev-parse", "HEAD")
        assert p.review_every == 15
        assert db.exec(select(ReviewCycle)).all() == []


def test_second_open_cycle_is_refused(client, repo):
    engine = client.app.state.engine
    pid = make_project(engine, repo, "abc")
    with Session(engine) as db:
        db.add(ReviewCycle(project_id=pid, from_sha="a", to_sha="b"))
        db.commit()
        db.add(ReviewCycle(project_id=pid, from_sha="b", to_sha="c"))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
        db.add(ReviewCycle(project_id=pid, from_sha="b", to_sha="c", status="done"))
        db.commit()


def test_status_route(client, repo):
    engine = client.app.state.engine
    base = git(repo, "rev-parse", "HEAD")
    commit(repo, "b")
    set_origin(repo)
    pid = make_project(engine, repo, base, every=15)
    body = client.get(f"/api/v1/projects/{pid}/review-status").json()
    assert body["status"] == "ok"
    assert body["review_every"] == 15
    assert body["commits_since"] == 1
    assert body["next_trigger_in"] == 14
    assert body["baseline_sha"] == base
    assert body["last_cycle"] is None and body["open_cycle"] is None
    assert "note" in body
    client.patch(f"/api/v1/projects/{pid}", json={"review_every": 0})
    off = client.get(f"/api/v1/projects/{pid}/review-status").json()
    assert off["status"] == "off" and off["next_trigger_in"] is None
    assert client.get("/api/v1/projects/nope/review-status").status_code == 404


def test_cycles_route_lists_newest_first(client, repo):
    engine = client.app.state.engine
    pid = make_project(engine, repo, "abc")
    now = utcnow()
    with Session(engine) as db:
        db.add(ReviewCycle(project_id=pid, from_sha="a", to_sha="b", status="done",
                           opened_at=now - timedelta(days=2), completed_at=now))
        db.add(ReviewCycle(project_id=pid, from_sha="c", to_sha="d", opened_at=now))
        db.add(ReviewCycle(project_id=pid, from_sha="b", to_sha="c", status="done",
                           opened_at=now - timedelta(days=1), completed_at=now))
        db.commit()
    body = client.get(f"/api/v1/projects/{pid}/review-cycles").json()
    assert [c["to_sha"] for c in body] == ["d", "c", "b"]
    assert body[0]["status"] == "open" and body[0]["completed_at"] is None
    assert body[1]["completed_at"] is not None
    assert client.get("/api/v1/projects/nope/review-cycles").status_code == 404


def merge(path, branch, title, number):
    """Merge a one-commit branch into main with the subject Gitea writes."""
    git(path, "checkout", "-q", "-b", branch)
    commit(path, f"f{number}")
    git(path, "checkout", "-q", "main")
    git(
        path, "-c", "user.name=t", "-c", "user.email=t@t", "merge", "-q", "--no-ff",
        "-m", f"Merge pull request '{title}' (#{number}) from {branch} into main", branch,
    )


def add_story(engine, pid, title, depends=()):
    with Session(engine) as db:
        s = Story(title=title, project_id=pid, depends_on=json.dumps(list(depends)))
        db.add(s)
        db.commit()
        return s.id


def done_cycle(engine, repo):
    """A project with a done cycle ending at HEAD; (project id, review story id)."""
    base = git(repo, "rev-parse", "HEAD")
    pid = make_project(engine, repo, base)
    review = add_story(engine, pid, "review")
    with Session(engine) as db:
        db.add(ReviewCycle(project_id=pid, from_sha=base, to_sha=base, status="done",
                           review_story_id=review, completed_at=utcnow()))
        db.commit()
    return pid, review


def test_review_status_lists_the_open_cycle_holders(client, repo):
    # race: the live runner's orphan pickup ran the forced `executing` story and failed it
    client.portal.call(client.app.state.story_runner.stop)
    engine = client.app.state.engine
    base = git(repo, "rev-parse", "HEAD")
    pid = make_project(engine, repo, base)
    assert client.get(f"/api/v1/projects/{pid}/review-status").json()["open_cycle_holders"] == []
    review = add_story(engine, pid, "review")
    fix = add_story(engine, pid, "fix", [review])
    with Session(engine) as db:
        for sid, st in ((review, "done"), (fix, "executing")):
            story = db.get(Story, sid)
            story.status = st
            db.add(story)
        db.add(ReviewCycle(project_id=pid, from_sha=base, to_sha=base, review_story_id=review))
        db.commit()
    body = client.get(f"/api/v1/projects/{pid}/review-status").json()
    assert [(h["id"], h["status"]) for h in body["open_cycle_holders"]] == [(fix, "executing")]


def test_review_child_merges_are_not_counted(client, repo):
    engine = client.app.state.engine
    pid, review = done_cycle(engine, repo)
    for i in range(12):
        child = add_story(engine, pid, f"fix {i}", [review])
        merge(repo, f"fubala/{child}", f"fix {i}", 100 + i)
    for i in range(2):
        merge(repo, f"fubala/{add_story(engine, pid, f'normal {i}')}", f"normal {i}", 200 + i)
    set_origin(repo)
    res = count(engine, pid)
    assert res["status"] == "ok"
    assert res["commits_since"] == 2
    assert res["review_commits_excluded"] == 12
    body = client.get(f"/api/v1/projects/{pid}/review-status").json()
    assert body["commits_since"] == 2
    assert body["review_commits_excluded"] == 12
    assert body["next_trigger_in"] == 13


@pytest.mark.parametrize(
    "review_members, normal_members, counted",
    [(2, 1, 1), (2, 0, 0), (0, 3, 3)],
)
def test_train_batch_counts_its_non_review_members(
    client, repo, review_members, normal_members, counted
):
    engine = client.app.state.engine
    pid, review = done_cycle(engine, repo)
    members = [add_story(engine, pid, f"fix {i}", [review]) for i in range(review_members)]
    members += [add_story(engine, pid, f"normal {i}") for i in range(normal_members)]
    with Session(engine) as db:
        batch = TrainBatch(project_id=pid, state="merged", story_ids=json.dumps(members))
        db.add(batch)
        db.commit()
        bid = batch.id
    merge(repo, f"train/{bid}", f"merge train {bid[:8]} ({len(members)} stories)", 7)
    set_origin(repo)
    res = count(engine, pid)
    assert res["commits_since"] == counted
    assert res["review_commits_excluded"] == review_members


def test_review_story_and_grandchild_merges_are_excluded(client, repo):
    engine = client.app.state.engine
    pid, review = done_cycle(engine, repo)
    child = add_story(engine, pid, "fix", [review])
    grandchild = add_story(engine, pid, "quality gate", [child])
    merge(repo, f"fubala/{review}", "review", 1)
    merge(repo, f"fubala/{grandchild}", "quality gate", 2)
    set_origin(repo)
    res = count(engine, pid)
    assert res["commits_since"] == 0
    assert res["review_commits_excluded"] == 2


def test_other_commits_count_one_each(client, repo):
    engine = client.app.state.engine
    pid, review = done_cycle(engine, repo)
    add_story(engine, pid, "fix", [review])
    commit(repo, "plain")
    git(repo, "checkout", "-q", "-b", "renovate/x")
    commit(repo, "r1")
    git(repo, "checkout", "-q", "main")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "merge", "-q", "--no-ff",
        "-m", "Merge branch 'renovate/x' into main", "renovate/x")
    merge(repo, "fubala/unknownstoryid", "unknown story", 3)
    merge(repo, "train/unknownbatchid", "merge train unknownb (2 stories)", 4)
    with Session(engine) as db:
        empty = TrainBatch(project_id=pid, state="merged")
        db.add(empty)
        db.commit()
        bid = empty.id
    merge(repo, f"train/{bid}", f"merge train {bid[:8]} (0 stories)", 5)
    set_origin(repo)
    res = count(engine, pid)
    assert res["commits_since"] == 5
    assert res["review_commits_excluded"] == 0


def commit_file(path, name, content, author="t"):
    (path / name).write_text(content)
    git(path, "add", name)
    git(path, "-c", f"user.name={author}", "-c", "user.email=t@t", "commit", "-qm", f"edit {name}")
    return git(path, "rev-parse", "HEAD")


DEPLOY = "spec:\n  containers:\n    - image: registry/app:{tag}\n      name: app\nreplicas: {n}\n"


def test_image_tag_only_commit_is_excluded(client, repo):
    engine = client.app.state.engine
    commit_file(repo, "deploy.yaml", DEPLOY.format(tag="1", n=1))
    commit_file(repo, "kustomization.yaml", "images:\n  - name: app\n    newTag: v1\n")
    pid, _review = done_cycle(engine, repo)
    commit_file(repo, "deploy.yaml", DEPLOY.format(tag="2", n=1))
    commit_file(repo, "kustomization.yaml", "images:\n  - name: app\n    newTag: v2\n")
    commit(repo, "work")
    set_origin(repo)
    res = count(engine, pid)
    assert res["status"] == "ok"
    assert res["commits_since"] == 1
    assert res["review_commits_excluded"] == 2
    body = client.get(f"/api/v1/projects/{pid}/review-status").json()
    assert body["commits_since"] == 1
    assert body["review_commits_excluded"] == 2


def test_renovate_merge_and_renovate_author_are_excluded(client, repo):
    engine = client.app.state.engine
    pid, _review = done_cycle(engine, repo)
    merge(repo, "renovate/lib-2.x", "Update lib to v2", 31)
    commit_file(repo, "deps.txt", "lib==3\n", author="Renovate Bot")
    commit(repo, "work")
    set_origin(repo)
    res = count(engine, pid)
    assert res["commits_since"] == 1
    assert res["review_commits_excluded"] == 2


def test_image_tag_plus_another_line_is_counted(client, repo):
    engine = client.app.state.engine
    commit_file(repo, "deploy.yaml", DEPLOY.format(tag="1", n=1))
    pid, review = done_cycle(engine, repo)
    sha = commit_file(repo, "deploy.yaml", DEPLOY.format(tag="2", n=3))
    assert review_cadence.noise_reason(str(repo), sha, "t t@t", "edit deploy.yaml") is None
    # review-tree merges are excluded as before
    merge(repo, f"fubala/{add_story(engine, pid, 'fix', [review])}", "fix", 41)
    set_origin(repo)
    res = count(engine, pid)
    assert res["commits_since"] == 1
    assert res["review_commits_excluded"] == 1


def test_noise_check_git_failure_counts_the_commit(client, repo, monkeypatch):
    engine = client.app.state.engine
    commit_file(repo, "deploy.yaml", DEPLOY.format(tag="1", n=1))
    pid, _review = done_cycle(engine, repo)
    sha = commit_file(repo, "deploy.yaml", DEPLOY.format(tag="2", n=1))
    set_origin(repo)
    assert review_cadence.noise_reason(str(repo), sha, "t t@t", "edit") == "image tag only"
    real = review_cadence.run_git
    monkeypatch.setattr(
        review_cadence, "run_git",
        lambda checkout, *args: (128, "") if args[0] == "diff" else real(checkout, *args),
    )
    res = count(engine, pid)
    assert res["commits_since"] == 1
    assert res["review_commits_excluded"] == 0


@pytest.mark.parametrize("is_review, counted, excluded", [(False, 1, 0), (True, 0, 1)])
def test_azure_devops_squash_subject_is_found_through_pr_index(
    client, repo, is_review, counted, excluded
):
    engine = client.app.state.engine
    pid, review = done_cycle(engine, repo)
    with Session(engine) as db:
        db.get(Project, pid).forge = "azure_devops"
        story = Story(
            title="s", project_id=pid, pr_index=42,
            depends_on=json.dumps([review] if is_review else []),
        )
        db.add(story)
        db.commit()
    commit(repo, "ado")
    git(repo, "commit", "-q", "--amend", "-m", "Merged PR 42: Some title")
    set_origin(repo)
    res = count(engine, pid)
    assert res["commits_since"] == counted
    assert res["review_commits_excluded"] == excluded
