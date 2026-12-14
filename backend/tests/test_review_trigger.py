"""Review trigger: auto-file the urgent review story when the count reaches review_every."""

from __future__ import annotations

import json
import re
import subprocess

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from app import review_cadence, review_trigger
from app.models import (
    Epic,
    EpicProject,
    Project,
    Repo,
    ReviewCycle,
    Story,
    StoryKind,
    StoryStatus,
    TrainBatch,
)
from app.routers import stories as stories_router


def git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(path, name):
    (path / name).write_text(name)
    git(path, "add", name)
    git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", name)
    return git(path, "rev-parse", "HEAD")


def make_engine(tmp_path):
    return create_engine(f"sqlite:///{tmp_path / 'trigger.db'}")


@pytest.fixture
def engine(tmp_path, monkeypatch):
    # no app, no scheduler: nothing picks up the filed story behind the test
    engine = make_engine(tmp_path)
    SQLModel.metadata.create_all(engine)
    # `_dirty` is process-global: a live scheduler another test left running in
    # this xdist worker would drain it on its next tick, behind the assertions
    monkeypatch.setattr(review_trigger, "has_dirty", lambda: False)
    review_trigger.drain_dirty()
    yield engine
    review_trigger.drain_dirty()


@pytest.fixture
def repo(tmp_path):
    """A repo whose origin/main is three commits past the returned baseline."""
    path = tmp_path / "work"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    base = commit(path, "a")
    for name in ("b", "c", "d"):
        head = commit(path, name)
    git(path, "update-ref", "refs/remotes/origin/main", "main")
    return path, base, head


def make_project(engine, path, baseline, every, name="p"):
    with Session(engine) as db:
        r = Repo(name=f"r-{name}", clone_url="", local_path=str(path))
        db.add(r)
        db.flush()
        p = Project(
            name=name,
            root=str(path),
            primary_repo_id=r.id,
            review_baseline_sha=baseline,
            review_every=every,
        )
        db.add(p)
        db.commit()
        return p.id


def check(engine, pid):
    with Session(engine) as db:
        return review_trigger.check_project(db, db.get(Project, pid))


def rows(engine):
    with Session(engine) as db:
        return db.exec(select(Story)).all(), db.exec(select(ReviewCycle)).all()


def test_reaching_the_count_files_one_urgent_review_story(engine, repo):
    path, base, head = repo
    pid = make_project(engine, path, base, every=3)
    sid = check(engine, pid)
    assert sid
    stories, cycles = rows(engine)
    assert [s.id for s in stories] == [sid]
    story = stories[0]
    assert story.kind == "prep"
    assert story.priority == "urgent"
    assert story.status == StoryStatus.QUEUED
    assert story.tier == 1
    assert story.queued_at is not None
    assert story.project_id == pid
    with Session(engine) as db:
        maint = db.exec(
            select(Epic)
            .join(EpicProject, EpicProject.epic_id == Epic.id)
            .where(EpicProject.project_id == pid, Epic.is_maintenance == True)  # noqa: E712
        ).all()
    assert [e.id for e in maint] == [story.epic_id]
    assert story.model is None and story.skill is None
    assert story.gate_spec == "human" and story.gate_code == "human"
    for item in (
        "Slop",
        "DRY",
        "Structure",
        "Type and lint debt",
        "Test quality",
        "Dead code",
        "Docs drift",
        "Scope",
        "fix stories that depend on this story",
        "quality-gate",
    ):
        assert item in story.description
    assert f"{base}..{head}" in story.description
    assert base[:8] in story.title and head[:8] in story.title
    assert len(cycles) == 1
    cycle = cycles[0]
    assert cycle.status == "open"
    assert (cycle.from_sha, cycle.to_sha) == (base, head)
    assert cycle.review_story_id == sid

    # a second check files nothing
    assert check(engine, pid) is None
    # nor does a restart: a fresh engine over the same DB
    fresh = make_engine(path.parent)
    review_trigger.check_all(fresh)
    fresh.dispose()
    stories, cycles = rows(engine)
    assert len(stories) == 1 and len(cycles) == 1


