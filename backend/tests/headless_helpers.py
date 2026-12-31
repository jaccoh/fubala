"""Shared fake-claude helpers for the headless test files.

The fake `claude` wrapper, repo / status-wait helpers and the headless
client fixture builder live here so test files can share them.
"""

import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from conftest import MINIMAL_SPEC, FakeGateway

HERE = Path(__file__).parent
FAKE_SCRIPT = HERE / "headless_fake_claude.py"

# The one limit for waits on a story: high enough for a full node, and below the
# per-test timeout in pyproject.toml.
WAIT_LIMIT_S = 180


def install_fake_claude(
    tmp_path: Path, mode: str, *, env: dict[str, str] | None = None
) -> Path:
    """Put an executable `claude` on a fresh bindir; returns the bindir.

    The mode (and any extra env) is baked into the wrapper (not ambient env)
    so tests running in the same process can never see each other's mode —
    and, critically, because the headless child env is a CLOSED contract
    (PATH/HOME/TMPDIR + ANTHROPIC_* only): an ambient FAKE_* var would never
    reach the child, silently skipping the assertion it drives.
    """
    bindir = tmp_path / f"bin-{mode}-{len(env or {})}"
    bindir.mkdir(exist_ok=True)
    script = bindir / "claude"
    lines = [
        "#!/usr/bin/env python3",
        "import runpy, sys",
        "sys.argv[0] = 'claude'",
        f"__import__('os').environ['FAKE_CLAUDE_MODE'] = {mode!r}",
    ]
    for key, value in (env or {}).items():
        lines.append(f"__import__('os').environ[{key!r}] = {value!r}")
    lines.append(f"runpy.run_path({str(FAKE_SCRIPT)!r}, run_name='__main__')")
    script.write_text("\n".join(lines) + "\n")
    script.chmod(0o755)
    return bindir


class on_path:
    """`with on_path(bindir):` — bindir first on PATH for the block."""

    def __init__(self, bindir: Path):
        self.bindir = bindir
        self._mp = pytest.MonkeyPatch()

    def __enter__(self):
        self._mp.setenv("PATH", f"{self.bindir}{os.pathsep}{os.environ.get('PATH', '')}")
        return self._mp

    def __exit__(self, *exc):
        self._mp.undo()


def _init_repo(tmp_path: Path) -> str:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "README.md").write_text("# demo\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
        cwd=repo,
        check=True,
    )
    return str(repo)


def wait_for_status(client, story_id: str, want, timeout: float = WAIT_LIMIT_S) -> dict:
    """Poll until the story has one of the statuses in `want`; returns its detail."""
    wants = {want} if isinstance(want, str) else set(want)
    deadline = time.monotonic() + timeout
    while True:
        story = client.get(f"/api/v1/stories/{story_id}").json()
        if story.get("status") in wants:
            return story
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    events = [(e["kind"], e["data"]) for e in story.get("events", [])[-3:]]
    pytest.fail(
        f"story never reached {sorted(wants)} within {timeout}s; "
        f"last status: {story.get('status')}; error: {story.get('error')}; "
        f"last events: {events}"
    )


def wait_for_condition(predicate, what: str, timeout: float = WAIT_LIMIT_S):
    """Poll until `predicate()` is truthy and return that result."""
    deadline = time.monotonic() + timeout
    while True:
        result = predicate()
        if result:
            return result
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    pytest.fail(f"timed out after {timeout}s waiting for {what}")


def wait_for_park(marker: Path, timeout: float = 30.0) -> int:
    """Block until the parked fake wrote its pid to `marker`; return the pid."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            text = marker.read_text().strip()
        except OSError:
            text = ""
        if text.isdigit():
            return int(text)
        time.sleep(0.05)
    pytest.fail(f"fake claude never parked (no pid in {marker})")


def wait_pid_gone(pid: int, timeout: float = 15.0) -> None:
    """Block until `pid` is dead (a zombie counts as dead, as in
    test_proc_groups._pid_alive)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            raw = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            return
        rest = raw[raw.rfind(")") + 1 :].split()
        if not rest or rest[0] == "Z":
            return
        time.sleep(0.05)
    pytest.fail(f"pid {pid} still alive {timeout}s after cancel")


