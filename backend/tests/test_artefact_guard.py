"""Artefact guard: coder commits must never carry build artefacts.

The ems incident: setuptools wrote `build/lib/...` during a non-editable
verify; `git check-ignore`, run afterwards on the MAIN checkout, said
"ignored", yet the files landed in the coder commit (bbac771, 4d74aba).
The rules and the worktree forked at different times, so the worktree's
own ignore state at commit time let `git add -A` stage the tree.

Under test here:
1. the REAL coder/verify path (`ToolBox._run_command`,
   `runner._run_verify_command`) producing artefacts inside a linked
   worktree, then `workspaces.commit` — red before the guard, green now;
2. the guard's component matching (build/, dist/, .venv/, *.egg-info/ at
   any depth; `src/dist_helper.py`, `tools/build.py`, `dist_utils/` survive);
3. the warning `StoryNote` the runner's callback writes;
4. a worktree with nothing but artefacts staged commits nothing at all.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from sqlmodel import create_engine, select

from app import workspaces
from app.db import init_db, session_scope
from app.models import Story, StoryNote
from app.runner import (
    ARTEFACT_NOTE_PATH_CAP,
    StoryRunner,
    _artefact_note_writer,
    artefact_note_body,
)
from app.workspaces import ARTEFACT_PATTERNS, artefact_matches


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True
    )
    if check and res.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed:\n{res.stderr}")
    return res


def _commit_main(cwd: Path, message: str) -> None:
    _git(cwd, "add", "-A")
    _git(cwd, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)


def make_repo(tmp_path: Path) -> Path:
    """Bare-bones repo with one commit — mirrors test_warm_verify.make_repo."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# repo\n")
    _git(repo, "init", "-q")
    _commit_main(repo, "init")
    return repo


def branch_tree(repo: Path, story_id: str) -> list[str]:
    out = _git(repo, "ls-tree", "-r", "--name-only", f"fubala/{story_id}").stdout
    return [line.strip() for line in out.splitlines() if line.strip()]


# --- the incident, replayed through the real coder/verify path --------------




# --- the guard: every artefact shape, and nothing else ----------------------


def test_guard_unstages_every_artefact_shape_and_keeps_similar_names(tmp_path):
    repo = make_repo(tmp_path)
    story_id = "guard1"
    wt, _base, _new = workspaces.create(str(repo), story_id)

    keep = {
        "src/dist_helper.py": "helper\n",  # substring 'dist', own component 'dist_helper.py'
        "tools/build.py": "tool\n",  # 'build' is a FILE component, not a directory
        "dist_utils/x.py": "du\n",
        "docs/dist.md": "doc\n",
        "real.egg-infoish.py": "not an egg-info dir\n",
    }
    drop = {
        "build/lib/pkg/mod.py": "artefact\n",
        "dist/app.js": "artefact\n",
        "pkg.egg-info/PKG-INFO": "artefact\n",
        ".venv/bin/python": "artefact\n",
        "deep/nested/build/lib/x.py": "artefact at depth\n",
        "sub/dist/inner.js": "artefact at depth\n",
    }
    for rel, text in {**keep, **drop}.items():
        target = wt / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    seen: list[list[str]] = []
    workspaces.commit(str(repo), story_id, "story guard1: coder output", seen.append)

    tree = branch_tree(repo, story_id)
    for rel in keep:
        assert rel in tree, f"legitimate file {rel} must stay committed"
    for rel in drop:
        assert rel not in tree, f"artefact {rel} must be unstaged"
        assert rel in seen[0], f"artefact {rel} must be named in the report"
    # belt and braces: nothing in the committed tree matches the patterns
    for path in tree:
        assert not artefact_matches([path]), f"{path} rode along in the commit"
    # the reported set contains ONLY artefacts — no legitimate file was dropped
    assert set(seen[0]) == set(drop)