def merge_pr(path, story_id, number, title, name):
    """Merge branch fubala/<story_id> into main the way Gitea does."""
    git(path, "checkout", "-q", "-b", f"fubala/{story_id}")
    commit(path, name)
    git(path, "checkout", "-q", "main")
    git(
        path, "-c", "user.name=t", "-c", "user.email=t@t", "merge", "-q", "--no-ff",
        "-m", f"Merge pull request '{title}' (#{number}) from fubala/{story_id} into main",
        f"fubala/{story_id}",
    )


@pytest.fixture
def merged_repo(tmp_path):
    """A repo whose origin/main is two Gitea-format PR merges past the baseline."""
    path = tmp_path / "merged"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    base = commit(path, "a")
    merge_pr(path, "aaaa1111", 11, "Add widgets", "widgets.py")
    merge_pr(path, "bbbb2222", 12, "Fix the gadget", "gadget.py")
    git(path, "update-ref", "refs/remotes/origin/main", "main")
    return path, base, git(path, "rev-parse", "HEAD")


def test_review_template_states_the_quality_gate_child():
    text = " ".join(review_trigger.REVIEW_TEMPLATE.split())
    assert re.search(r"kind\W+(is\W+)?info", text)
    for phrase in (
        "exactly one quality-gate child",
        "every fix child",
        "does NOT run commands",
        "the coordinator runs the project's checks",
        "verify_command `{verify_command}`",
        "test_command `{test_command}`",
        "spec Goal and acceptance are pasted below",
        "## Child stories",
        "filed by the coordinator",
    ):
        assert phrase in text, phrase


def test_review_story_lists_merged_prs_and_diff_stat(engine, merged_repo):
    path, base, head = merged_repo
    pid = make_project(engine, path, base, every=2)
    assert check(engine, pid)
    description = rows(engine)[0][0].description
    assert f"{base}..{head}" in description
    assert "(#11) from fubala/aaaa1111 into main" in description
    assert "(#12) from fubala/bbbb2222 into main" in description
    assert "widgets.py" in description and "gadget.py" in description
    assert "2 files changed" in description
    assert "Read the changed files at HEAD" in description


def test_no_merges_in_range_says_so(engine, repo):
    path, base, _head = repo
    pid = make_project(engine, path, base, every=3)
    assert check(engine, pid)
    description = rows(engine)[0][0].description
    assert description.count("no story: judge Scope against the PR title") == 3
    assert "3 files changed" in description


@pytest.mark.parametrize("failure", ["exit", "timeout"])
def test_git_failure_still_files_the_story(engine, merged_repo, monkeypatch, failure):
    path, base, head = merged_repo
    pid = make_project(engine, path, base, every=2)
    real = review_cadence.run_git

    def failing(checkout, *args):
        # count_since and resolve_head run first and must keep working
        if args[0] in ("log", "diff"):
            if failure == "timeout":
                raise subprocess.TimeoutExpired("git", review_cadence.GIT_TIMEOUT_S)
            return 128, ""
        return real(checkout, *args)

    monkeypatch.setattr(review_cadence, "run_git", failing)
    sid = check(engine, pid)
    assert sid
    stories, cycles = rows(engine)
    assert [c.review_story_id for c in cycles] == [sid]
    description = stories[0].description
    assert f"{base}..{head}" in description
    assert "could not be collected" in description
    assert ("git diff exited 128" if failure == "exit" else "TimeoutExpired") in description


def test_range_content_respects_the_cap(engine, merged_repo, monkeypatch):
    path, base, head = merged_repo
    pid = make_project(engine, path, base, every=2)
    monkeypatch.setattr(review_trigger, "RANGE_CONTENT_MAX_CHARS", 120)
    with Session(engine) as db:
        content = review_trigger._range_content(db, db.get(Project, pid), base, head)
    note = f"\n[cut at 120 chars; full range is {base}..{head}]"
    block, cut, tail = content.partition(note)
    assert cut and len(block) <= 120
    assert block.count("```") % 2 == 0
    # the trailing instruction survives the cut
    assert tail.strip() == (
        "Read the changed files at HEAD for anything cut. "
        '"no story" commits are judged on the diff alone, with Scope against the PR title.'
    )
    assert check(engine, pid)
    assert content in rows(engine)[0][0].description


