"""The coder's run_verify tool + the vendored-dependency guard.

The coder used to guess at test commands (run_command with its own allowlist
and 180s cap) — or skip testing entirely. run_verify gives it the EXACT command
verify runs (same cwd, shared-cache env, timeout, warm-verify behavior), with
no parameters: the model cannot inject a command, it can only trigger the
operator's trusted one.

The vendored guard is the 16 Oct lesson: a coder that "fixes" tests by
committing node_modules / site-packages / .venv trees must never reach review
unflagged — first offense bounces back to the coder with the reason, a repeat
offense escalates to human review with the work preserved (never silently
discarded).
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from headless_helpers import (
    FAKE_SCRIPT,
    TakeInGW,
    cli_calls,
    install_fake_claude,
    use_script_fake,
)

from app.runner import vendored_guard


def init_repo(tmp_path: Path) -> str:
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / "README.md").write_text("# demo\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
        cwd=repo,
        check=True,
    )
    return str(repo)


def test_resolve_verify_command_helper(tmp_path):
    """The extracted resolution: global setting, project override wins."""
    from sqlmodel import Session

    from app.config import Settings
    from app.db import init_db, make_engine
    from app.models import Project
    from app.runner import resolve_verify_command
    from app.settings_store import save_settings

    engine = make_engine(Settings(database_path=tmp_path / "resolve.db"))
    init_db(engine)
    save_settings(engine, {"verify_command": "global-cmd", "verify_timeout": 123})
    repo = init_repo(tmp_path)

    # no project -> global
    with Session(engine) as db:
        command, timeout = resolve_verify_command(db, None)
    assert command == "global-cmd" and timeout == 123.0

    # project with its own override -> override, global timeout
    with Session(engine) as db:
        proj = Project(name="demo", root=repo, verify_command="  make test  ")
        db.add(proj)
        db.commit()
        db.refresh(proj)
        pid = proj.id
    with Session(engine) as db:
        command, timeout = resolve_verify_command(db, pid)
    assert command == "make test"
    assert timeout == 123.0


# ---- 3. prompt ------------------------------------------------------------


def test_coder_prompt_names_run_verify_and_bans_vendoring():
    from app.runner import CODER_PROMPT

    prompt = CODER_PROMPT.read_text()
    assert "run_verify" in prompt
    low = prompt.lower()
    assert "never install" in low and "vendor" in low


# ---- 4. vendored guard (pure function, fake diff inputs) -------------------


def test_guard_clean_diff_is_none():
    assert vendored_guard(["src/app.py", "tests/test_x.py"]) is None


@pytest.mark.parametrize(
    "path",
    [
        "node_modules/react/index.js",
        "site-packages/numpy/__init__.py",
        ".venv/bin/python",
        ".local-lib/foo.py",
        "frontend/node_modules/.bin/tsc",
        "backend/.venv/pyvenv.cfg",
    ],
)
def test_guard_flags_vendored_segments(path):
    reason = vendored_guard([path])
    assert reason is not None
    assert path in reason, "the reason must sample the offending paths"


def test_guard_flags_mass_file_additions():
    paths = [f"gen/f{i}.txt" for i in range(201)]
    reason = vendored_guard(paths)
    assert reason is not None
    assert "200" in reason
    # exactly at the limit is fine
    assert vendored_guard(paths[:200]) is None


def test_guard_reason_includes_samples():
    paths = [f"node_modules/pkg{i}/index.js" for i in range(50)]
    reason = vendored_guard(paths)
    assert "node_modules/pkg0/index.js" in reason


# ---- 5. wired into the runner ---------------------------------------------


class ScriptedGW:
    """Plays a fixed sequence of stream events, one list per gateway call.

    Call order for a code story: spec (1), spec ai-review (2), coder rounds
    (2 gateway calls each: tool round + closing text round), then one code
    review call — unless the guard requeues/escalates first, which changes
    the count (that is the point: the script only matches when the pipeline
    follows the expected path)."""

    def __init__(self, moves: list[list]):
        self.moves = moves
        self.calls = 0

    async def stream_chat(self, *, model, messages, tools=None, **kwargs):
        from app.providers import Delta as D
        from app.providers import Usage as U

        i = self.calls
        self.calls += 1
        for event in (
            self.moves[i] if i < len(self.moves) else [D("VERDICT: APPROVED")]
        ):
            yield event
        yield U(prompt_tokens=1, completion_tokens=1)


def _tc_write(path: str, content: str, tid: str):
    from app.providers import ToolCall as TC

    return TC(
        id=tid,
        name="write_file",
        arguments=json.dumps({"path": path, "content": content}),
    )


def _tc_run(command: str, tid: str):
    from app.providers import ToolCall as TC

    return TC(id=tid, name="run_command", arguments=json.dumps({"command": command}))


# passes the runner's REQUIRED_SPEC_SECTIONS deliverable guard (same shape as
# conftest.MINIMAL_SPEC — this file is standalone, so it carries its own copy)
SPEC_OK = (
    "## Goal\nok\n\n"
    "## Implementation steps\n1. do it\n\n"
    "## Acceptance checks\n- [ ] tests pass\n"
)


def _wait_status(client, sid, want, timeout=30.0):
    deadline = time.time() + timeout
    cur = None
    while time.time() < deadline:
        cur = client.get(f"/api/v1/stories/{sid}").json()
        if cur["status"] in want:
            return cur
        time.sleep(0.05)
    pytest.fail(f"never reached {want}; last: {cur and cur['status']}")


def _guard_notes(engine) -> list[str]:
    """All vendored-guard note reasons, oldest first (DB = source of truth)."""
    from sqlmodel import Session, select

    from app.models import StoryEvent

    with Session(engine) as db:
        rows = db.exec(
            select(StoryEvent)
            .where(StoryEvent.kind == "note")
            .order_by(StoryEvent.id)
        ).all()
        out = []
        for ev in rows:
            data = json.loads(ev.data or "{}")
            if isinstance(data, dict) and data.get("by") == "vendored-guard":
                out.append(data.get("reason") or "")
    return out


def _wait_guard_note(engine, count: int, timeout: float = 30.0) -> list[str]:
    deadline = time.time() + timeout
    notes: list[str] = []
    while time.time() < deadline:
        notes = _guard_notes(engine)
        if len(notes) >= count:
            return notes
        time.sleep(0.05)
    pytest.fail(f"expected {count} vendored-guard note(s), got {notes}")


def _install_purging_fake(tmp_path, monkeypatch, gw) -> Path:
    """Like use_script_fake, but from the second code round on the wrapper
    first `git rm`s a committed .local-lib (script mode cannot delete files)."""
    log = tmp_path / "cli-prompts.jsonl"
    bindir = install_fake_claude(tmp_path, "script", env={})
    env = {**gw.script_env(), "FAKE_CLAUDE_PROMPT_LOG": str(log)}
    lines = [
        "#!/usr/bin/env python3",
        "import json, os, runpy, subprocess, sys",
        "sys.argv[0] = 'claude'",
        "os.environ['FAKE_CLAUDE_MODE'] = 'script'",
    ]
    for key, value in env.items():
        lines.append(f"os.environ[{key!r}] = {value!r}")
    lines += [
        f"log = {str(log)!r}",
        "seen = os.path.exists(log) and any(",
        "    json.loads(row).get('kind') == 'code' for row in open(log) if row.strip()",
        ")",
        "if seen and os.path.exists('.local-lib'):",
        "    subprocess.run(['git', 'rm', '-rq', '--ignore-unmatch', '.local-lib'])",
        f"runpy.run_path({str(FAKE_SCRIPT.resolve())!r}, run_name='__main__')",
    ]
    script = bindir / "claude"
    script.write_text("\n".join(lines) + "\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    return log


def _run_guard_story(tmp_path, monkeypatch, gw, purge=False) -> tuple[object, str, Path]:
    """Queue a headless code story through spec + ai review + human approve;
    returns (TestClient, story_id, cli_log) with the coder about to start."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "guard.db"))
    if purge:
        log = _install_purging_fake(tmp_path, monkeypatch, gw)
    else:
        log = use_script_fake(tmp_path, monkeypatch, gw)
    client = TestClient(create_app(gateway=gw))
    client.__enter__()
    client.patch(
        "/api/v1/settings",
        json={
            "story_poll_interval": 0.05,
            "project_root": repo,
            "write_tools_enabled": True,
            "default_model": "echo/dev",
        },
    )
    sid = client.post(
        "/api/v1/stories", json={"title": "guard me", "execution": "headless"}
    ).json()["id"]
    client.post(f"/api/v1/stories/{sid}/queue")
    # spec -> ai review -> human gate -> approved -> coder runs
    _wait_status(client, sid, ("human_review", "failed"))
    client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
    return client, sid, log


