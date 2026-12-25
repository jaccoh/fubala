"""Prototype branches: fork, take-in, diff and verify follow the target branch."""

from __future__ import annotations

import json
import subprocess

import pytest
from test_execution import init_repo

from app import pods, workspaces
from app.models import ProjectDelivery, Repo

TARGET = "proto/x"


def _git(repo: str, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", repo, *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(repo: str, name: str, ref: str | None = None) -> None:
    (workspaces.Path(repo) / name).write_text(name)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"add {name}")


def _repo_with_target(tmp_path) -> str:
    """Root HEAD has `main_only.txt`; <t> branches off the init commit and has
    `proto_only.txt`."""
    repo = init_repo(tmp_path)
    _git(repo, "branch", TARGET)
    _commit(repo, "main_only.txt")
    _git(repo, "checkout", "-q", TARGET)
    _commit(repo, "proto_only.txt")
    _git(repo, "checkout", "-q", "-")
    return repo


def test_story_forks_from_target_takes_in_target_and_diffs_against_it(tmp_path):
    repo = _repo_with_target(tmp_path)
    ref = workspaces.target_ref(TARGET, ProjectDelivery.MERGE)
    assert ref == f"refs/heads/{TARGET}"
    wt, base, new = workspaces.create(repo, "s1", ref)
    assert new and base == _git(repo, "rev-parse", TARGET)
    assert (wt / "proto_only.txt").exists() and not (wt / "main_only.txt").exists()

    (wt / "work.py").write_text("x = 1\n")
    workspaces.commit(repo, "s1", "story work", base_ref=base)
    # <t> moves on: the story takes it in, never root HEAD
    _git(repo, "checkout", "-q", TARGET)
    _commit(repo, "later.txt")
    _git(repo, "checkout", "-q", "-")
    assert workspaces.behind_main(repo, "s1")
    assert workspaces.target_head(repo, "s1") == _git(repo, "rev-parse", TARGET)
    conflicted, _paths = workspaces.take_in_main(repo, "s1")
    assert not conflicted
    assert (wt / "later.txt").exists() and not (wt / "main_only.txt").exists()
    assert not workspaces.behind_main(repo, "s1")

    diff = workspaces.diff(repo, "s1", base_ref=base)
    assert "work.py" in diff
    assert "later.txt" not in diff and "proto_only.txt" not in diff


def test_no_target_still_uses_root_head(tmp_path):
    repo = _repo_with_target(tmp_path)
    wt, base, _new = workspaces.create(repo, "s2")
    assert base == _git(repo, "rev-parse", "HEAD")
    assert (wt / "main_only.txt").exists() and not (wt / "proto_only.txt").exists()
    assert workspaces.target_head(repo, "s2") == base
    # clearing the marker on a later create returns a story to HEAD
    workspaces.create(repo, "s2", f"refs/heads/{TARGET}")
    workspaces.create(repo, "s2", None)
    assert workspaces.target_head(repo, "s2") == base


def test_missing_target_is_created_once_from_default_tip(tmp_path):
    repo = init_repo(tmp_path)
    workspaces.ensure_target_branch(repo, TARGET, delivery=ProjectDelivery.MERGE)
    sha = _git(repo, "rev-parse", f"refs/heads/{TARGET}")
    assert sha == _git(repo, "rev-parse", "HEAD")
    refs = _git(repo, "for-each-ref", "--format=%(refname)")
    _commit(repo, "moved.txt")
    workspaces.ensure_target_branch(repo, TARGET, delivery=ProjectDelivery.MERGE)
    assert _git(repo, "rev-parse", f"refs/heads/{TARGET}") == sha
    assert _git(repo, "for-each-ref", "--format=%(refname)") == refs