def test_check_all_files_and_survives_a_bad_project(engine, repo, monkeypatch):
    path, base, _head = repo
    bad = make_project(engine, path, base, every=3)
    good = make_project(engine, path, base, every=3, name="good")
    real = review_trigger.check_project

    def flaky(db, project):
        if project.id == bad:
            raise RuntimeError("boom")
        return real(db, project)

    monkeypatch.setattr(review_trigger, "check_project", flaky)
    review_trigger.mark_dirty(good)
    review_trigger.check_all(engine)
    stories, cycles = rows(engine)
    assert [s.project_id for s in stories] == [good]
    assert [c.project_id for c in cycles] == [good]
    assert review_trigger.drain_dirty() == set()


def test_check_all_only_checks_the_dirty_projects(engine, repo, monkeypatch):
    path, base, _head = repo
    clean_id = make_project(engine, path, base, every=3, name="clean")
    dirty_id = make_project(engine, path, base, every=3, name="dirty")
    seen = []

    def fake_count_since(project, db):
        seen.append(project.id)
        return {"status": "ok", "commits_since": 0, "baseline_sha": base}

    monkeypatch.setattr(review_cadence, "count_since", fake_count_since)
    review_trigger.mark_dirty(dirty_id)
    review_trigger.check_all(engine, only=review_trigger.drain_dirty())
    assert clean_id not in seen
    assert seen == [dirty_id]
    assert rows(engine) == ([], [])


def add_merged_story(engine, pid, story_id, **fields):
    with Session(engine) as db:
        db.add(Story(id=story_id, project_id=pid, status=StoryStatus.DONE, **fields))
        db.commit()


def test_review_story_pastes_goal_and_acceptance_of_each_merged_story(engine, merged_repo):
    path, base, _head = merged_repo
    pid = make_project(engine, path, base, every=2)
    add_merged_story(
        engine, pid, "aaaa1111", title="Widgets story",
        spec="## Goal\nShip the widgets.\n\n## Implementation steps\n1. NOTPASTED\n",
        acceptance="- widgets exist",
    )
    add_merged_story(
        engine, pid, "bbbb2222", title="Gadget story",
        spec="## Goal\nMend the gadget.\n\n## Acceptance checks\n- [ ] gadget test passes\n",
    )
    assert check(engine, pid)
    description = next(s for s in rows(engine)[0] if s.kind == "prep").description
    assert "- #11 Widgets story (story aaaa1111)\nGoal:\nShip the widgets." in description
    assert "Acceptance:\n- widgets exist" in description
    assert "- #12 Gadget story (story bbbb2222)\nGoal:\nMend the gadget." in description
    assert "Acceptance:\n- [ ] gadget test passes" in description
    assert "NOTPASTED" not in description
    assert "no story:" not in description.partition("Commit range:")[2]
    assert "get_story" not in description
    assert "get_story" not in review_trigger.REVIEW_TEMPLATE


def test_story_entry_is_capped(engine, merged_repo, monkeypatch):
    path, base, head = merged_repo
    pid = make_project(engine, path, base, every=2)
    add_merged_story(engine, pid, "aaaa1111", title="Widgets", spec="## Goal\n" + "g" * 5000)
    monkeypatch.setattr(review_trigger, "RANGE_STORY_MAX_CHARS", 100)
    with Session(engine) as db:
        content = review_trigger._range_content(db, db.get(Project, pid), base, head)
    assert "g" * 60 + "\n[cut]\n" in content
    assert "g" * 100 not in content


def test_train_merge_lists_each_member_story(engine, repo):
    path, base, _head = repo
    pid = make_project(engine, path, base, every=50)
    add_merged_story(engine, pid, "member1", title="First member", spec="## Goal\nOne.\n")
    add_merged_story(engine, pid, "member2", title="Second member", spec="## Goal\nTwo.\n")
    with Session(engine) as db:
        batch = TrainBatch(project_id=pid, state="merged", story_ids='["member1", "member2"]')
        db.add(batch)
        db.commit()
        bid = batch.id
    git(path, "checkout", "-q", "-b", f"train/{bid}")
    commit(path, "train.py")
    git(path, "checkout", "-q", "main")
    git(
        path, "-c", "user.name=t", "-c", "user.email=t@t", "merge", "-q", "--no-ff",
        "-m", f"Merge pull request 'merge train' (#7) from train/{bid} into main",
        f"train/{bid}",
    )
    head = git(path, "rev-parse", "HEAD")
    with Session(engine) as db:
        content = review_trigger._range_content(db, db.get(Project, pid), base, head)
    assert "- #7 First member (story member1)\nGoal:\nOne." in content
    assert "- #7 Second member (story member2)\nGoal:\nTwo." in content