def test_guard_first_offense_requeues_clean_retry_proceeds(tmp_path, monkeypatch):
    """Dump .local-lib/ -> guard note + requeue to the coder; a retry that
    purges the vendored dir and writes real code flows on to human review
    with a clean diff (retries accumulate vs base_ref, not HEAD)."""
    gw = TakeInGW(
        write_path=".local-lib/marker.txt",
        write_content="x\n",
        extra_env={
            "FAKE_CLAUDE_REWRITE_PATH": "feature.py",
            "FAKE_CLAUDE_REWRITE_CONTENT": "VALUE = 'ok'\n",
        },
    )
    client, sid, log = _run_guard_story(tmp_path, monkeypatch, gw, purge=True)
    try:
        # first offense: a vendored-guard note samples the offending path...
        notes = _wait_guard_note(client.app.state.engine, 1)
        assert ".local-lib/marker.txt" in notes[0]
        # ...and the story went back to the coder (the note becomes
        # prev_feedback on the retry)
        _wait_status(client, sid, ("queued", "executing", "human_review", "failed"))
        # clean retry reaches human review through the normal code review
        final = _wait_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        diff = final.get("code_diff") or ""
        assert "feature.py" in diff
        assert ".local-lib" not in diff
        assert len(notes) == 1  # no second offense
        assert len(cli_calls(log, "code")) == 2
    finally:
        client.__exit__(None, None, None)