class ApprovingGateway(FakeGateway):
    """FakeGateway, but every review ends in a parsable APPROVED verdict.

    CODE always runs on the fake CLI (`execution='headless'`); the gateway
    serves only the spec, AI-review and code-review phases, and those
    verdicts must parse. A pump CODE stage reaching it fails loudly.
    """

    def __init__(self):
        super().__init__()
        self.coded = False

    async def stream_chat(
        self, *, model, messages, tools=None, max_output_tokens=None, effort=None
    ):
        from app.providers import Delta, Usage

        self.calls.append({"model": model, "messages": messages, "effort": effort})
        last = messages[-1].get("content") if messages else ""
        if isinstance(last, str) and last.startswith("=== SPEC REQUEST ==="):
            yield Delta(text=MINIMAL_SPEC)
        elif isinstance(last, str) and last.startswith("=== CODE REQUEST ==="):
            raise AssertionError(
                "a pump CODE stage reached the gateway: the test must use "
                "execution='headless'"
            )
        else:
            yield Delta(text="looks good\n\nVERDICT: APPROVED")
        yield Usage(prompt_tokens=3, completion_tokens=5)


def _headless_client(
    tmp_path, monkeypatch, gateway, mode="ok", *, fake_env=None, app_gateway=None,
    **settings
):
    # the fake CLI's mode (and any test hooks) are baked into the wrapper:
    # the headless child env is a closed contract, so ambient env can never
    # reach the child (an ambient marker would silently skip the assertion)
    bindir = install_fake_claude(tmp_path, mode, env=fake_env or {})
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_CLAUDE_MODE", mode)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / f"headless-{mode}.db"))
    from fastapi.testclient import TestClient

    from app.main import create_app

    app = create_app(gateway=app_gateway or ApprovingGateway())
    client = TestClient(app)
    client.__enter__()
    # the runner refuses to CODE without an app-level project_root (the
    # project's own root only overrides it); write_tools gates execution
    repo = _init_repo(tmp_path / "app-root")
    body = {
        "story_poll_interval": 0.05,
        "write_tools_enabled": True,
        "project_root": repo,
        "default_model": "echo/dev",
        # the spec tests fake `_spawn`; the streaming spawn is tested on its own
        "spec_token_ceiling": 0,
    }
    body.update(settings)
    client.patch("/api/v1/settings", json=body)
    return client


class TakeInGW:
    """App gateway for the stale-base (take-in-main) scenarios.

    Answers only the spec, AI review and code review phases (anything else
    gets "ack"); the code, fix, conflict and reject-retry rounds run through
    the fake CLI in `script` mode (see `use_script_fake`). Routes by prompt
    marker, not a call counter, because a rejected story's rerun interleaves
    the phases unpredictably. The prompts it saw are in `self.prompts`.
    """

    def __init__(
        self,
        write_path: str = "feature.py",
        write_content: str = "X = 1\n",
        rewrite_content: str | None = None,
        extra_env: dict | None = None,
    ):
        self.extra_env = extra_env or {}
        self.write_path = write_path
        self.write_content = write_content
        # what a RERUN's code round writes into the same file: None keeps
        # every round byte-identical (the trivial case); a different string
        # is what a real retried story does
        self.rewrite_content = rewrite_content
        self.calls = 0
        self.prompts: list[str] = []

    def script_env(self) -> dict[str, str]:
        """The fake CLI's `script` env for what the code rounds write."""
        env = {
            "FAKE_CLAUDE_WRITE_PATH": self.write_path,
            "FAKE_CLAUDE_WRITE_CONTENT": self.write_content,
        }
        if self.rewrite_content is not None:
            env["FAKE_CLAUDE_REWRITE_CONTENT"] = self.rewrite_content
        return {**env, **self.extra_env}

    async def stream_chat(
        self, *, model, messages, tools=None, max_output_tokens=None
    ):
        from app.providers import Delta as D
        from app.providers import Usage as U

        self.calls += 1
        self.prompts.append(prompt := (messages[-1].get("content") or ""))
        if prompt.startswith(("=== CODE REVIEW REQUEST", "=== AI REVIEW REQUEST")):
            yield D(text="VERDICT: APPROVED")
        elif prompt.startswith("=== SPEC REQUEST"):
            yield D(text=MINIMAL_SPEC)
        else:
            yield D(text="ack")
        yield U(prompt_tokens=1, completion_tokens=1)