def test_non_story_and_noise_commits_are_marked_and_the_diff_is_pasted(engine, repo):
    path, base, _head = repo
    plain = git(path, "rev-parse", "HEAD")
    (path / "deps.txt").write_text("lib==2\n")
    git(path, "add", "deps.txt")
    git(
        path, "-c", "user.name=renovate[bot]", "-c", "user.email=bot@example.com",
        "commit", "-qm", "Update lib to 2",
    )
    head = git(path, "rev-parse", "HEAD")
    pid = make_project(engine, path, base, every=50)
    with Session(engine) as db:
        content = review_trigger._range_content(db, db.get(Project, pid), base, head)
    assert f"- {plain[:8]} d\nno story: judge Scope against the PR title" in content
    assert f"- {head[:8]} Update lib to 2\nexcluded (renovate): not reviewed" in content
    # the noise commit stays in the range diff, with real hunk lines
    assert "```diff\ndiff --git a/deps.txt b/deps.txt" in content
    assert "\n@@ -0,0 +1 @@\n+lib==2\n```" in content
    assert "4 files changed" in content
    assert content.count("```") % 2 == 0
    assert "get_story" not in content


def test_range_diff_caps_name_the_cut_and_omitted_files(engine, repo, monkeypatch):
    path, base, _head = repo
    (path / "big.md").write_text("```\n" + "x" * 500 + "\n")
    git(path, "add", "big.md")
    git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "big")
    head = git(path, "rev-parse", "HEAD")
    pid = make_project(engine, path, base, every=50)
    monkeypatch.setattr(review_trigger, "RANGE_DIFF_FILE_MAX_CHARS", 200)
    monkeypatch.setattr(review_trigger, "RANGE_DIFF_MAX_CHARS", 500)
    with Session(engine) as db:
        content = review_trigger._range_content(db, db.get(Project, pid), base, head)
    blocks = re.findall(r"```diff\n(.*?)\n```", content, re.S)
    assert blocks and all(len(b.removesuffix("\n[cut]")) <= 200 for b in blocks)
    assert sum(len(b.removesuffix("\n[cut]")) for b in blocks) <= 500
    assert "- big.md (cut at 200 chars)" in content
    omitted = re.findall(r"^- (\S+) \(omitted\)$", content, re.M)
    assert omitted and set(omitted) < {"b", "c", "d"}
    assert content.count("```") % 2 == 0
    assert len(content) <= review_trigger.RANGE_CONTENT_MAX_CHARS


@pytest.mark.parametrize(
    "commands, verify, test",
    [
        ({"verify_command": "make verify", "test_command": "make unit"}, "make verify",
         "make unit"),
        ({}, "(not set)", "(not set)"),
    ],
)
def test_gate_child_text_names_the_project_checks(engine, repo, commands, verify, test):
    path, base, _head = repo
    pid = make_project(engine, path, base, every=3)
    with Session(engine) as db:
        project = db.get(Project, pid)
        for key, value in commands.items():
            setattr(project, key, value)
        db.add(project)
        db.commit()
    assert check(engine, pid)
    description = " ".join(rows(engine)[0][0].description.split())
    assert (
        "the coordinator runs the project's checks: "
        f"verify_command `{verify}` and test_command `{test}`."
    ) in description
    assert "backend pytest, ruff" not in description
    assert "{" not in description


@pytest.mark.parametrize("case", ["below", "off", "unavailable"])
def test_nothing_is_filed(engine, repo, tmp_path, case):
    path, base, _head = repo
    if case == "below":
        pid = make_project(engine, path, base, every=4)
    elif case == "off":
        pid = make_project(engine, path, base, every=0)
    else:
        pid = make_project(engine, tmp_path / "nope", base, every=3)
    assert check(engine, pid) is None
    assert rows(engine) == ([], [])


def test_done_through_commit_and_publish_marks_the_project_dirty(engine, repo):
    path, base, _head = repo
    pid = make_project(engine, path, base, every=0)
    with Session(engine) as db:
        story = Story(title="s", project_id=pid, status=StoryStatus.QUEUED)
        db.add(story)
        db.flush()
        stories_router._commit_and_publish(db, story, "status", {"to": story.status})
        assert review_trigger.drain_dirty() == set()
        story.status = StoryStatus.DONE
        stories_router._commit_and_publish(db, story, "status", {"to": story.status})
    assert review_trigger.drain_dirty() == {pid}


