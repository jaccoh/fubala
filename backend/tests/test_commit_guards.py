"""Fubala never commits conflict markers, and the tree that reaches the code
gate is the tree verify passed."""

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from headless_helpers import (
    TakeInGW,
    _takein_story_to_review_gate,
    use_script_fake,
    wait_for_condition,
)
from test_execution import init_repo

from app import workspaces
from app.main import create_app


def _git(cwd, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


MARKED = "a = 1\n<<<<<<< HEAD\nb = 2\n=======\nb = 3\n>>>>>>> 918a5f01\n"


def test_pending_merge_with_markers_is_refused(tmp_path):
    repo = init_repo(tmp_path)
    wt, _base, _new = workspaces.create(repo, "s1")
    head = _git(wt, "rev-parse", "HEAD")
    (wt / "meta.py").write_text(MARKED)
    with pytest.raises(workspaces.ConflictMarkersRefused, match="conflict markers in meta.py"):
        workspaces.commit(repo, "s1", "story s1: executed changes")
    assert _git(wt, "rev-parse", "HEAD") == head


def test_lone_separator_and_existing_markers_do_not_block(tmp_path):
    repo = init_repo(tmp_path)
    (Path(repo) / "doc.rst").write_text("<<<<<<< old\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "literal marker already in the project")
    wt, _base, _new = workspaces.create(repo, "s2")
    (wt / "doc.rst").write_text("<<<<<<< old\nTitle\n=======\n")
    assert workspaces.commit(repo, "s2", "story s2: executed changes")


def test_push_refuses_markers_and_nothing_is_committed(tmp_path):
    repo = init_repo(tmp_path)
    wt, base, _new = workspaces.create(repo, "s3")
    (wt / "meta.py").write_text(MARKED)
    head = _git(wt, "rev-parse", "HEAD")
    with pytest.raises(workspaces.WorkspaceError, match="conflict markers in meta.py"):
        workspaces.push(repo, "s3", base_ref=base)
    assert _git(wt, "rev-parse", "HEAD") == head


def test_push_refuses_a_tree_that_differs_from_verify(tmp_path):
    repo = init_repo(tmp_path)
    wt, base, _new = workspaces.create(repo, "s4")
    (wt / "f.py").write_text("X = 1\n")
    with pytest.raises(workspaces.WorkspaceError, match="tree changed after verify"):
        workspaces.push(repo, "s4", base_ref=base, verify_tree="0" * 40)


def test_merge_landing_after_verify_triggers_a_second_verify(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "other")
    (Path(repo) / "other.txt").write_text("from other\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "other")
    _git(repo, "checkout", "-q", "-")
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "guards.db"))
    runs = tmp_path / "runs"
    # the first verify leaves a merge pending in the worktree (a base merge
    # landing after verify); later runs only count
    command = (
        f"echo run >> {runs}; "
        f"if [ \"$(wc -l < {runs})\" = 1 ]; then git merge --no-ff --no-commit other >/dev/null; fi"
    )
    gw = TakeInGW()
    use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(client, repo, "late merge", command)
        story = client.get(f"/api/v1/stories/{sid}").json()
    assert len(runs.read_text().splitlines()) == 2
    assert story["verify_result"]["passed"] is True
    assert story["verify_result"]["tree"] == _git(repo, "rev-parse", f"fubala/{sid}^{{tree}}")
    assert not workspaces.merge_in_progress(workspaces.worktree_path(repo, sid))


def test_abort_merge_clears_a_pending_merge_and_is_a_noop_otherwise(tmp_path):
    repo = init_repo(tmp_path)
    wt, _base, _new = workspaces.create(repo, "s9")
    assert workspaces.merge_head_sha(wt) is None
    assert workspaces.abort_merge(wt) is False
    (wt / "meta.py").write_text("story\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-qm", "story side")
    (Path(repo) / "meta.py").write_text("main\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "main side")
    main = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(subprocess.CalledProcessError):
        _git(wt, "merge", "--no-ff", "--no-commit", main)
    assert workspaces.merge_head_sha(wt) == main
    assert workspaces.abort_merge(wt) is True
    assert workspaces.merge_head_sha(wt) is None
    assert _git(wt, "status", "--porcelain") == ""


def _half_merge_with_unstaged(repo, wt, name="other.txt"):
    """MERGE_HEAD pending, `name` staged by a clean merge and edited again in
    the work tree: `merge --abort` refuses this state."""
    (Path(repo) / name).write_text("from main\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "main side")
    main = _git(repo, "rev-parse", "HEAD")
    _git(wt, "merge", "--no-ff", "--no-commit", main)
    assert workspaces.merge_head_sha(wt) == main
    (wt / name).write_text("dirty again\n")


def test_abort_merge_falls_back_on_a_half_merge_with_unstaged_changes(tmp_path, caplog):
    repo = init_repo(tmp_path)
    wt, _base, _new = workspaces.create(repo, "sa")
    head = _git(wt, "rev-parse", "HEAD")
    _half_merge_with_unstaged(repo, wt)
    assert _git(wt, "rev-parse", "HEAD") == head
    assert workspaces.abort_merge(wt) is True
    assert "merge --abort failed" in caplog.text
    assert workspaces.merge_head_sha(wt) is None
    assert _git(wt, "status", "--porcelain") == ""
    assert _git(wt, "rev-parse", "HEAD") == head


def test_abort_merge_fallback_leaves_root_and_other_worktrees_alone(tmp_path):
    repo = init_repo(tmp_path)
    wt_a, _b, _n = workspaces.create(repo, "sa")
    wt_b, _b2, _n2 = workspaces.create(repo, "sb")
    (wt_b / "dirty_b.txt").write_text("b work\n")
    _half_merge_with_unstaged(repo, wt_a)
    (Path(repo) / "dirty_root.txt").write_text("root work\n")
    assert workspaces.abort_merge(wt_a) is True
    assert (Path(repo) / "dirty_root.txt").read_text() == "root work\n"
    assert (wt_b / "dirty_b.txt").read_text() == "b work\n"


def test_abort_merge_without_merge_head_changes_nothing(tmp_path):
    repo = init_repo(tmp_path)
    wt, _base, _new = workspaces.create(repo, "sd")
    (wt / "meta.py").write_text("dirty\n")
    (wt / "untracked.txt").write_text("u\n")
    before = _git(wt, "status", "--porcelain")
    assert workspaces.abort_merge(wt) is False
    assert _git(wt, "status", "--porcelain") == before
    assert (wt / "meta.py").read_text() == "dirty\n"
    assert (wt / "untracked.txt").read_text() == "u\n"


def _refuse_soft_aborts(monkeypatch):
    real = workspaces._git

    def fake(root, *args, **kw):
        if args in (("merge", "--abort"), ("reset", "--merge")):
            raise workspaces.WorkspaceError("soft abort refused")
        return real(root, *args, **kw)

    monkeypatch.setattr(workspaces, "_git", fake)


def _dirty_half_merge_in(tree, name="other.txt"):
    """Pending merge in `tree` with `name` staged and edited again, plus an
    untracked file."""
    _git(tree, "branch", "side")
    _git(tree, "checkout", "-q", "side")
    (Path(tree) / name).write_text("from side\n")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-qm", "side")
    _git(tree, "checkout", "-q", "-")
    _git(tree, "merge", "--no-ff", "--no-commit", "side")
    (Path(tree) / name).write_text("dirty again\n")
    (Path(tree) / "untracked.txt").write_text("u\n")


def _assert_untouched(tree):
    assert workspaces.merge_in_progress(Path(tree))
    assert (Path(tree) / "other.txt").read_text() == "dirty again\n"
    assert (Path(tree) / "untracked.txt").read_text() == "u\n"
    assert "A  other.txt" in _git(tree, "status", "--porcelain") or "AM other.txt" in _git(
        tree, "status", "--porcelain"
    )


def test_abort_merge_hard_fallback_refuses_the_main_checkout(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    _dirty_half_merge_in(repo)
    _refuse_soft_aborts(monkeypatch)
    with pytest.raises(workspaces.WorkspaceError, match="soft abort refused"):
        workspaces.abort_merge(repo)
    _assert_untouched(repo)


def test_abort_merge_hard_fallback_refuses_a_path_outside_the_worktree_dir(
    tmp_path, monkeypatch
):
    repo = init_repo(tmp_path)
    elsewhere = tmp_path / "elsewhere" / "wt"
    elsewhere.parent.mkdir()
    _git(repo, "worktree", "add", "-q", "-b", "other-branch", str(elsewhere))
    _dirty_half_merge_in(elsewhere)
    _refuse_soft_aborts(monkeypatch)
    with pytest.raises(workspaces.WorkspaceError, match="soft abort refused"):
        workspaces.abort_merge(elsewhere)
    _assert_untouched(elsewhere)


def test_rerun_after_a_refused_merge_abort_takes_main_in_and_reaches_the_coder(
    tmp_path, monkeypatch
):
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "abort.db"))
    gw = TakeInGW()
    use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(client, repo, "half merge", "true")
        wt = workspaces.worktree_path(repo, sid)
        _half_merge_with_unstaged(repo, wt)
        client.post(f"/api/v1/stories/{sid}/reject", json={"reason": "rerun"})
        def rerun_parked():
            story = client.get(f"/api/v1/stories/{sid}").json()
            rounds = [e for e in story["events"] if e["kind"] == "round"]
            if story["status"] == "failed" or (
                len(rounds) >= 2 and story["status"] == "human_review"
            ):
                return story, rounds
            return None

        story, rounds = wait_for_condition(rerun_parked, "the rerun to park")
        assert story["status"] == "human_review", story.get("error")
        assert len(rounds) >= 2
        assert (wt / "other.txt").read_text() == "from main\n"  # main taken in
        assert not workspaces.merge_in_progress(wt)


# -- abort_merge never destroys uncommitted work ---------------------------------


def _pending_merge(tmp_path, *, conflict: bool = True) -> Path:
    """A story worktree with a pending merge of the project's main."""
    root = tmp_path / "proj"
    root.mkdir()
    ident = ("-c", "user.name=t", "-c", "user.email=t@t")

    def git(cwd, *args):
        return subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    def commit(cwd, name, content):
        (cwd / name).write_text(content)
        git(cwd, "add", "-A")
        git(cwd, *ident, "commit", "-qm", name)

    git(root, "init", "-q")
    commit(root, "keep.txt", "base\n")
    wt, _base, _new = workspaces.create(str(root), "s1")
    commit(wt, "a.txt", "story\n")
    commit(root, "a.txt" if conflict else "b.txt", "main\n")
    main = git(root, "rev-parse", "HEAD")
    merge = ["git", "-C", str(wt), *ident, "merge", "--no-ff", "--no-commit", main]
    subprocess.run(merge, capture_output=True)
    assert workspaces.merge_head_sha(wt) == main
    return wt


def _fail_git(monkeypatch, *commands: tuple[str, ...]) -> None:
    real = workspaces._git

    def git(root, *args, **kw):
        if args[: len(commands[0])] in commands:
            raise workspaces.WorkspaceError(f"forced {args[0]} failure")
        return real(root, *args, **kw)

    monkeypatch.setattr(workspaces, "_git", git)


def test_abort_merge_saves_uncommitted_work_before_a_hard_reset(tmp_path, monkeypatch):
    wt = _pending_merge(tmp_path)
    (wt / "keep.txt").write_text("edited\n")
    (wt / "new.txt").write_text("untracked\n")
    head = workspaces.worktree_head(wt)
    _fail_git(monkeypatch, ("merge", "--abort"), ("reset", "--merge"))
    saved: list[str] = []
    assert workspaces.abort_merge(wt, on_saved=saved.append) is True
    (ref,) = saved
    assert ref.startswith("refs/fubala-saved/s1/")
    assert workspaces._git(wt, "show", f"{ref}:keep.txt") == "edited\n"
    assert workspaces._git(wt, "show", f"{ref}:new.txt") == "untracked\n"
    assert workspaces.worktree_head(wt) == head


@pytest.mark.parametrize("conflict", [True, False])
def test_abort_merge_of_pure_merge_content_saves_nothing(tmp_path, conflict):
    wt = _pending_merge(tmp_path, conflict=conflict)
    saved: list[str] = []
    assert workspaces.abort_merge(wt, on_saved=saved.append) is True
    assert saved == []
    assert workspaces._git(wt, "for-each-ref", "refs/fubala-saved") == ""


def test_abort_merge_resets_nothing_when_the_save_fails(tmp_path, monkeypatch):
    wt = _pending_merge(tmp_path)
    (wt / "keep.txt").write_text("edited\n")
    head, merging = workspaces.worktree_head(wt), workspaces.merge_head_sha(wt)
    conflicted = (wt / "a.txt").read_text()
    _fail_git(monkeypatch, ("commit-tree",))
    with pytest.raises(workspaces.WorkSaveFailed, match="could not be saved: forced"):
        workspaces.abort_merge(wt)
    assert (wt / "keep.txt").read_text() == "edited\n"
    assert (wt / "a.txt").read_text() == conflicted
    assert workspaces.worktree_head(wt) == head
    assert workspaces.merge_head_sha(wt) == merging
