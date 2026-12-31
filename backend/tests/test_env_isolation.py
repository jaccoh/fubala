"""The suite must not depend on the host's git identity (a worker pod has none)."""

import asyncio
import os
import subprocess

import pytest
from sqlmodel import Session, create_engine, select
from test_land_conflict_round import Env

from app import headless, procs, review_evidence, runner, workspaces
from app.db import init_db
from app.models import Project
from app.providers import claude_code
from app.registry import ProviderRegistry


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def test_merge_without_inline_identity_succeeds_with_an_empty_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(var, raising=False)
    assert not (home / ".gitconfig").exists()
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    def commit(name):
        (repo / name).write_text(name)
        _git(repo, "add", name)
        _git(repo, "commit", "-q", "-m", name)

    commit("a")
    _git(repo, "checkout", "-q", "-b", "side")
    commit("b")
    _git(repo, "checkout", "-q", "main")
    commit("c")
    # the same call shape as train.py / workspaces.merge
    workspaces._git(repo, "merge", "--no-ff", "side", "-m", "merge side")
    assert "merge side" in _git(repo, "log", "-1", "--format=%s")


def test_git_config_is_the_suites_own():
    assert os.environ["GIT_CONFIG_NOSYSTEM"] == "1"
    assert os.path.isfile(os.environ["GIT_CONFIG_GLOBAL"])


def _banned(env):
    return [k for k in env if k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))]


def test_verify_env_has_no_git_identity(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for k in workspaces.GIT_IDENT_KEYS:
        monkeypatch.setenv(k, "fubala")

    seen: list = []

    def fake_run(self, command, cwd, env, timeout):
        seen.append(env)
        return 0, ""

    monkeypatch.setattr(procs.LocalExecutor, "run", fake_run)
    runner._run_verify_command(tmp_path, "true", 5, project_root=root, allow_local=True)
    runner._run_verify_command(tmp_path, "true", 5, project_root=None, allow_local=True)

    assert len(seen) == 2
    for env in (*seen, workspaces.scrub_child_env({**os.environ})):
        assert isinstance(env, dict)
        assert _banned(env) == []


SENTINELS = {
    "FUBALA_DATABASE_URL": "postgresql://fubala:pw@db.example:5432/live",
    "FUBALA_DATABASE_PATH": "/nonexistent/live.db",
    "FUBALA_API_TOKEN": "sentinel-token",
    "ZAI_API_KEY": "sentinel-key",
}


def _set_sentinels(monkeypatch):
    for key, value in SENTINELS.items():
        monkeypatch.setenv(key, value)


def _child_env_names(out):
    names = {line.partition("=")[0] for line in out.read_text().splitlines()}
    assert "PATH" in names
    return names


def test_verify_child_has_no_server_env(tmp_path, monkeypatch):
    _set_sentinels(monkeypatch)
    out = tmp_path / "env.txt"
    work = tmp_path / "work"
    work.mkdir()

    rc, output = runner._run_verify_command(work, f"env > '{out}'", 30, allow_local=True)

    assert rc == 0, output
    assert not _child_env_names(out) & SENTINELS.keys()


def test_conflict_round_verify_child_has_no_server_env(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path)
    out = tmp_path / "env.txt"
    with Session(env.engine) as db:
        project = db.exec(select(Project)).one()
        project.verify_command = f"env > '{out}'"
        db.add(project)
        db.commit()
    env.main_commit("b.txt", "b changed on main\n")
    assert env.conflict(["a.txt"])
    _set_sentinels(monkeypatch)

    env.run()

    assert len(land_calls) == 1
    assert not _child_env_names(out) & SENTINELS.keys()


def test_review_evidence_child_has_no_server_env(tmp_path, monkeypatch):
    env = Env(tmp_path)
    out = tmp_path / "env.txt"
    ledger = review_evidence.Ledger(changed_tests=["a.txt"])
    _set_sentinels(monkeypatch)

    env.runner._review_commands(
        env.sid, ledger, [], env.wt, str(env.repo), f"env > '{out}'; true", 60.0, None
    )

    assert not _child_env_names(out) & SENTINELS.keys()


def test_git_child_gets_the_overlay_and_no_server_env(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    out = tmp_path / "env.txt"
    _set_sentinels(monkeypatch)

    workspaces._git(
        repo,
        "dumpenv",
        git_config=(f"alias.dumpenv=!env > '{out}'",),
        env={"GIT_ASKPASS": "/bin/askpass-overlay"},
    )

    assert not _child_env_names(out) & SENTINELS.keys()
    assert "GIT_ASKPASS=/bin/askpass-overlay" in out.read_text().splitlines()


def test_ssh_agent_names_pass_only_with_git():
    agent = {"SSH_AUTH_SOCK": "/tmp/agent.sock", "SSH_AGENT_PID": "42"}
    ambient = {**agent, "GIT_AUTH_TOKEN": "sentinel"}

    assert workspaces.scrub_child_env(ambient, git=True) == agent
    assert workspaces.scrub_child_env(ambient) == {}


# the in-process CLI children: coder, spec and review against a stub `claude`

SERVER_ONLY = {**SENTINELS, "FUBALA_SESSION_COOKIE": "sentinel-session-cookie"}


def _stub_claude(tmp_path, monkeypatch):
    """A `claude` on PATH that dumps its environment to the returned file."""
    out = tmp_path / "cli-env.txt"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "claude"
    result = (
        '{"type":"result","subtype":"success","is_error":false,'
        '"result":"done","num_turns":1,"usage":{}}'
    )
    script.write_text(f"#!/bin/sh\nenv > '{out}'\necho '{result}'\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    for key, value in SERVER_ONLY.items():
        monkeypatch.setenv(key, value)
    return out


def _assert_no_server_env(out):
    assert not _child_env_names(out) & SERVER_ONLY.keys()
    dump = out.read_text()
    assert [v for v in SERVER_ONLY.values() if v in dump] == []


def test_coder_cli_child_has_no_server_env(tmp_path, monkeypatch):
    out = _stub_claude(tmp_path, monkeypatch)
    work = tmp_path / "work"
    work.mkdir()

    headless.run_code_stage(
        story_id="envcoder",
        worktree=work,
        prompt="do it",
        config=headless.HeadlessConfig(
            base_url="https://api.example.com/anthropic",
            api_key="the-providers-own-key",
            model="zai/glm",
            max_turns=2,
            timeout_seconds=30.0,
        ),
    )

    _assert_no_server_env(out)


@pytest.mark.parametrize(
    "cli_tools", [claude_code.READ_ONLY_CLI_TOOLS, ""], ids=["spec", "review"]
)
def test_spec_and_review_cli_children_have_no_server_env(tmp_path, monkeypatch, cli_tools):
    out = _stub_claude(tmp_path, monkeypatch)
    engine = create_engine(f"sqlite:///{tmp_path / 'p.db'}")
    init_db(engine)
    registry = ProviderRegistry(engine)
    registry.seed_if_empty()

    asyncio.run(
        claude_code.run_cli_agent(
            registry.resolve("claude-max/claude-sonnet-5-5"),
            "sk-ant-oat01-the-providers-own-token",
            [{"role": "user", "content": "hello"}],
            cwd=str(tmp_path),
            cli_tools=cli_tools,
            timeout=30.0,
        )
    )

    _assert_no_server_env(out)
