"""A merge story is reviewed on what the merge decided, and a large review goes
in turns by size, with a progress note per turn."""

from __future__ import annotations

import subprocess

from test_review_full_diff import FilesGW, _full_diff, _shown_diff
from test_review_session import _git, _run, _setup, _state

from app import review_evidence, workspaces
from app.db import session_scope
from app.events import bus
from app.models import Story, StoryGate, StoryStatus
from app.runner import batch_diff_files

TAKEN = [f"m{i:03}.py" for i in range(100)]
CONFLICTS = ["c0.py", "c1.py", "dropped.py"]
LINES = "".join(f"v{i} = {i}\n" for i in range(20))


def _commit(cwd, msg):
    _git(cwd, "add", "-A")
    _git(cwd, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg)


def _write(root, names, text):
    for name in names:
        (root / name).write_text(text)


def _merge_story(tmp_path, monkeypatch, gw):
    """An epic branch and main that diverged; the story branch merges main."""
    r, wt = _setup(tmp_path, monkeypatch, gw=gw, gate=StoryGate.HUMAN)
    repo = tmp_path / "project"
    both = ["clean_main.py", "clean_epic.py"]
    _write(repo, [*CONFLICTS, "hand.py"], "x = 0\n")
    _write(repo, both, LINES)
    _commit(repo, "shared")
    _git(repo, "branch", "epic")
    _git(repo, "checkout", "-q", "epic")
    _write(repo, CONFLICTS, "x = 'epic'\n")
    _write(repo, both, LINES.replace("v19 = 19", "v19 = 'epic'"))
    _commit(repo, "epic work")
    _git(repo, "checkout", "-q", "-")
    _write(repo, CONFLICTS, "x = 'main'\n")
    _write(repo, both, LINES.replace("v0 = 0", "v0 = 'main'"))
    _write(repo, TAKEN, "y = 'from main'\n" * 40)
    _commit(repo, "main work")
    main = workspaces.head(str(repo))

    _git(wt, "reset", "-q", "--hard", "epic")
    merge = ["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@t", "merge", main]
    assert subprocess.run(merge, capture_output=True).returncode == 1
    (wt / "c0.py").write_text("x = 'both'\n")
    (wt / "c1.py").write_text("x = 'epic'\n")
    (wt / "dropped.py").unlink()
    (wt / "hand.py").write_text("x = 'edited by hand'\n")
    _git(wt, "checkout", main, "--", "clean_main.py")
    _git(wt, "checkout", "epic", "--", "clean_epic.py")
    _commit(wt, "merge main")

    workspaces.set_story_target(str(repo), "s1", "refs/heads/epic")
    with session_scope(r.engine) as db:
        story = db.get(Story, "s1")
        story.base_ref = workspaces.resolve_sha(str(repo), "epic")
        db.add(story)
    return r


def _inspect_prompts(gw):
    return [p for p in gw.prompts if p.startswith("=== CODE REVIEW REQUEST")]


def test_merge_story_reviews_only_what_the_merge_decided(tmp_path, monkeypatch):
    gw = FilesGW()
    r = _merge_story(tmp_path, monkeypatch, gw)
    assert len(_full_diff(r, tmp_path)) > 60_000
    _run(r)
    (prompt,) = _inspect_prompts(gw)
    decided = [*CONFLICTS, "hand.py", "clean_main.py", "clean_epic.py"]
    for path in decided:
        assert f"diff --git a/{path} b/{path}" in prompt
    for path in ("c1.py", "clean_epic.py"):  # equal to the epic side
        assert f"diff --git a/{path} b/{path}\nvs main" in prompt
    taken = prompt.partition("## Taken over unchanged")[2].partition("## Changed files")[0]
    for path in TAKEN:
        assert f"- {path}\n" in taken and f"diff --git a/{path}" not in prompt
    status, verdict, review, _e, _n = _state(r)
    assert (status, verdict) == (StoryStatus.HUMAN_REVIEW, "approved"), review
    assert "Basis: approved" in review and "Files not read:" not in review
    assert "Taken over unchanged from one parent of the merge: m000.py" in review


def test_unread_decided_file_blocks_the_approval(tmp_path, monkeypatch):
    gw = FilesGW(opened=lambda p: [x for x in review_evidence.diff_paths(p) if x != "c1.py"])
    r = _merge_story(tmp_path, monkeypatch, gw)
    _run(r)
    _status, verdict, review, _e, _n = _state(r)
    assert verdict == "incomplete", review
    assert "Basis: incomplete: FILES OPENED omits: c1.py" in review
    assert "- Files not read: c1.py" in review


def test_git_error_reviews_the_full_diff(tmp_path, monkeypatch):
    gw = FilesGW()
    r = _merge_story(tmp_path, monkeypatch, gw)
    real = workspaces._git

    def broken(root, *args, **kw):
        if args[0] == "merge-tree":
            raise workspaces.WorkspaceError("forced")
        return real(root, *args, **kw)

    monkeypatch.setattr(workspaces, "_git", broken)
    diff = _full_diff(r, tmp_path)
    _run(r)
    assert "".join(_shown_diff(p) for p in gw.file_prompts()) == diff
    assert not any("## Taken over unchanged" in p for p in gw.prompts)


def test_evidence_still_gets_the_full_diff(tmp_path, monkeypatch):
    r = _merge_story(tmp_path, monkeypatch, FilesGW())
    seen = []

    async def evidence(*args, diff, **kw):
        seen.append(diff)

    monkeypatch.setattr(r, "_review_evidence", evidence)
    diff = _full_diff(r, tmp_path)
    _run(r)
    assert seen == [diff] and "diff --git a/m050.py" in diff


def test_small_files_share_turns_and_progress_is_noted(tmp_path, monkeypatch):
    gw = FilesGW()
    r, wt = _setup(tmp_path, monkeypatch, gw=gw, gate=StoryGate.HUMAN)
    _write(wt, [f"f{i:02}.py" for i in range(40)], "z = 'some text'\n" * 120)
    diff = _full_diff(r, tmp_path)
    assert len(diff) > 60_000
    published = []
    real = bus.publish
    monkeypatch.setattr(bus, "publish", lambda t, d: (published.append(t), real(t, d)))
    _run(r)

    prompts = gw.file_prompts()
    total = len(review_evidence.diff_paths(diff))
    assert 1 < len(prompts) < 40
    assert "".join(_shown_diff(p) for p in prompts) == diff
    notes = [n for n in _state(r)[4] if n.get("reason", "").startswith("code review: ")]
    assert all(n["by"] == "fubala" and n["feedback"] is False for n in notes)
    *turns, summary = [n["reason"].removeprefix("code review: ") for n in notes]
    assert summary == f"summary of {total} files" and len(turns) == len(prompts)
    covered = []
    for text in turns:
        first, _, last = text.split()[1].partition("-")
        covered += range(int(first), int(last or first) + 1)
    assert covered == list(range(1, total + 1))
    assert published.count("story") >= len(notes)
    assert _state(r)[1] == "approved", _state(r)[2]


def test_batch_diff_files_keeps_order_and_never_cuts():
    files = ["a" * 4, "b" * 6, "c" * 20, "d", "e"]
    assert batch_diff_files(files, 10) == [files[:2], [files[2]], files[3:]]
    assert batch_diff_files([], 10) == []