def test_push_delivery_creates_remote_branch(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    repo = init_repo(tmp_path)
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    _git(repo, "-c", "protocol.file.allow=always", "fetch", "-q", "origin")
    _git(repo, "remote", "set-head", "origin", "main")
    workspaces.ensure_target_branch(repo, TARGET, delivery=ProjectDelivery.PUSH)
    sha = _git(repo, "rev-parse", f"refs/remotes/origin/{TARGET}")
    assert sha == _git(str(origin), "rev-parse", f"refs/heads/{TARGET}")
    workspaces.ensure_target_branch(repo, TARGET, delivery=ProjectDelivery.PUSH)
    assert _git(repo, "rev-parse", f"refs/remotes/origin/{TARGET}") == sha


def test_ensure_target_branch_refused_on_read_only_repo(tmp_path):
    repo = init_repo(tmp_path)
    row = Repo(name="ro", clone_url="x", write_allowed=False)
    with pytest.raises(workspaces.WorkspaceError, match="read-only"):
        workspaces.ensure_target_branch(
            repo, TARGET, delivery=ProjectDelivery.MERGE, repo_row=row
        )
    assert TARGET not in _git(repo, "branch", "--list")


def test_pod_base_check_fails_fast_when_sha_unresolvable():
    ex = pods.PodExecutor("s1", {})
    calls: list[tuple] = []

    def git(*args, ok_codes=()):
        calls.append(args)
        raise workspaces.WorkspaceError("git cat-file: bad object")

    ex.git = git  # type: ignore[method-assign]
    ex._check_target_base("abc123")  # no target: no check
    assert not calls
    ex.target_branch = TARGET
    with pytest.raises(workspaces.WorkspaceError, match=r"abc123.*proto/x"):
        ex._check_target_base("abc123")
    assert calls == [("cat-file", "-e", "abc123^{commit}")]


# ---- runner ---------------------------------------------------------------


def _target_project(client, repo: str, *, target: str | None, extra_writable=False):
    """A project rooted at `repo` and an epic (with `target`) linked to it."""
    from sqlmodel import Session

    from app.models import Epic, EpicProject, Project

    with Session(client.app.state.engine) as db:
        extra_ids = []
        if extra_writable:
            extra = Repo(name="extra", clone_url="x", write_allowed=True)
            db.add(extra)
            db.commit()
            extra_ids = [extra.id]
        project = Project(name="p", root=repo, extra_repo_ids=json.dumps(extra_ids))
        epic = Epic(title="e", target_branch=target)
        db.add(project)
        db.add(epic)
        db.commit()
        db.add(EpicProject(epic_id=epic.id, project_id=project.id))
        db.commit()
        return project.id, epic.id


def _runner_target(client, project_id, epic_id):
    from sqlmodel import Session

    from app.models import Story
    from app.runner import StoryRunner

    with Session(client.app.state.engine) as db:
        story = Story(title="s", project_id=project_id, epic_id=epic_id)
        db.add(story)
        db.commit()
        sid = story.id
    runner = StoryRunner(client.app.state.engine, gateway=None, registry=None)  # type: ignore[arg-type]
    return runner._story_target(sid)


def test_writable_extra_repo_refuses_prototype_story(client, tmp_path):
    repo = init_repo(tmp_path)
    pid, eid = _target_project(client, repo, target=TARGET, extra_writable=True)
    with pytest.raises(workspaces.WorkspaceError, match="writable extra repos .*extra"):
        _runner_target(client, pid, eid)


def test_story_target_reads_epic_branch(client, tmp_path):
    repo = init_repo(tmp_path)
    pid, eid = _target_project(client, repo, target=TARGET)
    assert _runner_target(client, pid, eid)[0] == TARGET
    pid2, eid2 = _target_project(client, repo, target=None)
    assert _runner_target(client, pid2, eid2) == (None, None, None)


@pytest.mark.parametrize("target", [TARGET, None])
def test_coder_prompt_names_the_target_branch(tmp_path, monkeypatch, legacy_review, target):
    from fastapi.testclient import TestClient
    from headless_helpers import TakeInGW, _takein_wait_status, use_script_fake
    from test_coder_feedback_prompt import _coder_prompts

    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "tb.db"))
    gw = TakeInGW(rewrite_content="A = 2\n")
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        client.patch("/api/v1/settings", json={
            "story_poll_interval": 0.05,
            "project_root": repo,
            "write_tools_enabled": True,
            "verify_command": "",
            "default_model": "echo/dev",
        })
        pid, eid = _target_project(client, repo, target=target)
        sid = client.post("/api/v1/stories", json={
            "title": "proto story", "execution": "headless",
            "project_id": pid, "epic_id": eid,
        }).json()["id"]
        client.post(f"/api/v1/stories/{sid}/queue")
        cur = _takein_wait_status(client, sid, ("human_review", "failed"))
        assert cur["status"] == "human_review", cur.get("error")
        client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        cur = _takein_wait_status(client, sid, ("human_review", "failed", "done"))
        assert cur["status"] == "human_review", cur.get("error")
        prompt = _coder_prompts(log)[-1]
        if target:
            assert "## Target branch" in prompt and f"`{TARGET}`" in prompt
            assert _git(repo, "rev-parse", f"refs/heads/{TARGET}")
        else:
            assert "Target branch" not in prompt