class NoOpRetryGW(TakeInGW):
    """Every coder round writes byte-identical content, so a post-reject
    rerun commits nothing: the definition of a silently-ignored no-op."""

    def __init__(self):
        super().__init__(write_path="feature.py", write_content="X = 1\n")


class RecoveringRetryGW(TakeInGW):
    """The first coder round writes the file; the post-reject retry is the
    ONLY round that writes new content, so the rerun lands exactly one new
    commit."""

    def __init__(self):
        super().__init__(
            write_path="feature.py",
            write_content="X = 1\n",
            rewrite_content="X = 2  # addressed the reject\n",
        )


class ReasonedRetryGW(TakeInGW):
    """A retry round that reacts to the human's reasons with real code."""

    def script_env(self) -> dict[str, str]:
        return {**super().script_env(), "FAKE_CLAUDE_RETRY_CONTENT": "X = 3  # retry\n"}


def use_script_fake(tmp_path: Path, monkeypatch, gw) -> Path:  # noqa: ANN001
    """Install the `script` fake claude for `gw` first on PATH; returns the
    prompt log (read it with `cli_prompts`)."""
    log = tmp_path / "cli-prompts.jsonl"
    env = {**gw.script_env(), "FAKE_CLAUDE_PROMPT_LOG": str(log)}
    bindir = install_fake_claude(tmp_path, "script", env=env)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    return log


def cli_calls(log: Path, kind: str | None = None) -> list[dict]:
    """Whole rows the fake CLI logged ({kind, prompt, max_turns, model,
    system_prompt}), oldest
    first; `kind` filters on code|fix|conflict|reject_retry|other."""
    if not log.exists():
        return []
    rows = [json.loads(line) for line in log.read_text().splitlines() if line]
    return [r for r in rows if kind is None or r["kind"] == kind]


def cli_prompts(log: Path, kind: str | None = None) -> list[str]:
    """Prompts the fake CLI logged, oldest first; `kind` filters on
    code|fix|conflict|reject_retry|other."""
    return [r["prompt"] for r in cli_calls(log, kind)]


def _takein_story_to_review_gate(client, repo, title, verify_command):  # noqa: ANN001
    """Queue -> spec -> human review -> approve -> first coder round -> human
    review. The story returns with its worktree based on the repo's current
    HEAD and its work committed on the story branch."""
    client.patch("/api/v1/settings", json={
        "story_poll_interval": 0.05,
        "project_root": repo,
        "write_tools_enabled": True,
        "verify_command": verify_command,
        "default_model": "echo/dev",
    })
    sid = client.post(
        "/api/v1/stories", json={"title": title, "execution": "headless"}
    ).json()["id"]
    client.post(f"/api/v1/stories/{sid}/queue")
    cur = wait_for_status(client, sid, ("human_review", "failed"))
    assert cur["status"] == "human_review", cur.get("error")
    client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
    cur = wait_for_status(client, sid, ("human_review", "failed", "done"))
    assert cur["status"] == "human_review", cur.get("error")
    return sid
