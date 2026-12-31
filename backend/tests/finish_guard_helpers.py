"""Plain helpers shared by the finish-guard test modules."""

import subprocess
from pathlib import Path

from app import workspaces
from app.db import session_scope
from app.models import Project, ProjectDelivery, Story, StoryStatus


def git(cwd, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def commit_file(cwd, name: str, content: str = "x\n") -> str:
    (Path(cwd) / name).write_text(content)
    git(cwd, "add", "-A")
    git(cwd, "commit", "-qm", name)
    return git(cwd, "rev-parse", "HEAD")


def seed(client, root, delivery=ProjectDelivery.MERGE, *, work: bool = True) -> str:
    """A code story at the code gate with a worktree; `work` adds a file."""
    with session_scope(client.app.state.engine) as db:
        project = Project(name="p", root=str(root), delivery=delivery,
                          pr_base_branch="main")
        db.add(project)
        db.flush()
        story = Story(title="s", spec="## Goal\nx\n", status=StoryStatus.HUMAN_REVIEW,
                      project_id=project.id)
        db.add(story)
        db.flush()
        wt, base, _ = workspaces.create(str(root), story.id)
        story.base_ref = base
        sid = story.id
    if work:
        (wt / "feature.txt").write_text("work\n")
    return sid


def approve(client, sid):
    return client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})


def get(client, sid) -> dict:
    return client.get(f"/api/v1/stories/{sid}").json()


def wt_of(world, sid):
    return workspaces.worktree_path(str(world[0]), sid)


# action -> (status the route needs, method, path suffix, body without a reason)
PATHS = {
    "discard": (StoryStatus.HUMAN_REVIEW, "POST", "/discard", {"by": "boss"}),
    "supersede": (StoryStatus.FAILED, "POST", "/supersede", {"by": "boss", "reason": "r"}),
    "decline": (StoryStatus.UNREFINED, "POST", "/decline", {"by": "boss", "reason": "r"}),
    "delete": (StoryStatus.BACKLOG, "DELETE", "", {"by": "boss"}),
    "retry_fresh_branch": (
        StoryStatus.FAILED,
        "POST",
        "/retry",
        {"by": "boss", "stage": "queued", "fresh_branch": True},
    ),
    "re-spec": (StoryStatus.FAILED, "POST", "/re-spec", {"by": "boss"}),
}


def story_with_code(client, world, status=StoryStatus.FAILED, *, commit=True, dirty=True):
    sid = seed(client, world[0], work=False)
    if commit:
        commit_file(wt_of(world, sid), "feature.txt", "one\ntwo\n")
    if dirty:
        (wt_of(world, sid) / "loose.bin").write_bytes(b"caf\xe9\n")
    update(client, sid, status=status)
    return sid


def update(client, sid, **fields):
    with session_scope(client.app.state.engine) as db:
        story = db.get(Story, sid)
        for key, value in fields.items():
            setattr(story, key, value)


def call(client, action, sid, **extra):
    _, method, suffix, body = PATHS[action]
    data = {**body, **extra}
    url = f"/api/v1/stories/{sid}{suffix}"
    if method == "DELETE":
        return client.delete(url, params=data)
    return client.post(url, json=data)