def test_promote_snapshot_without_target_raises(tmp_path):
    repo = init_repo(tmp_path)
    with pytest.raises(workspaces.WorkspaceError, match="no target branch"):
        workspaces.promote_snapshot(str(repo), "", delivery=None)


# ---- spec stage checkout ----------------------------------------------------

_SPEC_OK = "## Goal\nx\n## Implementation steps\n1. y\n## Acceptance checks\n- [ ] z\n"


def _run_spec(client, monkeypatch, pid, eid, seen, sid=None):
    """Drive `_generate_spec` with the spec CLI stubbed; records cwd, the files
    visible there, the head sha and the user prompt of each run."""
    import asyncio

    from sqlmodel import Session

    from app.models import Story, StoryStatus
    from app.providers import Usage
    from app.runner import AgentResult, StoryRunner

    engine = client.app.state.engine
    if sid is None:
        # scheduler hard-off: the live scheduler (0.05 s poll) would pick up
        # the IN_PROGRESS story and race this run on the same spec checkout
        client.portal.call(client.app.state.story_runner.stop)
        with Session(engine) as db:
            story = Story(
                title="s", project_id=pid, epic_id=eid, model="echo/dev",
                status=StoryStatus.IN_PROGRESS,
            )
            db.add(story)
            db.commit()
            sid = story.id
    else:
        with Session(engine) as db:
            story = db.get(Story, sid)
            story.status = StoryStatus.IN_PROGRESS
            db.add(story)
            db.commit()
    runner = StoryRunner(engine, gateway=None, registry=None)  # type: ignore[arg-type]
    monkeypatch.setattr(StoryRunner, "_claude_code_target", lambda self, model: ("r", "k"))
    monkeypatch.setattr(StoryRunner, "_cli_effort", lambda self, model, effort: None)

    async def fake_cli(self, story_id, target, messages, spec_root, *a, **kw):
        import os

        seen.append({
            "root": spec_root,
            "files": set(os.listdir(spec_root)),
            "head": _git(spec_root, "rev-parse", "HEAD"),
            "prompt": messages[-1]["content"],
        })
        usage = Usage(prompt_tokens=1, completion_tokens=1)
        return AgentResult(text=_SPEC_OK, usage=usage, rounds=1, tool_calls=0)

    monkeypatch.setattr(StoryRunner, "_run_spec_cli", fake_cli)
    asyncio.run(runner._generate_spec(sid))
    return sid


def test_spec_stage_reads_target_branch_head_and_cleans_up(client, tmp_path, monkeypatch):
    repo = _repo_with_target(tmp_path)
    pid, eid = _target_project(client, repo, target=TARGET)
    seen: list[dict] = []
    sid = _run_spec(client, monkeypatch, pid, eid, seen)
    run = seen[0]
    assert "proto_only.txt" in run["files"] and "main_only.txt" not in run["files"]
    assert run["head"] == _git(repo, "rev-parse", TARGET)
    assert "## Checkout" in run["prompt"] and f"`{TARGET}`" in run["prompt"]
    assert run["root"] != repo
    assert not workspaces.Path(run["root"]).exists()  # (d)

    # (b) a retry at queued builds the checkout again from the new head
    _git(repo, "checkout", "-q", TARGET)
    _commit(repo, "later.txt")
    _git(repo, "checkout", "-q", "-")
    _run_spec(client, monkeypatch, pid, eid, seen, sid=sid)
    assert "later.txt" in seen[1]["files"]
    assert seen[1]["head"] == _git(repo, "rev-parse", TARGET)
    assert not workspaces.Path(seen[1]["root"]).exists()


def test_spec_stage_without_target_runs_in_project_root(client, tmp_path, monkeypatch):
    repo = _repo_with_target(tmp_path)
    pid, eid = _target_project(client, repo, target=None)
    seen: list[dict] = []
    _run_spec(client, monkeypatch, pid, eid, seen)
    assert seen[0]["root"] == repo
    assert "main_only.txt" in seen[0]["files"]
    assert "## Checkout" in seen[0]["prompt"]