def test_guard_repeat_offense_escalates_to_human_review(tmp_path, monkeypatch):
    """Second vendored offense -> HUMAN_REVIEW with the work preserved and a
    visible marker (verify_result names the guard) — never silently deleted."""
    gw = TakeInGW(
        write_path=".local-lib/marker.txt",
        write_content="x\n",
        extra_env={
            "FAKE_CLAUDE_REWRITE_PATH": "node_modules/pkg/index.js",
            "FAKE_CLAUDE_REWRITE_CONTENT": "x\n",
        },
    )
    client, sid, log = _run_guard_story(tmp_path, monkeypatch, gw)
    try:
        notes = _wait_guard_note(client.app.state.engine, 2)
        assert ".local-lib/marker.txt" in notes[0]
        assert "node_modules/pkg/index.js" in notes[1]
        final = _wait_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        # visible marker on the story: the verify panel names the guard
        vr = final.get("verify_result") or {}
        assert vr.get("command") == "vendored-guard"
        assert vr.get("passed") is False
        assert ".local-lib/marker.txt" in (vr.get("output") or "")
        # work preserved — both offenses still in the diff for the human
        diff = final.get("code_diff") or ""
        assert ".local-lib/marker.txt" in diff
        assert "node_modules/pkg/index.js" in diff
        assert len(cli_calls(log, "code")) == 2
    finally:
        client.__exit__(None, None, None)
