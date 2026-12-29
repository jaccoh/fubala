"""A pod of a story on a prototype branch also has origin/<default>.

Bundle size on the synthetic repo of `test_default_ref_makes_the_bundle_larger`
(main and proto/x diverged, main with one extra 4 KiB random file):
680 bytes without the default ref, 5264 bytes with it: 4584 bytes more.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlmodel import Session, create_engine, select
from test_pod_headless import (  # noqa: F401 - pod_env is an autouse fixture
    STORY,
    LocalPodKube,
    git,
    make_executor,
    pod_env,
)

from app import pods, workspaces
from app.db import init_db
from app.models import StoryEvent
from app.runner import StoryRunner

MAIN = "refs/remotes/origin/main"
PROTO = "refs/remotes/origin/proto/x"


def commit(repo: Path, name: str, content: bytes, message: str) -> None:
    (repo / name).write_bytes(content)
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)


def diverged_repos(tmp_path: Path) -> tuple[Path, Path]:
    """(origin, clone); main and proto/x change the same line of shared.txt."""
    origin, root = tmp_path / "origin", tmp_path / "proj"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    commit(origin, "shared.txt", b"base\n", "base")
    git(origin, "checkout", "-q", "-b", "proto/x")
    commit(origin, "shared.txt", b"proto\n", "proto")
    git(origin, "checkout", "-q", "main")
    commit(origin, "shared.txt", b"main\n", "main")
    commit(origin, "main-only.bin", os.urandom(4096), "main only")
    git(tmp_path, "clone", "-q", str(origin), str(root))
    return origin, root


def story(root: Path, target: str | None) -> Path:
    wt, _base, _new = workspaces.create(str(root), STORY, target)
    return Path(wt)


def pod(tmp_path: Path) -> tuple[LocalPodKube, pods.PodExecutor]:
    kube = LocalPodKube(tmp_path / "pod", tmp_path / "bin")
    return kube, make_executor(kube)


def pod_refs(kube: LocalPodKube) -> dict[str, str]:
    out = git(kube.root / "repo", "for-each-ref", "--format=%(refname) %(objectname)")
    return dict(line.split(" ", 1) for line in out.splitlines())


def test_prototype_story_pod_can_merge_the_default_branch(tmp_path):
    _origin, root = diverged_repos(tmp_path)
    wt = story(root, PROTO)
    kube, ex = pod(tmp_path)

    ex.sync_workspace(wt)

    checkout = kube.root / "repo"
    git(checkout, "merge-base", "HEAD", "origin/main")
    merge = subprocess.run(
        ["git", "-C", str(checkout), "-c", "user.name=t", "-c", "user.email=t@t",
         "merge", "origin/main"],
        capture_output=True, text=True,
    )  # fmt: skip
    assert merge.returncode == 1, merge.stderr
    assert "CONFLICT" in merge.stdout
    assert git(checkout, "diff", "--name-only", "--diff-filter=U").split() == ["shared.txt"]
    assert git(checkout, "remote") == ""
    (argv, _stdin), = kube.execs
    assert argv[-2:] == [PROTO, MAIN]
    assert str(tmp_path / "origin") not in repr(argv) + repr(kube.created)


def test_default_branch_story_is_unchanged(tmp_path):
    _origin, root = diverged_repos(tmp_path)
    wt = story(root, None)
    kube, ex = pod(tmp_path)

    ex.sync_workspace(wt)

    (argv, _stdin), = kube.execs
    sha = argv[5]
    ref = f"{workspaces.SNAPSHOT_REF_PREFIX}{STORY}"
    assert argv == ["sh", "-c", pods.SYNC_SCRIPT, "_", ref, sha, "", MAIN]
    assert pod_refs(kube) == {
        "refs/fubala/snap": sha,
        MAIN: git(root, "rev-parse", MAIN).strip(),
    }


def test_default_ref_ships_without_a_resolvable_target(tmp_path):
    _origin, root = diverged_repos(tmp_path)
    wt = story(root, PROTO)
    git(root, "update-ref", "-d", PROTO)
    kube, ex = pod(tmp_path)

    ex.sync_workspace(wt)

    assert kube.execs[0][0][-2:] == ["", MAIN]
    assert MAIN in pod_refs(kube)


def test_recreated_pod_gets_the_default_ref_again(tmp_path):
    _origin, root = diverged_repos(tmp_path)
    wt = story(root, PROTO)
    kube, ex = pod(tmp_path)
    ex.sync_workspace(wt)
    sha = pod_refs(kube)[MAIN]

    ex._delete_pod(reason="test")
    shutil.rmtree(kube.root)
    kube.root.mkdir()
    ex.sync_workspace(wt)

    assert pod_refs(kube)[MAIN] == sha


def test_incremental_sync_keeps_the_default_ref(tmp_path):
    _origin, root = diverged_repos(tmp_path)
    wt = story(root, PROTO)
    kube, ex = pod(tmp_path)
    ex.sync_workspace(wt)
    sha = pod_refs(kube)[MAIN]

    (wt / "new.txt").write_text("second round\n")
    ex.sync_workspace(wt)

    assert (kube.root / "repo" / "new.txt").exists()
    assert len(kube.execs) == 2
    assert pod_refs(kube)[MAIN] == sha


@pytest.mark.parametrize("local_ref", [True, False])
def test_unfetchable_default_branch_is_one_note(tmp_path, local_ref):
    origin, root = diverged_repos(tmp_path)
    wt = story(root, PROTO)
    git(origin, "checkout", "-q", "proto/x")
    git(origin, "branch", "-q", "-D", "main")
    if not local_ref:
        git(root, "update-ref", "-d", MAIN)
    engine = create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(engine)

    StoryRunner._ensure_target_remote_ref(
        SimpleNamespace(engine=engine), None, STORY, str(root), "proto/x"
    )

    with Session(engine) as db:
        notes = [e.data for e in db.exec(select(StoryEvent).where(StoryEvent.kind == "note"))]
    assert len(notes) == 1, notes
    assert "default-ref: " in notes[0] and "the story continues" in notes[0]
    kube, ex = pod(tmp_path)
    ex.sync_workspace(wt)
    assert (MAIN in pod_refs(kube)) is local_ref


def test_default_ref_makes_the_bundle_larger(tmp_path):
    _origin, root = diverged_repos(tmp_path)
    wt = story(root, PROTO)

    without, _ = workspaces.snapshot_bundle(wt, STORY, target_ref=PROTO)
    with_ref, _ = workspaces.snapshot_bundle(wt, STORY, target_ref=PROTO, default_ref=MAIN)

    print(f"bundle bytes: without={len(without)} with={len(with_ref)}")
    assert len(with_ref) > len(without)
