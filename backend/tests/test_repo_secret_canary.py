"""Credential canary sweep: repo credentials never reach an output sink.

A token (ref repo) and an SSH key (primary repo) carry unique canaries. One
story runs end to end on the echo provider (repo ref, push delivery) while
every output sink is captured; `find_leaks` must find no canary in any of
them, and must report exactly the sink a canary is injected into.

file:// remotes ignore askpass and ssh: this proves the wiring (what the
process emits), not authentication over a real https or ssh transport. The
pod tar is computed in-process with the function a pod push uses; no pod
exec is tested."""

import base64
import json
import logging
import os
import subprocess
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from headless_helpers import TakeInGW, cli_calls, cli_prompts, use_script_fake
from sqlmodel import Session, select

from app import refs
from app.events import bus
from app.main import create_app
from app.models import Project, Repo, StoryEvent, StoryNote

CANARY_TOKEN = f"fubala-canary-{uuid.uuid4().hex}"
CANARY_SSH = f"fubala-canary-ssh-{uuid.uuid4().hex}"
_BODY = base64.b64encode(b"openssh-key-v1\0" + CANARY_SSH.encode()).decode()
SSH_KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    + "\n".join(_BODY[i : i + 64] for i in range(0, len(_BODY), 64))
    + "\n-----END OPENSSH PRIVATE KEY-----\n"
)
KNOWN_HOSTS = "git.invalid ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFubalaKnownHostsFixture"

# the raw canaries, the base64 of the ssh canary and the PEM body as written
NEEDLES = (CANARY_TOKEN, CANARY_SSH, base64.b64encode(CANARY_SSH.encode()).decode(), _BODY)

SINKS = ("api", "sse", "log", "notes", "worklog", "prompts", "verify_env", "refs_tar")


def _text(value) -> str:
    if isinstance(value, bytes):
        return value.decode("latin-1")
    if isinstance(value, str):
        return value
    return json.dumps(value, default=str)


def find_leaks(captures: dict) -> set[str]:
    """The sinks whose captured content holds any canary."""
    return {
        sink for sink in SINKS if any(needle in _text(captures.get(sink, "")) for needle in NEEDLES)
    }


