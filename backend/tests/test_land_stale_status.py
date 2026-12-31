"""The land job's merge step of .gitea/workflows/ci.yml, when a stale pending row
of the required check refuses the merge (Gitea keeps the run's row next to the
API's: docs/runbooks/forges.md).

The shell is extracted from the workflow and run with `set -e` against a real
bare remote; a stub `curl` on PATH is the forge. This replays the three
measured rows, not Gitea itself.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlmodel import Session

from app import finish
from app.db import init_db
from app.models import Project, ProjectDelivery, Story

CI = Path(__file__).resolve().parents[2] / ".gitea" / "workflows" / "ci.yml"
CONTEXT = "ci / test (pull_request)"
REFUSED = "Not all required status checks successful"
TOKEN = "sekrit-token"
BR = "fubala/story"

FAKE_CURL = r'''
import json, subprocess, sys
from pathlib import Path

args, out, data, method, fail, fmt, url = sys.argv[1:], None, None, "GET", False, "", ""
while args:
    a = args.pop(0)
    if a == "-o": out = args.pop(0)
    elif a == "-w": fmt = args.pop(0)
    elif a == "-d": data = json.loads(args.pop(0))
    elif a == "-X": method = args.pop(0)
    elif a == "-H": args.pop(0)
    elif a == "-f": fail = True
    elif a.startswith("http"): url = a

state_file = Path(__file__).with_name("state.json")
state = json.loads(state_file.read_text())
path = url.split("/api", 1)[1]
state["calls"].append([method, path, data])

def git(*a):
    return subprocess.run(["git", "-C", state["bare"], *a], check=True,
                          capture_output=True, text=True).stdout.strip()

def rows(sha):
    return state["statuses"].setdefault(sha, [])

code, body = 200, {}
if method == "POST" and path.startswith("/statuses/"):
    sha = path.rsplit("/", 1)[1]
    if sha != state["tested"] and state["fail_new_status"]:
        code = 500
    else:
        state["next_id"] += 1
        rows(sha).append({"id": state["next_id"], "context": data["context"],
                          "status": data["state"], "description": data["description"]})
        code = 201
        if sha != state["tested"] and state["on_new_status"]:
            subprocess.run(state["on_new_status"], shell=True, check=True)
elif path.startswith("/branches/"):
    body = {"commit": {"id": git("rev-parse", path.split("/branches/")[1])}}
elif path.endswith("/status"):
    body = {"statuses": rows(path.split("/")[2]) + state["later_rows"]}
elif path.endswith("/merge"):
    head = data["head_commit_id"]
    blocking = [r for r in rows(head) if r["context"] == state["context"]
                and r["status"] != "success"]
    if head == state["tested"] and state["on_merge"]:
        subprocess.run(state["on_merge"], shell=True, check=True)
    if head == state["tested"] or blocking or state["refuse_all"]:
        code, body = 405, {"message": state["message"], "url": "https://x/api/swagger"}
    else:
        main = git("rev-parse", "main")
        tree = git("rev-parse", head + "^{tree}")
        merge = git("-c", "user.name=g", "-c", "user.email=g@g", "commit-tree", tree,
                    "-p", main, "-p", head, "-m", "Merge pull request")
        git("update-ref", "refs/heads/main", merge)
        state["merged_sha"] = merge
elif "/files" in path:
    body = []
elif path == "/pulls/7":
    body = {"merged": False}
elif path.endswith("/dispatches"):
    code = 204

state_file.write_text(json.dumps(state))
if out:
    Path(out).write_text(json.dumps(body))
elif not (fail and code >= 400):
    print(json.dumps(body, separators=(",", ":")))
if fmt:
    sys.stdout.write(str(code))
sys.exit(22 if fail and code >= 400 else 0)
'''


def land_step() -> str:
    lines = CI.read_text().splitlines()
    i = next(n for n, ln in enumerate(lines)
             if ln.lstrip().startswith("# status ONLY on the exact commit"))
    j = next(n for n in range(i, len(lines))
             if lines[n].strip() == 'echo "land job complete"')
    return textwrap.dedent("\n".join(lines[i : j + 1]))


def git(repo, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def commit(repo, name: str) -> str:
    (Path(repo) / name).write_text(f"{name}\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", name)
    return git(repo, "rev-parse", "HEAD")


def executable(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


@dataclass
class World:
    tmp: Path
    root: Path
    bare: Path
    bindir: Path
    approved: str
    tested: str

    def state(self) -> dict:
        return json.loads((self.bindir / "state.json").read_text())

    def set(self, **values) -> None:
        state = {**self.state(), **values}
        (self.bindir / "state.json").write_text(json.dumps(state))

    def head(self, ref: str = BR) -> str:
        return git(self.bare, "rev-parse", ref)

    def merges(self) -> list[str]:
        return [d["head_commit_id"] for _, p, d in self.state()["calls"]
                if p.endswith("/merge")]

    def move(self, branch: str) -> str:
        """A shell command that puts one more commit on the remote `branch`."""
        return (
            f"git -C '{self.bare}' update-ref refs/heads/{branch} $("
            f"git -C '{self.bare}' -c user.name=o -c user.email=o@o commit-tree "
            f"'{branch}^{{tree}}' -p {branch} -m moved)"
        )

    def land(self) -> subprocess.CompletedProcess:
        script = "\n".join([
            "set -e",
            'API="https://forge.test/api"',
            f'GIT_URL="{self.bare}"',
            'AUTH="Authorization: token ${GIT_TOKEN}"',
            f'PR=7; BR="{BR}"; BASE=main; TESTED={self.tested}',
            land_step().replace("/tmp/", f"{self.tmp}/"),
        ])
        env = dict(os.environ, GIT_TOKEN=TOKEN,
                   PATH=f"{self.bindir}{os.pathsep}{os.environ['PATH']}")
        done = subprocess.run(["/bin/sh", "-c", script], capture_output=True,
                              text=True, env=env, cwd=self.tmp)
        assert TOKEN not in done.stdout + done.stderr
        assert not (self.bindir / "kubectl-calls").exists()  # no second suite run
        return done


@pytest.fixture
def world(tmp_path):
    root, bare, bindir = tmp_path / "root", tmp_path / "origin.git", tmp_path / "bin"
    root.mkdir()
    bindir.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    git(root, "init", "-q", "-b", "main")
    commit(root, "README.md")
    git(root, "remote", "add", "origin", str(bare))
    git(root, "checkout", "-q", "-b", BR)
    approved = commit(root, "story.txt")
    git(root, "checkout", "-q", "main")
    commit(root, "other.txt")
    git(root, "push", "-q", "origin", "main")
    # what the land pod pushed and tested: the branch with main merged in
    git(root, "checkout", "-q", BR)
    git(root, "merge", "-q", "--no-ff", "main", "-m", "merge: main (CI branch update)")
    tested = git(root, "rev-parse", "HEAD")
    git(root, "push", "-q", "origin", BR)
    git(root, "checkout", "-q", "main")

    executable(bindir / "curl", f"#!{sys.executable}\n{FAKE_CURL}")
    executable(bindir / "kubectl", f"#!/bin/sh\necho \"$*\" >> {bindir}/kubectl-calls\n")
    (bindir / "python3").symlink_to(sys.executable)
    state = {
        "bare": str(bare), "tested": tested, "context": CONTEXT, "message": REFUSED,
        "calls": [], "next_id": 18, "later_rows": [], "on_merge": "",
        "on_new_status": "", "fail_new_status": False, "refuse_all": False,
        "statuses": {tested: [
            {"id": 2, "context": CONTEXT, "status": "pending"},
            {"id": 18, "context": "ci / land (pull_request)", "status": "failure"},
        ]},
    }
    (bindir / "state.json").write_text(json.dumps(state))
    return World(tmp_path, root, bare, bindir, approved, tested)


def test_stale_pending_row_lands_a_new_head_of_the_tested_tree(world):
    base = world.head("main")

    done = world.land()

    assert done.returncode == 0, done.stdout + done.stderr
    state = world.state()
    rows = state["statuses"][world.tested]
    assert [(r["id"], r["status"]) for r in rows] == [
        (2, "pending"), (18, "failure"), (19, "success")]
    new = world.head()
    assert new != world.tested
    assert world.merges() == [world.tested, new]
    assert git(world.bare, "rev-parse", f"{new}^{{tree}}") == git(
        world.bare, "rev-parse", f"{world.tested}^{{tree}}")
    assert git(world.bare, "rev-list", "--parents", "-n1", new).split()[1:] == [
        world.tested, base]
    (posted,) = state["statuses"][new]
    assert (posted["context"], posted["status"]) == (CONTEXT, "success")
    assert world.tested in posted["description"]
    (dispatch,) = [d for _, p, d in state["calls"] if p.endswith("/build.yaml/dispatches")]
    assert dispatch["inputs"]["tested_sha"] == new
    assert "land job complete" in done.stdout


def test_the_merge_proof_accepts_the_new_head(world):
    assert world.land().returncode == 0
    new, merge = world.head(), world.state()["merged_sha"]
    engine = create_engine(f"sqlite:///{world.tmp / 'p.db'}")
    init_db(engine)
    with Session(engine) as db:
        project = Project(name="p", root=str(world.root), delivery=ProjectDelivery.PUSH,
                          pr_base_branch="main")
        db.add(project)
        db.flush()
        story = Story(title="s", project_id=project.id, approved_sha=world.approved)
        db.add(story)
        db.commit()
        assert finish.check_commits(db, story, new) == (True, [])
        proof = finish.prove_pr(db, story, merge, new)
        assert proof.ok is True, proof


def refused(world, done, reason: str) -> None:
    assert done.returncode == 1, done.stdout + done.stderr
    assert reason in done.stdout
    assert REFUSED in done.stdout or world.state()["message"] in done.stdout
    assert world.merges() == [world.tested]
    assert "merged_sha" not in world.state()


@pytest.mark.parametrize("state, reason", [
    ("pending", "the newest row of the required check is not success"),
    ("failure", "the required check has a row in state failure"),
])
def test_a_newer_row_that_is_not_success_makes_no_new_head(world, state, reason):
    world.set(later_rows=[{"id": 30, "context": CONTEXT, "status": state}])

    done = world.land()

    refused(world, done, f"no new head: {reason}")
    assert world.head() == world.tested


def test_without_a_pending_row_there_is_no_new_head(world):
    world.set(statuses={})

    refused(world, world.land(), "no new head: the required check has no older pending row")
    assert world.head() == world.tested


def test_another_refusal_makes_no_new_head(world):
    world.set(message="Please try again later")

    refused(world, world.land(), "no new head: the merge was refused for another reason")
    assert world.head() == world.tested


@pytest.mark.parametrize("branch, reason", [
    ("main", "no new head: main moved after the test"),
    (BR, f"no new head: {BR} moved after the test"),
])
def test_a_moved_branch_is_not_merged(world, branch, reason):
    world.set(on_merge=world.move(branch))

    refused(world, world.land(), reason)


def test_target_moving_after_the_new_head_stops_the_merge(world):
    world.set(on_new_status=world.move("main"))

    refused(world, world.land(), "main moved after the new head was made; not merging")


def test_a_different_tree_is_not_pushed(world):
    real = shutil.which("git")
    executable(world.bindir / "git", textwrap.dedent(f"""\
        #!{sys.executable}
        import os, sys
        args = sys.argv[1:]
        if "commit-tree" in args:
            args[args.index("commit-tree") + 1] = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
        os.execv({real!r}, [{real!r}, *args])
        """))

    refused(world, world.land(), "no new head: the tree differs from the tested tree")
    assert world.head() == world.tested


def test_a_failed_status_post_on_the_new_head_ends_the_job(world):
    world.set(fail_new_status=True)

    done = world.land()

    assert done.returncode != 0
    assert world.merges() == [world.tested]


def test_a_second_refusal_fails_the_job(world):
    world.set(refuse_all=True)

    done = world.land()

    assert done.returncode == 1
    assert world.merges() == [world.tested, world.head()]
