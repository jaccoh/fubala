"""The image builds check out the commit of their run, also when main has moved on."""

import os
import re
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".gitea" / "workflows"
NAMES = ["build.yaml", "worker-image.yaml"]
URL_RE = r'"http://[^"\s]+/fubala\.git"'
OLD_STEPS = """\
set -e
apk add --no-cache git ca-certificates
git clone --depth 1 --branch "main" "http://gitea.example/fubala.git" /workspace
git -C /workspace checkout ${SHA}
"""


def _clone_script(name: str) -> str:
    workflow = yaml.safe_load((WORKFLOWS / name).read_text())
    scripts = []
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            for doc in re.findall(r"<<YAML\n(.*?)^\s*YAML$", step.get("run", ""), re.S | re.M):
                doc = re.sub(r"^\s*\$\{PLACEMENT\}\n", "", textwrap.dedent(doc), flags=re.M)
                for c in yaml.safe_load(doc).get("spec", {}).get("initContainers", []):
                    if c["name"] == "git-clone":
                        scripts.append(c["args"][0])
    assert len(scripts) == 1
    return scripts[0]


def _git(cwd: Path, *args: str) -> str:
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args]
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def origin(tmp_path):
    """A bare repo with two commits on main: (url, older sha, newest sha)."""
    work, bare = tmp_path / "work", tmp_path / "origin.git"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    shas = []
    for content in ("older", "newest"):
        (work / "file").write_text(content)
        _git(work, "add", "file")
        _git(work, "commit", "-q", "-m", content)
        shas.append(_git(work, "rev-parse", "HEAD"))
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    _git(bare, "config", "uploadpack.allowAnySHA1InWant", "true")
    # file://, because git ignores --depth for plain paths
    return bare.as_uri(), *shas


def _run(script: str, url: str, sha: str, tmp_path: Path):
    workspace = tmp_path / "workspace"
    for pattern, value, count in (
        (r"\$\{SHA\}", sha, None),
        (URL_RE, f'"{url}"', 1),
        (r"/workspace\b", str(workspace), None),
    ):
        script, found = re.subn(pattern, lambda _, v=value: v, script)
        assert found == count if count else found, pattern
    stub = tmp_path / "bin" / "apk"
    stub.parent.mkdir()
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{stub.parent}{os.pathsep}{os.environ['PATH']}"}
    proc = subprocess.run(
        ["sh", "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60
    )
    return proc, workspace


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("index,content", [(0, "older"), (1, "newest")])
def test_checks_out_the_commit_of_the_run(name, index, content, origin, tmp_path):
    url, *shas = origin
    proc, workspace = _run(_clone_script(name), url, shas[index], tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert _git(workspace, "rev-parse", "HEAD") == shas[index]
    assert (workspace / "file").read_text() == content


@pytest.mark.parametrize("name", NAMES)
def test_unknown_commit_fails_with_its_id(name, origin, tmp_path):
    unknown = "0123456789" * 4
    proc, _ = _run(_clone_script(name), origin[0], unknown, tmp_path)
    assert proc.returncode != 0
    assert f"cannot fetch commit {unknown}" in proc.stderr


def test_old_steps_fail_for_the_older_commit(origin, tmp_path):
    url, older, _ = origin
    proc, _ = _run(OLD_STEPS, url, older, tmp_path)
    assert proc.returncode != 0
    # the wording differs between git versions
    assert re.search("unable to read tree|reference is not a tree", proc.stderr), proc.stderr