def open_cycle_with_tree(engine, repo, fix_status, gate_status, review_status=StoryStatus.DONE):
    """An open cycle whose review story has two fix children and a quality-gate
    child that depends only on the fix children; (project id, cycle id)."""
    path, base, head = repo
    pid = make_project(engine, path, base, every=50)
    with Session(engine) as db:
        review = Story(title="review", project_id=pid, status=review_status)
        db.add(review)
        db.flush()
        fixes = [
            Story(title=f"fix {i}", project_id=pid, status=st,
                  depends_on=json.dumps([review.id]))
            for i, st in enumerate((fix_status, StoryStatus.DONE))
        ]
        db.add_all(fixes)
        db.flush()
        db.add(Story(title="quality gate", project_id=pid, status=gate_status,
                     kind=StoryKind.INFO,
                     depends_on=json.dumps([f.id for f in fixes])))
        # junk depends_on never raises and never joins the tree
        db.add(Story(title="junk", project_id=pid, status=StoryStatus.QUEUED,
                     depends_on="{not json"))
        cycle = ReviewCycle(project_id=pid, from_sha=base, to_sha=head,
                            review_story_id=review.id)
        db.add(cycle)
        db.commit()
        return pid, cycle.id


@pytest.mark.parametrize(
    "fix_status, gate_status, review_status",
    [
        (StoryStatus.QUEUED, StoryStatus.DONE, StoryStatus.DONE),  # a fix child is open
        (StoryStatus.DONE, StoryStatus.QUEUED, StoryStatus.DONE),  # the quality gate is open
        (StoryStatus.FAILED, StoryStatus.DONE, StoryStatus.DONE),
        (StoryStatus.DONE, StoryStatus.DONE, StoryStatus.SUPERSEDED),  # review must be done
    ],
)
def test_cycle_stays_open(engine, repo, fix_status, gate_status, review_status):
    pid, cid = open_cycle_with_tree(engine, repo, fix_status, gate_status, review_status)
    assert check(engine, pid) is None
    with Session(engine) as db:
        cycle = db.get(ReviewCycle, cid)
        assert cycle.status == "open" and cycle.completed_at is None


@pytest.mark.parametrize("fix_status", [StoryStatus.DONE, StoryStatus.SUPERSEDED])
def test_cycle_completes_and_moves_the_baseline(engine, repo, fix_status):
    pid, cid = open_cycle_with_tree(engine, repo, fix_status, StoryStatus.DONE)
    assert check(engine, pid) is None  # nothing is due against the new baseline
    with Session(engine) as db:
        cycle = db.get(ReviewCycle, cid)
        assert cycle.status == "done" and cycle.completed_at is not None
        counted = review_cadence.count_since(db.get(Project, pid), db)
        assert counted["baseline_sha"] == cycle.to_sha
        assert counted["commits_since"] == 0


def _rapfq(engine, repo, a_status):
    """R done, fix children A (code) and P (prep, done), F (code, backlog)
    below P, quality gate Q (info, done); (project id, cycle id)."""
    path, base, head = repo
    pid = make_project(engine, path, base, every=50)
    with Session(engine) as db:
        r = Story(title="review", project_id=pid, status=StoryStatus.DONE)
        db.add(r)
        db.flush()
        a = Story(title="a", project_id=pid, status=a_status, depends_on=json.dumps([r.id]))
        p = Story(title="p", project_id=pid, status=StoryStatus.DONE, kind=StoryKind.PREP,
                  depends_on=json.dumps([r.id]))
        db.add_all([a, p])
        db.flush()
        db.add(Story(title="f", project_id=pid, status=StoryStatus.BACKLOG,
                     depends_on=json.dumps([p.id])))
        db.add(Story(title="q", project_id=pid, status=StoryStatus.DONE, kind=StoryKind.INFO,
                     depends_on=json.dumps([a.id, p.id, r.id])))
        cycle = ReviewCycle(project_id=pid, from_sha=base, to_sha=head, review_story_id=r.id)
        db.add(cycle)
        db.commit()
        return pid, cycle.id, a.id