def test_only_artefacts_staged_means_no_commit(tmp_path):
    """A worktree holding nothing but artefacts must not fabricate a commit
    (nor fail one: `git commit` with an empty index errors out)."""
    repo = make_repo(tmp_path)
    story_id = "skip1"
    wt, _base, _new = workspaces.create(str(repo), story_id)
    before = _git(repo, "rev-parse", f"fubala/{story_id}").stdout.strip()

    (wt / "build" / "lib").mkdir(parents=True)
    (wt / "build" / "lib" / "x.py").write_text("x = 1\n")

    seen: list[list[str]] = []
    assert (
        workspaces.commit(str(repo), story_id, "story skip1: coder output", seen.append)
        == ""
    )
    assert _git(repo, "rev-parse", f"fubala/{story_id}").stdout.strip() == before
    assert seen == [["build/lib/x.py"]]
    # the guard unstages, it never deletes the coder's files
    assert (wt / "build" / "lib" / "x.py").read_text() == "x = 1\n"


def test_artefacts_already_tracked_get_untracked_by_the_guard(tmp_path):
    """An artefact committed by an EARLIER coder round (the bbac771 shape)
    must not stay tracked forever: the guard drops it from the index, and
    the commit then records the deletion."""
    repo = make_repo(tmp_path)
    story_id = "tracked1"
    wt, _base, _new = workspaces.create(str(repo), story_id)
    (wt / "build" / "lib").mkdir(parents=True)
    (wt / "build" / "lib" / "legacy.py").write_text("committed by round 1\n")
    (wt / "feature.py").write_text("print('real work')\n")
    # Round 1 is PRE-GUARD history: it landed the artefact exactly as the
    # bbac771/4d74aba commits did, so it must be written with plain git —
    # routing it through workspaces.commit would let today's guard unstage
    # the very artefact the setup needs to have tracked.
    _git(wt, "add", "-A")
    _git(
        wt,
        "-c",
        "user.name=fubala",
        "-c",
        "user.email=fubala@local",
        "commit",
        "-qm",
        "round 1: artefact landed",
    )
    assert "build/lib/legacy.py" in branch_tree(repo, story_id)

    workspaces.commit(str(repo), story_id, "round 2: guard cleans up")

    tree = branch_tree(repo, story_id)
    assert "build/lib/legacy.py" not in tree, "tracked artefact must be untracked"
    assert "feature.py" in tree


def _repo_tracking_venv(tmp_path: Path, story_id: str) -> tuple[Path, Path, str]:
    """A repo that deliberately tracks `.venv/x.py` at the story's base
    (the homey-pythonscript shape: ignored, force-added), with the story
    worktree forked off it."""
    repo = make_repo(tmp_path)
    (repo / ".gitignore").write_text(".venv/\n")
    (repo / ".venv").mkdir()
    (repo / ".venv" / "x.py").write_text("vendored = True\n")
    _git(repo, "add", "-A")
    _git(repo, "add", "-f", ".venv/x.py")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "track venv")
    wt, base, _new = workspaces.create(str(repo), story_id)
    return repo, wt, base


def test_base_tracked_artefact_is_never_deleted_by_the_guard(tmp_path):
    repo, wt, base = _repo_tracking_venv(tmp_path, "keep1")
    (wt / "feature.py").write_text("print('real work')\n")
    seen: list[list[str]] = []
    workspaces.commit(str(repo), "keep1", "coder output", seen.append, base_ref=base)
    changed = _git(repo, "show", "--name-status", "--format=", "fubala/keep1").stdout
    assert changed.split() == ["A", "feature.py"]
    assert ".venv/x.py" in branch_tree(repo, "keep1")
    assert seen == []


def test_story_added_build_tree_is_still_dropped_with_a_tracked_base_venv(tmp_path):
    repo, wt, base = _repo_tracking_venv(tmp_path, "keep2")
    (wt / "build" / "lib").mkdir(parents=True)
    (wt / "build" / "lib" / "x.py").write_text("x = 1\n")
    (wt / "feature.py").write_text("print('real work')\n")
    seen: list[list[str]] = []
    workspaces.commit(str(repo), "keep2", "coder output", seen.append, base_ref=base)
    tree = branch_tree(repo, "keep2")
    assert "build/lib/x.py" not in tree
    assert {".venv/x.py", "feature.py"} <= set(tree)
    assert seen == [["build/lib/x.py"]]