def sh(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(path, name):
    (path / name).write_text(name)
    sh(path, "add", "-A")
    sh(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", name)


def wait_status(client, sid, want, timeout=90.0):
    deadline = time.time() + timeout
    cur = None
    while time.time() < deadline:
        cur = client.get(f"/api/v1/stories/{sid}").json()
        if cur["status"] in want:
            return cur
        time.sleep(0.05)
    pytest.fail(f"never reached {want}; last: {cur and cur['status']} {cur and cur.get('error')}")


@pytest.mark.usefixtures("stub_proof")
def test_no_canary_in_any_sink(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "canary.db"))
    for name in ("GIT_ASKPASS", "GIT_SSH_COMMAND"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("app.runner.config_data_dir", lambda: tmp_path / "data")
    monkeypatch.setattr(refs, "refs_base", lambda: tmp_path / "data" / "refs")

    # ref repo (token) and primary repo (ssh key): file:// remotes with one commit
    ref_remote = tmp_path / "canref-remote"
    ref_remote.mkdir()
    sh(ref_remote, "init", "-q", "-b", "main")
    commit(ref_remote, "ref.txt")
    root = tmp_path / "project"
    root.mkdir()
    sh(root, "init", "-q", "-b", "main")
    commit(root, "README.md")
    bare = tmp_path / "primary.git"
    sh(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    sh(root, "remote", "add", "origin", str(bare))
    sh(root, "push", "-q", "origin", "HEAD:refs/heads/main")

    # the coder round runs on the fake CLI; the app gateway stays the default
    cli_log = use_script_fake(tmp_path, monkeypatch, TakeInGW())

    captures: dict = {sink: [] for sink in SINKS}
    caplog.set_level(logging.DEBUG)

    real_publish = bus.publish

    def publish(kind, data):
        captures["sse"].append({"kind": kind, "data": data})
        return real_publish(kind, data)

    monkeypatch.setattr(bus, "publish", publish)

    real_cleanup = refs.cleanup

    def cleanup(story_id, engine=None):
        staged = refs.refs_base() / story_id
        if staged.is_dir():
            captures["refs_tar"].append(refs.tar_bytes(staged))
        return real_cleanup(story_id, engine)

    monkeypatch.setattr(refs, "cleanup", cleanup)

    verify_env = tmp_path / "verify_env.txt"
    with TestClient(create_app()) as client:
        real_request = client.request

        def request(method, url, *args, **kwargs):
            res = real_request(method, url, *args, **kwargs)
            if str(url).startswith("/api/v1"):
                captures["api"].append(res.text)  # responses only, never request bodies
            return res

        client.request = request

        gateway = client.app.state.gateway
        real_stream = gateway.stream_chat

        gateway_prompts: list = []

        def stream_chat(*, model, messages, **kw):
            captures["prompts"].append(messages)
            gateway_prompts.append(_text(messages[-1].get("content")))
            return real_stream(model=model, messages=messages, **kw)

        gateway.stream_chat = stream_chat

        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": str(root),
                "write_tools_enabled": True,
                "default_model": "echo/dev",
            },
        )
        # file:// is not an accepted clone_url on the API: insert the rows
        with Session(client.app.state.engine) as db:
            ref_row = Repo(name="canref", clone_url=f"file://{ref_remote}")
            primary = Repo(
                name="primary",
                clone_url=f"file://{bare}",
                default_branch="main",
                write_allowed=True,
            )
            db.add(ref_row)
            db.add(primary)
            db.commit()
            ref_id, primary_id = ref_row.id, primary.id
        res = client.post(f"/api/v1/repos/{ref_id}/credentials", json={"token": CANARY_TOKEN})
        assert res.status_code == 200, res.text
        res = client.post(
            f"/api/v1/repos/{primary_id}/credentials",
            json={"ssh_private_key": SSH_KEY, "known_hosts": KNOWN_HOSTS},
        )
        assert res.status_code == 200, res.text

        project = client.post(
            "/api/v1/projects",
            json={
                "name": "p",
                "root": str(root),
                "delivery": "push",
                "verify_command": f"env > {verify_env}",
            },
        ).json()
        with Session(client.app.state.engine) as db:
            row = db.get(Project, project["id"])
            row.primary_repo_id = primary_id
            db.add(row)
            db.commit()

        sid = client.post(
            "/api/v1/stories",
            json={
                "title": "canary",
                "project_id": project["id"],
                "refs": ["repo:canref"],
                "execution": "headless",
                "model": "echo/dev",
            },
        ).json()["id"]
        client.post(f"/api/v1/stories/{sid}/queue")
        spec = wait_status(client, sid, ("human_review", "failed"))
        assert spec["status"] == "human_review", spec.get("error")
        client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        code = wait_status(client, sid, ("human_review", "failed", "done"))
        assert code["status"] == "human_review", code.get("error")
        final = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"}).json()
        assert final.get("status") == "done", final
        detail = client.get(f"/api/v1/stories/{sid}").json()

        with Session(client.app.state.engine) as db:
            captures["notes"] = [
                n.body for n in db.exec(select(StoryNote).where(StoryNote.story_id == sid))
            ]
            captures["worklog"] = [
                [e.kind, e.data]
                for e in db.exec(select(StoryEvent).where(StoryEvent.story_id == sid))
            ]

    # the push reached the primary's bare remote
    assert sh(bare, "rev-parse", "--verify", f"refs/heads/fubala/{sid}")
    assert detail["status"] == "done"

    # the coder round ran on the CLI: no gateway saw a coder prompt, and the
    # sweep still covers the CLI's coder prompt
    assert cli_calls(cli_log, "code")
    assert gateway_prompts
    assert not [
        p for p in gateway_prompts
        if "=== CODE REQUEST ===" in p or "=== FIX REQUEST ===" in p
    ]
    captures["prompts"] += [
        [{"role": "user", "content": p}] for p in cli_prompts(cli_log)
    ]

    captures["log"] = [r.getMessage() for r in caplog.records] + [caplog.text]
    assert verify_env.exists(), "verify command never ran"
    captures["verify_env"] = verify_env.read_text()

    # the sweep is not vacuous: every sink saw something
    for sink in SINKS:
        assert captures[sink], f"sink {sink} captured nothing"
    assert any("canref" in _text(m) for m in captures["prompts"]), "refs never reached a prompt"
    assert find_leaks(captures) == set()

    environ = _text(dict(os.environ))
    assert not any(needle in environ for needle in NEEDLES)
    assert "GIT_ASKPASS" not in os.environ and "GIT_SSH_COMMAND" not in os.environ


def _clean() -> dict:
    return {
        "api": ['{"has_credentials": true, "cred_kind": "token"}'],
        "sse": [{"kind": "story", "data": {"story": {"id": "s"}}}],
        "log": ["INFO app: started"],
        "notes": ["refs staged: repo:canref @ abc"],
        "worklog": [["status", "{}"]],
        "prompts": [[{"role": "user", "content": "=== SPEC REQUEST ==="}]],
        "verify_env": "PATH=/usr/bin\n",
        "refs_tar": b"repo/canref/ref.txt\x00ref.txt",
    }


def test_clean_captures_have_no_leaks():
    assert find_leaks(_clean()) == set()


@pytest.mark.parametrize("needle", NEEDLES, ids=("token", "ssh", "ssh-b64", "ssh-body"))
@pytest.mark.parametrize("sink", SINKS)
def test_find_leaks_catches_a_canary_in_exactly_that_sink(sink, needle):
    captures = _clean()
    if sink == "verify_env":
        captures[sink] += f"X={needle}\n"
    elif sink == "refs_tar":
        captures[sink] += needle.encode()
    else:
        captures[sink] = [*captures[sink], needle]
    assert find_leaks(captures) == {sink}