def test_feature_below_a_fix_child_does_not_hold_the_cycle(engine, repo):
    pid, cid, _ = _rapfq(engine, repo, StoryStatus.DONE)
    with Session(engine) as db:
        f = db.exec(select(Story).where(Story.title == "f")).one()
        f.status = StoryStatus.QUEUED
        db.add(f)
        db.commit()
        from app import review_freeze
        cycles = review_freeze.frozen_project_cycles(db)
        assert review_freeze.is_frozen(db, f, cycles)
        cycle = db.get(ReviewCycle, cid)
        assert review_trigger.complete_cycle_if_done(db, cycle) is True
        assert cycle.status == "done"


def test_open_fix_child_holds_the_cycle(engine, repo):
    pid, cid, aid = _rapfq(engine, repo, StoryStatus.EXECUTING)
    with Session(engine) as db:
        cycle = db.get(ReviewCycle, cid)
        assert review_trigger.complete_cycle_if_done(db, cycle) is False
        assert cycle.status == "open"
        holders = review_trigger.cycle_holders(db, cycle)
        assert [(h["id"], h["status"]) for h in holders] == [(aid, "executing")]


def test_cycle_without_review_story_stays_open(engine, repo):
    path, base, head = repo
    pid = make_project(engine, path, base, every=50)
    with Session(engine) as db:
        db.add(ReviewCycle(project_id=pid, from_sha=base, to_sha=head))
        db.commit()
    assert check(engine, pid) is None
    with Session(engine) as db:
        cycle = db.exec(select(ReviewCycle)).one()
        assert cycle.status == "open"
        cycle.review_story_id = "missing"
        assert review_trigger.complete_cycle_if_done(db, cycle) is False


def review_children_repo(engine, tmp_path, cycle_status):
    """review_every=12 and only 12 review-child merges since the baseline;
    (path, project id, cycle id)."""
    path = tmp_path / "deploy"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    base = commit(path, "a")
    pid = make_project(engine, path, base, every=12)
    with Session(engine) as db:
        review = Story(title="review", project_id=pid, status=StoryStatus.DONE)
        db.add(review)
        db.flush()
        # an open cycle keeps one child open, so its tree is not closed
        children = [
            Story(title=f"fix {i}", project_id=pid, depends_on=json.dumps([review.id]),
                  status=StoryStatus.QUEUED if cycle_status == "open" and i == 0
                  else StoryStatus.DONE)
            for i in range(12)
        ]
        db.add_all(children)
        cycle = ReviewCycle(project_id=pid, from_sha=base, to_sha=base,
                            review_story_id=review.id, status=cycle_status)
        db.add(cycle)
        db.commit()
        cid = cycle.id
        child_ids = [c.id for c in children]
    for i, sid in enumerate(child_ids):
        merge_pr(path, sid, 100 + i, f"fix {i}", f"fix{i}.py")
    git(path, "update-ref", "refs/remotes/origin/main", "main")
    return path, pid, cid


def restart_check(tmp_path):
    fresh = make_engine(tmp_path)
    review_trigger.check_all(fresh)
    fresh.dispose()


@pytest.mark.parametrize("cycle_status", ["done", "open"])
def test_restart_with_only_review_child_commits_files_nothing(engine, tmp_path, cycle_status):
    path, pid, cid = review_children_repo(engine, tmp_path, cycle_status)
    with Session(engine) as db:
        before = db.get(ReviewCycle, cid)
        frozen = (before.from_sha, before.to_sha, before.status)
    restart_check(tmp_path)
    stories, cycles = rows(engine)
    assert len(stories) == 13 and len(cycles) == 1
    assert (cycles[0].from_sha, cycles[0].to_sha, cycles[0].status) == frozen
    assert cycles[0].status == cycle_status


def test_restart_with_normal_commits_files_one_review(engine, tmp_path):
    path, pid, cid = review_children_repo(engine, tmp_path, "done")
    for i in range(12):
        merge_pr(path, f"normal{i}", 200 + i, f"normal {i}", f"normal{i}.py")
    git(path, "update-ref", "refs/remotes/origin/main", "main")
    restart_check(tmp_path)
    stories, cycles = rows(engine)
    assert len(stories) == 14 and len(cycles) == 2
    new = [c for c in cycles if c.id != cid]
    filed = [s for s in stories if s.title.startswith("Review ")]
    assert new[0].status == "open" and [s.id for s in filed] == [new[0].review_story_id]
    restart_check(tmp_path)
    assert len(rows(engine)[0]) == 14