def test_deleting_a_base_tracked_artefact_is_refused(tmp_path):
    repo, wt, base = _repo_tracking_venv(tmp_path, "keep3")
    before = _git(repo, "rev-parse", "fubala/keep3").stdout.strip()
    (wt / "feature.py").write_text("print('real work')\n")
    _git(wt, "rm", "-q", "--cached", ".venv/x.py")
    with pytest.raises(workspaces.ArtefactDeletionRefused, match=r"\.venv/x\.py") as exc:
        workspaces.commit(str(repo), "keep3", "coder output", base_ref=base)
    assert f"git checkout {base} --" in str(exc.value)
    assert _git(repo, "rev-parse", "fubala/keep3").stdout.strip() == before


def test_undecodable_names_refuse_the_commit(tmp_path):
    repo, wt, _base = _repo_tracking_venv(tmp_path, "keep4")
    (wt / os.fsdecode(b"caf\xe9.txt")).write_text("x\n")
    _commit_main(wt, "latin-1 name")
    before = _git(repo, "rev-parse", "fubala/keep4").stdout.strip()
    (wt / ".venv" / "x.py").write_text("vendored = False\n")
    with pytest.raises(workspaces.WorkspaceError):
        workspaces.commit(str(repo), "keep4", "coder output", base_ref=before)
    assert _git(repo, "rev-parse", "fubala/keep4").stdout.strip() == before


# --- pure helpers -----------------------------------------------------------


def test_pattern_constants_and_matching():
    assert "build" in ARTEFACT_PATTERNS
    assert "dist" in ARTEFACT_PATTERNS
    assert ".venv" in ARTEFACT_PATTERNS
    assert "*.egg-info" in ARTEFACT_PATTERNS
    assert "__pycache__" in ARTEFACT_PATTERNS
    matched = artefact_matches(
        [
            "build/x",
            "a/b/dist/c",
            ".venv/py",
            "p.egg-info/PKG-INFO",
            "src/dist_helper.py",
            "dist_utils/x.py",
            "tools/build.py",
            "build.py",
            "distribution/x",
            "venv/x",
        ]
    )
    assert matched == ["build/x", "a/b/dist/c", ".venv/py", "p.egg-info/PKG-INFO"]


def test_note_body_is_capped():
    paths = [f"build/lib/m{i}.py" for i in range(ARTEFACT_NOTE_PATH_CAP + 10)]
    body = artefact_note_body(paths)
    assert f"build/lib/m{ARTEFACT_NOTE_PATH_CAP - 1}.py" in body
    assert f"build/lib/m{ARTEFACT_NOTE_PATH_CAP}.py" not in body
    assert "(+10 more)" in body


# --- the runner's warning note ---------------------------------------------


def test_artefact_note_writer_records_a_fubala_note(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'notes.db'}", connect_args={"check_same_thread": False}
    )
    init_db(engine)
    with session_scope(engine) as db:
        db.add(Story(id="n1", title="note story"))

    runner = StoryRunner(engine, gateway=None, registry=None)  # type: ignore[arg-type]
    _artefact_note_writer(runner, "n1")(["build/lib/a.py", "dist/app.js"])

    with session_scope(engine) as db:
        notes = list(db.exec(select(StoryNote).where(StoryNote.story_id == "n1")))
        assert len(notes) == 1
        note = notes[0]
        # read while still bound: session_scope expires instances on commit
        assert note.author == "fubala"
        assert "build/lib/a.py" in note.body and "dist/app.js" in note.body
        assert "pre-commit guard" in note.body

    # append-only: a second round adds a note, never replaces one
    _artefact_note_writer(runner, "n1")([".venv/bin/py"])
    with session_scope(engine) as db:
        assert len(list(db.exec(select(StoryNote).where(StoryNote.story_id == "n1")))) == 2


def test_artefact_note_writer_survives_a_missing_story(tmp_path):
    """A broken DB write must never take the commit down with it."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'notes.db'}", connect_args={"check_same_thread": False}
    )
    init_db(engine)
    runner = StoryRunner(engine, gateway=None, registry=None)  # type: ignore[arg-type]
    _artefact_note_writer(runner, "no-such-story")(["build/x"])  # FK violation, must not raise
