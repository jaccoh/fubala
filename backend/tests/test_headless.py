"""Headless Claude Code CODE-executor: contract and outcomes.

All subprocess work goes through the fake `claude` script (see
headless_fake_claude.py): no network, no real CLI, no real provider key.
Code rounds run on the fake CLI; spec and review run on the app gateway.

Race: the live scheduler re-picked the unrecognized-model story between
clear_provider_hold and _re_execute and moved its hold. Fix: stop the runner
first. 30/30: cd backend && for i in $(seq 30); do uv run pytest -q -n 4
tests/test_headless.py tests/test_unland_per_pr.py tests/test_retention.py || break; done
"""

import asyncio
import json
import os
import re
import subprocess
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from headless_helpers import (  # noqa: F401  (re-exported for the other headless test files)
    FAKE_SCRIPT,
    HERE,
    ApprovingGateway,
    TakeInGW,
    _headless_client,
    _init_repo,
    cli_calls,
    install_fake_claude,
    on_path,
    use_script_fake,
    wait_for_condition,
    wait_for_status,
)

from app import headless as hx
from app.headless import HeadlessConfig

# the key the fake provider carries; must appear in NO event/log/note
SECRET_KEY = "sk-zai-test-do-not-leak"


def make_config(**kw) -> HeadlessConfig:
    base = dict(
        base_url="https://api.z.ai/api/anthropic",
        api_key=SECRET_KEY,
        model="zai/glm-5.3",
        max_turns=40,
        timeout_seconds=30.0,
    )
    base.update(kw)
    return HeadlessConfig(**base)


def _events(client, story_id: str, kind: str | None = None) -> list[dict]:
    detail = client.get(f"/api/v1/stories/{story_id}").json()
    out = []
    for e in detail.get("events", []):
        if kind and e.get("kind") != kind:
            continue
        try:
            data = json.loads(e.get("data") or "{}")
        except ValueError:
            data = {}
        out.append({"kind": e.get("kind"), "data": data, "raw": e.get("data") or ""})
    return out


def _notes(client, story_id: str) -> list[dict]:
    detail = client.get(f"/api/v1/stories/{story_id}").json()
    return detail.get("notes", [])


def _seed_provider(client, key: str = SECRET_KEY) -> str:
    """Key the seeded zai-plan provider and add glm-5.3; returns the echo model:
    the app gateway answers spec and reviews only for non-CLI providers."""
    res = client.post("/api/v1/providers/zai-plan/key", json={"key": key})
    assert res.status_code in (200, 201, 204), res.text
    res = client.post("/api/v1/providers/zai-plan/models", json={"model_id": "glm-5.3"})
    assert res.status_code in (200, 201, 409), res.text
    return "echo/dev"


def _no_key_anywhere(client, story_id: str, key: str = SECRET_KEY) -> None:
    detail = client.get(f"/api/v1/stories/{story_id}").json()
    assert key not in json.dumps(detail), "provider key leaked into the story payload"
    for e in _events(client, story_id):
        assert key not in e["raw"], "provider key leaked into an event"
    for n in _notes(client, story_id):
        assert key not in json.dumps(n), "provider key leaked into a note"


# ---- unit: child env, prompt, mapping -------------------------------------


def test_child_env_is_the_closed_contract(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", "/tmp/should-not-ride-along.db")
    monkeypatch.setenv("ZAI_API_KEY", SECRET_KEY)
    bindir = install_fake_claude(tmp_path, "ok")
    with on_path(bindir):
        child = hx._child_env(make_config())
    assert child["ANTHROPIC_BASE_URL"] == "https://api.z.ai/api/anthropic"
    assert child["ANTHROPIC_AUTH_TOKEN"] == SECRET_KEY
    assert child["ANTHROPIC_MODEL"] == "glm-5.3"
    assert child["ANTHROPIC_SMALL_FAST_MODEL"].endswith("flash")
    assert child["API_TIMEOUT_MS"] == "3000000" == str(hx.API_TIMEOUT_MS)
    assert child["DISABLE_TELEMETRY"] == "1"
    assert child["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    # closed contract: nothing else from the parent rides along
    assert "FUBALA_DATABASE_PATH" not in child
    assert "ZAI_API_KEY" not in child
    assert {"PATH", "HOME"} <= set(child)


def test_timeout_bounds_and_api_timeout_ordering():
    assert hx.HEADLESS_TIMEOUT_DEFAULT == 2400.0
    assert hx.HEADLESS_TIMEOUT_MIN == 30.0
    assert hx.HEADLESS_TIMEOUT_MAX == 7200.0
    # spec-pinned values; our killpg bounds the child regardless
    assert hx.API_TIMEOUT_MS == 3000000


def test_flash_model_resolution():
    assert hx.flash_model_for(make_config()) in ("glm-flash", "flash")
    assert hx.flash_model_for(make_config(small_fast_model="zai/glm-flash")) == "glm-flash"
    assert hx.flash_model_for(make_config(model="glm-5.3")) == "flash"
    assert hx.strip_provider_prefix("zai/glm-5.3") == "glm-5.3"
    assert hx.strip_provider_prefix("glm-5.3") == "glm-5.3"


def test_prompt_shape_and_tool_neutral_rules():
    prompt = hx.build_prompt(
        title="Add the thing",
        spec="## Goal\nDo it.",
        feedback="tests were missing",
        human_reasons=["no error handling"],
        test_command="sh tools/test.sh",
        verify_command="make test",
    )
    assert prompt.startswith("=== CODE REQUEST ===")
    assert "# Story: Add the thing" in prompt
    assert "## Spec to implement" in prompt
    assert "## Previous attempt feedback (fix this too)" in prompt
    assert "tests were missing" in prompt
    assert "no error handling" in prompt
    assert "sh tools/test.sh" in prompt
    assert "make test" in prompt
    # tool-neutral rules, verbatim in spirit
    for phrase in (
        "Do not commit",
        "full verify",
        "scratch files",
        "test command",
    ):
        assert phrase in prompt, f"missing rule phrase: {phrase}"


def test_ok_outcome(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    with on_path(install_fake_claude(tmp_path, "ok")):
        out = hx.run_code_stage(story_id="s1", worktree=wt, prompt="go", config=make_config())
    assert out.outcome == "ok"
    assert out.num_turns == 3
    assert isinstance(out.duration_ms, int) and out.duration_ms >= 0
    assert out.usage["input_tokens"] == 120
    assert out.usage["cache_read_input_tokens"] == 200
    assert "feature.py" in (out.summary or "")
    assert (wt / "feature.py").exists()
    assert SECRET_KEY not in (out.summary or "")


def test_delivered_prompt_carries_the_tool_neutral_rules(tmp_path, monkeypatch):
    """The blocker: the runner must actually DELIVER the rules, and a test
    must assert the prompt that reaches the CLI's argv — not only that
    `build_prompt` can build one."""
    # a pump-shaped CODE REQUEST: TESTS block (tool-specific) + spec
    pump_prompt = "\n".join(
        [
            "=== CODE REQUEST ===",
            "# Story: Add feature",
            "## Spec to implement",
            "## Goal\nDo it.",
            "=== TESTS ===",
            "This project's test command is: `make test`",
            "Run it with the run_tests tool (no permission request needed); pass "
            "`paths` (e.g. ['tests/test_x.py']) to run individual files, omit it "
            "for the full suite.",
        ]
    )
    delivered = hx.with_rules(pump_prompt, test_command="make test", verify_command="make verify")
    # the pump-only tool instructions are gone; only tool-neutral rules stay
    assert "run_tests tool" not in delivered
    assert "=== TESTS ===" not in delivered
    assert "make test" in delivered
    assert "make verify" in delivered
    assert "sh tools/test.sh <paths>" in delivered
    for phrase in (
        "Do not commit",
        "full verify",
        "scratch files",
    ):
        assert phrase in delivered
    # the CODE REQUEST body survives untouched
    assert delivered.startswith("=== CODE REQUEST ===")
    assert "## Spec to implement" in delivered
    assert "## Goal\nDo it." in delivered
    # idempotent: a second pass must not duplicate the rules
    assert hx.with_rules(delivered, test_command="make test") == delivered
    assert delivered.count("## Rules") == 1


def test_delivered_prompt_in_child_argv(tmp_path, monkeypatch):
    """End-to-end: the prompt the CLI receives (its argv) carries the rules —
    proves the runner->headless wiring, not just the helper."""
    wt = tmp_path / "wt"
    wt.mkdir()
    capture = tmp_path / "argv.txt"
    bindir = install_fake_claude(
        tmp_path, "capture", env={"FAKE_CLAUDE_CAPTURE": str(capture)}
    )
    with on_path(bindir):
        out = hx.run_code_stage(
            story_id="argv1",
            worktree=wt,
            prompt=hx.with_rules(
                "=== CODE REQUEST ===\n## Spec to implement\n## Goal\nDo it.",
                test_command="make test",
                verify_command="make verify",
            ),
            config=make_config(),
        )
    assert out.outcome == "ok"
    argv = capture.read_text()
    prompt = Path(f"{capture}.prompt").read_text()
    assert "sh tools/test.sh <paths>" in prompt
    assert "Do not commit" in prompt
    assert "--max-turns" in argv and "bypassPermissions" in argv
    # the child never sees the pump's tool instructions
    assert "run_tests tool" not in prompt


def test_crash_outcome(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    with on_path(install_fake_claude(tmp_path, "crash")):
        out = hx.run_code_stage(story_id="s2", worktree=wt, prompt="go", config=make_config())
    assert out.outcome == "fix"
    assert out.exit_code == 3
    assert "claude crashed while planning edits" in (out.reason or "")


def test_rate_limit_is_transient(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    with on_path(install_fake_claude(tmp_path, "ratelimit")):
        out = hx.run_code_stage(story_id="s3", worktree=wt, prompt="go", config=make_config())
    assert out.outcome == "transient"
    assert out.exit_code == 1
    assert "rate limit" in (out.reason or "")


# the recorded stdout line of the 26 Oct incident: exit 1, empty stderr, the
# 429/usage limit living only in an isApiErrorMessage stream event. z.ai
# states the reset in its own zone (UTC+8): 19:29:59 there = 11:29:59Z.
RECORDED_STREAM_LIMIT_TEXT = (
    "API Error: 429 "
    '{"type":"error","error":{"type":"rate_limit_error","code":"1308",'
    '"message":"[1308][Usage limit reached for 5 hour. '
    'Your limit will reset at 2026-10-26 19:29:59]"}}'
)
RECORDED_STREAM_LIMIT_LINE = json.dumps(
    {
        "type": "assistant",
        "isApiErrorMessage": True,
        "message": {"content": [{"type": "text", "text": RECORDED_STREAM_LIMIT_TEXT}]},
    }
)


def test_stream_usage_limit_line_is_transient_with_reset(tmp_path):
    """Feeding the exact recorded line: the run is transient (never a fix),
    the reset is read in the provider's zone and the reason names the limit."""
    wt = tmp_path / "wt"
    wt.mkdir()
    bindir = install_fake_claude(
        tmp_path,
        "streamlimit",
        env={"FAKE_CLAUDE_RESET_AT": "2026-10-26 19:29:59"},
    )
    with on_path(bindir):
        out = hx.run_code_stage(
            story_id="s-sl",
            worktree=wt,
            prompt="go",
            config=make_config(limit_reset_tz="Asia/Shanghai"),
        )
    assert out.outcome == "transient"
    assert out.exit_code == 1
    assert out.limit_note == "Usage limit reached for 5 hour"
    assert out.limit_reset_at == datetime(2026, 10, 26, 11, 29, 59, tzinfo=UTC)
    assert "rate limit" in (out.reason or "")
    assert "Usage limit reached for 5 hour" in (out.reason or "")
    assert "11:29:59" in (out.reason or "")


def test_stream_rate_limit_needs_the_error_flag_and_a_marker():
    # ordinary assistant text quoting an API error: never a requeue
    quoted = {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "text", "text": "the API said 429 rate_limit_error once"}
            ]
        },
    }
    # flagged as an API error but no limit marker
    flagged_plain = {
        "type": "assistant",
        "isApiErrorMessage": True,
        "message": {"content": [{"type": "text", "text": "overloaded provider"}]},
    }
    assert hx.stream_rate_limit([quoted]) is None
    assert hx.stream_rate_limit([flagged_plain]) is None
    real = json.loads(RECORDED_STREAM_LIMIT_LINE)
    note, reset = hx.stream_rate_limit([real], tz="Asia/Shanghai")
    assert note == "Usage limit reached for 5 hour"
    assert reset == datetime(2026, 10, 26, 11, 29, 59, tzinfo=UTC)


def test_silent_exit1_is_a_fix(tmp_path):
    """Exit 1 with no stream evidence and no stderr fails as today — the
    stream-limit requeue must not swallow real failures."""
    wt = tmp_path / "wt"
    wt.mkdir()
    with on_path(install_fake_claude(tmp_path, "exit1")):
        out = hx.run_code_stage(story_id="s-e1", worktree=wt, prompt="go", config=make_config())
    assert out.outcome == "fix"
    assert out.exit_code == 1
    assert out.fail_kind == "headless_crash"
    reason = out.reason or ""
    assert reason.startswith("headless exit 1: no result event; ran ")
    assert "; exited 20" in reason
    assert "; tool calls 0; " in reason
    assert reason.endswith("; no stream events; stderr empty")
    assert "(no stderr)" not in reason


def test_max_turns_cap_is_failure(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    with on_path(install_fake_claude(tmp_path, "turns")):
        out = hx.run_code_stage(
            story_id="s4", worktree=wt, prompt="go", config=make_config(max_turns=5)
        )
    assert out.outcome == "fix"
    assert out.num_turns == 5
    assert "max-turns" in (out.reason or "")


def test_missing_binary_is_a_fix(tmp_path, monkeypatch):
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    # on_path only PREPENDS the dir, and the image now ships a real CLI
    # (/opt/claude-code/bin/claude): a real binary further down PATH would be
    # launched and hang until the headless timeout. A PATH with nothing on
    # it is the only faithful "binary missing" world.
    monkeypatch.setenv("PATH", str(empty))
    out = hx.run_code_stage(story_id="s5", worktree=tmp_path, prompt="go", config=make_config())
    assert out.outcome == "fix"
    assert "not found" in (out.reason or "")


def test_timeout_kills_process_group(tmp_path):
    marker = tmp_path / "child.pid"
    wt = tmp_path / "wt"
    wt.mkdir()
    started = time.monotonic()
    bindir = install_fake_claude(
        tmp_path, "sleep", env={"FAKE_CLAUDE_SLEEP_MARKER": str(marker)}
    )
    with on_path(bindir):
        out = hx.run_code_stage(
            story_id="s6",
            worktree=wt,
            prompt="go",
            config=make_config(timeout_seconds=1.5),
        )
    assert out.outcome == "fix"
    assert out.timed_out is True
    assert out.reason == "headless timeout"
    # not a wait: upper bound proving the 1.5s headless timeout fired promptly
    assert time.monotonic() - started < 30, "killpg must reap the group promptly"

    def alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False

    if marker.exists():
        child_pid = int(marker.read_text().strip())
        # not a pipeline wait: grace window for the OS to reap the killed child
        deadline = time.monotonic() + 10
        while alive(child_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not alive(child_pid), "the child survived killpg"


def test_echoed_key_is_redacted_from_the_final_text(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    with on_path(install_fake_claude(tmp_path, "echokey")):
        out = hx.run_code_stage(story_id="s7", worktree=wt, prompt="go", config=make_config())
    assert out.outcome == "ok"
    assert SECRET_KEY not in (out.summary or "")
    assert "[REDACTED" in (out.summary or "")


def test_config_dir_is_fresh_and_removed(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    bindir = install_fake_claude(tmp_path, "ok")
    seen: list[str] = []
    real_popen = subprocess.Popen

    def spy(argv, **kw):
        seen.append(kw["env"]["CLAUDE_CONFIG_DIR"])
        return real_popen(argv, **kw)

    with on_path(bindir) as mp:
        mp.setattr(hx.subprocess, "Popen", spy)
        hx.run_code_stage(story_id="s8", worktree=wt, prompt="go", config=make_config())
        hx.run_code_stage(story_id="s9", worktree=wt, prompt="go", config=make_config())
    assert len(seen) == 2 and seen[0] != seen[1], "config dir must be fresh per run"
    for d in seen:
        assert not Path(d).exists(), "config dir must be removed after the run"
    assert all(d.startswith(str(wt)) is False for d in seen)


# ---- live watch / rework: stream relay, transcript, never-ask, denials ----


def test_stream_events_are_relayed_in_order(tmp_path):
    """LIVE WATCH: each stream line becomes a relay payload, in order."""
    wt = tmp_path / "wt"
    wt.mkdir()
    seen: list[dict] = []
    with on_path(install_fake_claude(tmp_path, "ok")):
        out = hx.run_code_stage(
            story_id="s10",
            worktree=wt,
            prompt="go",
            config=make_config(),
            on_event=seen.append,
        )
    assert out.outcome == "ok"
    kinds = [(e.get("type"), e.get("tool")) for e in seen]
    # assistant text -> tool_use -> tool_result -> assistant text, in order
    assert kinds == [
        ("assistant", None),
        ("tool_use", "Write"),
        ("tool_result", None),
        ("assistant", None),
    ]
    assert "Implementing the spec" in seen[0]["text"]
    assert seen[1]["input"] == "feature.py"
    assert seen[2]["status"] == "ok" and seen[2]["chars"] == len("wrote 20 bytes")
    # num_turns / usage / duration come from the stream's final result event
    assert out.num_turns == 3
    assert out.usage["input_tokens"] == 120
    assert out.usage["cache_read_input_tokens"] == 200
    assert isinstance(out.duration_ms, int)


def test_stream_relay_redacts_the_key(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    seen: list[dict] = []
    with on_path(install_fake_claude(tmp_path, "echokey")):
        out = hx.run_code_stage(
            story_id="s11",
            worktree=wt,
            prompt="go",
            config=make_config(),
            on_event=seen.append,
        )
    assert out.outcome == "ok"
    assert seen and seen[0]["type"] == "assistant"
    assert SECRET_KEY not in json.dumps(seen), "key leaked into a relayed stream event"
    assert SECRET_KEY not in (out.summary or "")


def test_missing_result_event_is_a_failure(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    with on_path(install_fake_claude(tmp_path, "noresult")):
        out = hx.run_code_stage(story_id="s12", worktree=wt, prompt="go", config=make_config())
    assert out.outcome == "fix"
    assert "without a result event" in (out.reason or "")


def test_transcript_is_copied_and_redacted(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    artifacts = tmp_path / "artifacts"
    with on_path(install_fake_claude(tmp_path, "ok")):
        out = hx.run_code_stage(
            story_id="s13",
            worktree=wt,
            prompt="go",
            config=make_config(artifacts_dir=str(artifacts)),
        )
    assert out.outcome == "ok"
    assert out.transcript_path
    kept = Path(out.transcript_path)
    assert kept.is_file(), "the transcript artifact must survive the run"
    assert kept.parent == artifacts / "headless" / "s13"
    body = kept.read_text()
    assert '"type": "user"' in body
    # the fake's transcript embeds the auth token; the kept copy must not
    assert SECRET_KEY not in body, "key leaked into the kept transcript"
    assert "[REDACTED" in body


def test_transcript_survives_a_crash(tmp_path):
    """Even a failing run keeps whatever transcript the child managed to
    write — that is exactly the run a human wants to inspect."""
    wt = tmp_path / "wt"
    wt.mkdir()
    artifacts = tmp_path / "artifacts"
    with on_path(install_fake_claude(tmp_path, "crash")):
        out = hx.run_code_stage(
            story_id="s14",
            worktree=wt,
            prompt="go",
            config=make_config(artifacts_dir=str(artifacts)),
        )
    assert out.outcome == "fix"
    assert out.transcript_path and Path(out.transcript_path).is_file()


def test_disallowed_tools_argument_is_present(tmp_path):
    """NEVER ASK: the child must never reach for AskUserQuestion."""
    wt = tmp_path / "wt"
    wt.mkdir()
    capture = tmp_path / "argv.txt"
    bindir = install_fake_claude(
        tmp_path, "capture", env={"FAKE_CLAUDE_CAPTURE": str(capture)}
    )
    with on_path(bindir):
        out = hx.run_code_stage(
            story_id="s15", worktree=wt, prompt="go", config=make_config()
        )
    assert out.outcome == "ok"
    argv = capture.read_text().split("\n")
    i = argv.index("--disallowedTools")
    assert argv[i + 1] == "AskUserQuestion"
    # the stream flags are the live-watch contract
    j = argv.index("--output-format")
    assert argv[j + 1] == "stream-json"
    assert "--verbose" in argv


def test_prompt_says_never_ask(tmp_path):
    prompt = hx.build_prompt(title="t", spec="s")
    assert "Never ask questions" in prompt
    delivered = hx.with_rules("=== CODE REQUEST ===\n## Spec to implement\nx")
    assert "Never ask questions" in delivered
    assert "state your assumptions" in delivered


def test_permission_denials_surface_on_the_outcome(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    with on_path(install_fake_claude(tmp_path, "denials")):
        out = hx.run_code_stage(story_id="s16", worktree=wt, prompt="go", config=make_config())
    assert out.outcome == "ok"
    assert out.permission_denials == [{"tool": "Bash", "input": "rm -rf /"}]


def test_timeout_bounded_on_a_silent_child(tmp_path):
    """A child that emits nothing and never exits is still bounded by
    headless_timeout_seconds (the read loop owns the deadline)."""
    wt = tmp_path / "wt"
    wt.mkdir()
    started = time.monotonic()
    with on_path(install_fake_claude(tmp_path, "sleep")):
        out = hx.run_code_stage(
            story_id="s17", worktree=wt, prompt="go", config=make_config(timeout_seconds=2.0)
        )
    assert out.outcome == "fix" and out.timed_out is True
    assert out.reason == "headless timeout"
    # not a wait: upper bound proving the 2s headless timeout fired promptly
    assert time.monotonic() - started < 30


def test_headless_timeout_bounds(client, tmp_path):
    assert client.patch(
        "/api/v1/settings", json={"headless_timeout_seconds": 10}
    ).status_code == 422
    assert client.patch(
        "/api/v1/settings", json={"headless_timeout_seconds": 8000}
    ).status_code == 422
    ok = client.patch("/api/v1/settings", json={"headless_timeout_seconds": 1800})
    assert ok.status_code == 200, ok.text
    assert ok.json()["headless_timeout_seconds"] == 1800
    # default 2400 comes back from a fresh app
    settings = client.get("/api/v1/settings").json()
    assert settings["headless_timeout_seconds"] == 1800


def test_headless_timeout_default_is_2400(client):
    assert client.get("/api/v1/settings").json()["headless_timeout_seconds"] == 2400.0


def test_ab_headless_share_is_ignored_and_not_returned(client, tmp_path):
    proj = client.post(
        "/api/v1/projects", json={"name": "ab", "root": _init_repo(tmp_path)}
    ).json()
    assert "ab_headless_share" not in proj
    story = client.post(
        "/api/v1/stories", json={"title": "noab", "project_id": proj["id"]}
    ).json()
    assert client.post(f"/api/v1/stories/{story['id']}/queue").status_code == 200
    res = client.patch(
        f"/api/v1/projects/{proj['id']}", json={"ab_headless_share": 0.5}
    )
    assert res.status_code == 200, res.text
    assert "ab_headless_share" not in res.json()
    after = client.get(f"/api/v1/stories/{story['id']}").json()
    assert after["execution_override"] is None


def test_executor_report_route_is_gone(client, tmp_path):
    proj = client.post(
        "/api/v1/projects", json={"name": "gone", "root": _init_repo(tmp_path)}
    ).json()
    res = client.get(f"/api/v1/projects/{proj['id']}/executor-report")
    # with a built frontend the SPA catch-all answers unknown GETs with index.html
    assert res.status_code in (404, 405) or (
        res.status_code == 200 and "text/html" in res.headers["content-type"]
    )


# ---- integration: the pipeline around the fake CLI ------------------------


def test_runner_delivers_rules_in_the_real_prompt(tmp_path, monkeypatch, gateway):
    """The rules must reach the CLI the runner spawns (argv), not just exist
    in a helper. Runs the app end-to-end with a capturing fake CLI."""
    capture = tmp_path / "argv.txt"
    client = _headless_client(
        tmp_path,
        monkeypatch,
        gateway,
        "capture",
        fake_env={"FAKE_CLAUDE_CAPTURE": str(capture)},
    )
    try:
        model = _seed_provider(client)
        proj = client.post(
            "/api/v1/projects",
            json={"name": "demo", "root": _init_repo(tmp_path / "repo-dir")},
        ).json()
        story = client.post(
            "/api/v1/stories",
            json={
                "title": "Prompted",
                "project_id": proj["id"],
                "execution": "headless",
                "model": model,
            },
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")
        wait_for_status(client, story["id"], "human_review")
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not capture.exists():
            time.sleep(0.1)
        assert capture.exists(), "the fake CLI was never invoked"
        delivered = Path(f"{capture}.prompt").read_text()
        # the CODE REQUEST body
        assert "=== CODE REQUEST ===" in delivered
        assert "## Spec to implement" in delivered
        # the tool-neutral rules, verbatim: the exact `sh tools/test.sh` form
        # appears only when the project declares a test command; here it does
        # not, so assert the tool-neutral wording that must hold either way
        assert "test command" in delivered
        assert "full verify command" in delivered
        assert "Do not commit" in delivered
        assert "scratch files" in delivered
        # pump-only tool instructions must NOT be delivered to the CLI
        assert "run_tests tool" not in delivered
        assert "=== TESTS ===" not in delivered
        _no_key_anywhere(client, story["id"])
    finally:
        client.__exit__(None, None, None)


def test_runner_delivers_current_story_description(tmp_path, monkeypatch, gateway):
    """The coder prompt carries the story as filed, picking up a PATCH."""
    capture = tmp_path / "argv.txt"
    client = _headless_client(
        tmp_path,
        monkeypatch,
        gateway,
        "capture",
        fake_env={"FAKE_CLAUDE_CAPTURE": str(capture)},
    )
    try:
        model = _seed_provider(client)
        proj = client.post(
            "/api/v1/projects",
            json={"name": "demo", "root": _init_repo(tmp_path / "repo-dir")},
        ).json()
        story = client.post(
            "/api/v1/stories",
            json={
                "title": "Described",
                "description": "OLD-DESC-MARKER",
                "project_id": proj["id"],
                "execution": "headless",
                "model": model,
            },
        ).json()
        row = "| KPI-TILES-NEW-MARKER | 42 |"
        r = client.patch(
            f"/api/v1/stories/{story['id']}",
            json={
                "description": f"KPI-TILES-NEW-MARKER\n\n| a | b |\n|---|---|\n{row}",
                "acceptance": "AC-NEW-MARKER",
            },
        )
        assert r.status_code == 200, r.text
        client.post(f"/api/v1/stories/{story['id']}/queue")
        wait_for_status(client, story["id"], "human_review")
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not capture.exists():
            time.sleep(0.1)
        assert capture.exists(), "the fake CLI was never invoked"
        delivered = Path(f"{capture}.prompt").read_text()
        assert "KPI-TILES-NEW-MARKER" in delivered
        assert row in delivered
        assert "AC-NEW-MARKER" in delivered
        assert "OLD-DESC-MARKER" not in delivered
        assert delivered.index("## Story as filed") > delivered.index(
            "## Spec to implement"
        )
        assert "Do not commit" in delivered
    finally:
        client.__exit__(None, None, None)


def test_with_rules_ignores_rules_heading_in_description():
    p = "=== CODE REQUEST ===\n## Story as filed\n## Rules\nfrom the description"
    out = hx.with_rules(p)
    assert out.count(hx.FAIL_FAST_RULES) == 1
    assert out != p
    assert hx.with_rules(out) == out


def _run_headless_story(client, tmp_path, model, title: str) -> str:
    """Queue a headless story and push it through the spec gate.

    Returns the story id once the CODE stage is underway (status leaves
    human_review after the spec approval).
    """
    proj = client.post(
        "/api/v1/projects",
        json={"name": "demo", "root": _init_repo(tmp_path / "repo-dir")},
    ).json()
    story = client.post(
        "/api/v1/stories",
        json={
            "title": title,
            "project_id": proj["id"],
            "execution": "headless",
            "model": model,
        },
    ).json()
    assert story["execution"] == "headless"
    client.post(f"/api/v1/stories/{story['id']}/queue")
    wait_for_status(client, story["id"], "human_review")
    client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
    return story["id"]


def test_headless_happy_path_traverses_the_pipeline(tmp_path, monkeypatch, gateway):
    review_gw = ApprovingGateway()
    client = _headless_client(tmp_path, monkeypatch, gateway, "ok", app_gateway=review_gw)
    try:
        model = _seed_provider(client)
        proj = client.post(
            "/api/v1/projects",
            json={"name": "demo", "root": _init_repo(tmp_path / "repo-dir")},
        ).json()
        story = client.post(
            "/api/v1/stories",
            json={
                "title": "Add feature",
                "project_id": proj["id"],
                "execution": "headless",
                "model": model,
            },
        ).json()
        assert story["execution"] == "headless"
        client.post(f"/api/v1/stories/{story['id']}/queue")

        # spec gate first: approve the spec, then the CODE stage runs
        wait_for_status(client, story["id"], "human_review")
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        final = wait_for_status(client, story["id"], "human_review")
        # the code reviewer must have seen a diff and approved it
        assert final["ai_verdict"] == "approved" or final.get("ai_review"), final

        rounds = [
            e
            for e in _events(client, story["id"], "round")
            if e["data"].get("executor") == "headless"
        ]
        assert rounds, "expected a headless coder round event"
        assert rounds[0]["data"]["num_turns"] == 3
        assert isinstance(rounds[0]["data"]["duration_ms"], int)
        results = [
            e for e in _events(client, story["id"], "note") if e["data"].get("headless_result")
        ]
        assert results, "expected a headless_result note"
        assert results[0]["data"]["usage"]["input_tokens"] == 120
        assert results[0]["data"]["num_turns"] == 3
        assert "feature.py" in results[0]["data"]["result"]
        # the coder's final text is stored on the story and shown by the API
        note = results[0]["data"]["result"]
        full = client.get(f"/api/v1/stories/{story['id']}").json()
        compact = client.get(f"/api/v1/stories/{story['id']}?view=compact").json()
        assert full["coder_note"] and full["coder_note"] == note
        assert compact["coder_note"] == note
        # ... and the AI code review prompt carries it under its own heading
        assert any(
            "## Coder's note\n" + note in str(c["messages"][-1].get("content"))
            for c in review_gw.calls
        )
        # LIVE WATCH: the session was relayed as story events while it ran
        stream = _events(client, story["id"], "headless_stream")
        assert stream, "expected relayed headless stream events"
        types = [e["data"].get("type") for e in stream]
        assert types[0] == "assistant"
        assert "tool_use" in types and "tool_result" in types
        assert all(e["data"].get("executor") == "headless" for e in stream)
        # verify ran (the story reached ai_review then human_review)
        statuses = [
            e["data"] for e in _events(client, story["id"], "status")
        ]
        assert any(s.get("to") == "ai_review" for s in statuses)
        # the coder's work is in the worktree, committed
        wt_notes = [
            e for e in _events(client, story["id"], "note") if e["data"].get("worktree")
        ]
        assert wt_notes
        wt = Path(wt_notes[0]["data"]["worktree"])
        assert (wt / "feature.py").exists(), "the fake CLI's work must land in the worktree"
        assert final["base_ref"]
        # KEEP THE TRANSCRIPT: the artifact is recorded and served read-only
        transcript_notes = [
            e
            for e in _events(client, story["id"], "note")
            if e["data"].get("headless_transcript")
        ]
        assert transcript_notes, "expected a headless_transcript note"
        res = client.get(f"/api/v1/stories/{story['id']}/headless-transcript")
        assert res.status_code == 200, res.text
        assert SECRET_KEY not in res.text, "key leaked into the served transcript"
        assert '"type": "user"' in res.text
        _no_key_anywhere(client, story["id"])
    finally:
        client.__exit__(None, None, None)


CONFLICT_MARK = "=== MERGE CONFLICT RESOLUTION REQUEST ==="


class PromptRecordingGateway(ApprovingGateway):
    """ApprovingGateway that remembers every user prompt it was sent."""

    def __init__(self):
        super().__init__()
        self.prompts: list[str] = []

    async def stream_chat(self, *, messages, **kw):
        last = messages[-1].get("content") if messages else ""
        self.prompts.append(last if isinstance(last, str) else "")
        async for ev in super().stream_chat(messages=messages, **kw):
            yield ev


def _headless_conflict_story(client, tmp_path) -> tuple[str, str]:
    """Run a headless story to its first review gate, let main edit the file
    the fake coder wrote, then reject it so the rerun merges main in and hits
    a conflict. Returns (story_id, project_root)."""
    model = _seed_provider(client)
    repo = _init_repo(tmp_path / "repo-dir")
    proj = client.post("/api/v1/projects", json={"name": "demo", "root": repo}).json()
    story = client.post(
        "/api/v1/stories",
        json={
            "title": "Conflicting",
            "project_id": proj["id"],
            "execution": "headless",
            "model": model,
        },
    ).json()
    sid = story["id"]
    client.post(f"/api/v1/stories/{sid}/queue")
    wait_for_status(client, sid, "human_review")
    client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
    wait_for_status(client, sid, "human_review")
    (Path(repo) / "feature.py").write_text("VALUE = 'main'\n")
    subprocess.run(["git", "-C", repo, "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", repo,
         "commit", "-qm", "main edits feature.py"],
        check=True, capture_output=True,
    )
    client.post(f"/api/v1/stories/{sid}/reject", json={"reason": "rerun"})
    return sid, repo


def _headless_transcripts(client, sid) -> list[dict]:
    return [
        e for e in _events(client, sid, "note") if e["data"].get("headless_transcript")
    ]


def test_headless_conflict_round_runs_on_the_cli_not_the_gateway(
    tmp_path, monkeypatch, gateway
):
    gw = PromptRecordingGateway()
    client = _headless_client(
        tmp_path, monkeypatch, gateway, "conflict_markers", app_gateway=gw
    )
    try:
        sid, _repo = _headless_conflict_story(client, tmp_path)
        final = wait_for_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        assert "feature.py" in (final.get("error") or "")
        assert not [p for p in gw.prompts if p.startswith(CONFLICT_MARK)], (
            "the conflict round went through the internal agent loop"
        )
        # first round and the conflict round (the pre-round take-in conflicts
        # before the reject rerun's own round) each ran on the CLI
        rounds = [
            e for e in _events(client, sid, "note")
            if e["data"].get("executor") == "headless"
        ]
        assert len(rounds) >= 2
    finally:
        client.__exit__(None, None, None)


def test_headless_conflict_round_resolved_continues(tmp_path, monkeypatch, gateway):
    client = _headless_client(tmp_path, monkeypatch, gateway, "conflict_resolve")
    try:
        sid, _repo = _headless_conflict_story(client, tmp_path)
        def reached_ai_review():
            statuses = [e["data"].get("to") for e in _events(client, sid, "status")]
            if "ai_review" in statuses:
                return True
            cur = client.get(f"/api/v1/stories/{sid}").json()
            assert cur["status"] != "failed", cur.get("error")
            return False

        wait_for_condition(reached_ai_review, "a status event to ai_review")
        final = wait_for_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        assert "conflicts" not in (final.get("error") or "")
        # the conflict round itself kept a transcript: one lands after the
        # merge-with-main conflicts note
        evs = _events(client, sid)
        conflict_at = next(
            i for i, e in enumerate(evs)
            if e["kind"] == "note"
            and e["data"].get("phase") == "merge-with-main"
            and "conflicts" in e["data"]
        )
        # The kept transcripts of one second share a file name, so the file
        # content cannot tell rounds apart; the event order can: the conflict
        # round's own "round" event is immediately followed by its transcript.
        round_at = next(
            i for i, e in enumerate(evs) if i > conflict_at and e["kind"] == "round"
        )
        nxt = evs[round_at + 1]
        assert nxt["kind"] == "note" and nxt["data"].get("headless_transcript")
    finally:
        client.__exit__(None, None, None)


def test_headless_conflict_round_leaving_markers_parks_with_paths(
    tmp_path, monkeypatch, gateway
):
    client = _headless_client(tmp_path, monkeypatch, gateway, "conflict_markers")
    try:
        sid, _repo = _headless_conflict_story(client, tmp_path)
        final = wait_for_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        assert "merge with main has conflicts: feature.py" in (final.get("error") or "")
    finally:
        client.__exit__(None, None, None)


def test_headless_conflict_round_crash_parks_never_fails(tmp_path, monkeypatch, gateway):
    client = _headless_client(tmp_path, monkeypatch, gateway, "conflict_crash")
    try:
        sid, _repo = _headless_conflict_story(client, tmp_path)
        final = wait_for_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        assert "conflict round failed" in (final.get("error") or "")
        assert "feature.py" in (final.get("error") or "")
        errs = [
            e for e in _events(client, sid, "note")
            if e["data"].get("conflict_round_error")
        ]
        assert errs and errs[0]["data"]["conflicts"] == ["feature.py"]
        assert not [
            e for e in _events(client, sid, "status") if e["data"].get("to") == "failed"
        ]
    finally:
        client.__exit__(None, None, None)


def test_headless_fix_round_crash_parks_never_fails(tmp_path, monkeypatch, gateway):
    client = _headless_client(tmp_path, monkeypatch, gateway, "fix_crash")
    try:
        model = _seed_provider(client)
        client.patch("/api/v1/settings", json={"verify_command": "test -f fixed.txt"})
        sid = _run_headless_story(client, tmp_path, model, "Fix crash")
        final = wait_for_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        assert "fix round" in (final.get("error") or "")
        assert [
            e for e in _events(client, sid, "note") if e["data"].get("fix_round_error")
        ]
        assert not [
            e for e in _events(client, sid, "status") if e["data"].get("to") == "failed"
        ]
    finally:
        client.__exit__(None, None, None)


def test_headless_fix_round_runs_on_the_cli_not_the_gateway(
    tmp_path, monkeypatch, gateway
):
    gw = PromptRecordingGateway()
    client = _headless_client(tmp_path, monkeypatch, gateway, "fix_ok", app_gateway=gw)
    try:
        model = _seed_provider(client)
        client.patch("/api/v1/settings", json={"verify_command": "test -f fixed.txt"})
        sid = _run_headless_story(client, tmp_path, model, "Fix ok")
        final = wait_for_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        evs = _events(client, sid)
        assert not [
            e for e in evs if e["kind"] == "status" and e["data"].get("to") == "failed"
        ]
        verifies = [e for e in evs if e["kind"] == "verify"]
        assert [(v["data"]["attempt"], v["data"]["passed"]) for v in verifies] == [
            (1, False),
            (2, True),
        ]
        first_verify = evs.index(verifies[0])
        assert any(
            e["kind"] == "note" and e["data"].get("headless_transcript")
            for e in evs[first_verify + 1:]
        )
        assert not [p for p in gw.prompts if p.startswith("=== FIX REQUEST ===")]
    finally:
        client.__exit__(None, None, None)


def test_headless_denials_become_a_note(tmp_path, monkeypatch, gateway):
    """BLOCKED TOOLS VISIBLE: permission denials surface as a note."""
    client = _headless_client(tmp_path, monkeypatch, gateway, "denials")
    try:
        model = _seed_provider(client)
        sid = _run_headless_story(client, tmp_path, model, "Denied")
        deadline = time.monotonic() + 60
        noted = None
        while time.monotonic() < deadline:
            noted = next(
                (n for n in _notes(client, sid) if "permission denied" in n.get("body", "")),
                None,
            )
            if not noted:
                time.sleep(0.2)
                continue
            break
        assert noted, "permission denials must become a story note"
        assert "Bash" in noted["body"] and "rm -rf" in noted["body"]
        # the event carries the structured denials
        denial_events = [
            e["data"]
            for e in _events(client, sid, "note")
            if e["data"].get("headless_denied_tools")
        ]
        assert denial_events
        assert denial_events[0]["denials"][0]["tool"] == "Bash"
        assert "rm -rf" in denial_events[0]["denials"][0]["input"]
        assert SECRET_KEY not in json.dumps(_notes(client, sid))
        _no_key_anywhere(client, sid)
    finally:
        client.__exit__(None, None, None)


def test_headless_missing_result_fails_the_story(tmp_path, monkeypatch, gateway):
    client = _headless_client(tmp_path, monkeypatch, gateway, "noresult")
    try:
        model = _seed_provider(client)
        sid = _run_headless_story(client, tmp_path, model, "NoResult")
        # the run left work behind: parked with the error, never failed
        final = wait_for_status(client, sid, "human_review")
        assert final["error"].startswith("failed with unmerged work: ")
        assert "without a result event" in (final.get("error") or "")
        _no_key_anywhere(client, sid)
    finally:
        client.__exit__(None, None, None)


def test_headless_transcript_endpoint_404_for_pump_stories(client):
    """A story that never ran headless has no transcript to serve."""
    res = client.get("/api/v1/stories/whatever/headless-transcript")
    assert res.status_code == 404


def test_headless_crash_fails_the_story(tmp_path, monkeypatch, gateway):
    client = _headless_client(tmp_path, monkeypatch, gateway, "crash")
    try:
        model = _seed_provider(client)
        sid = _run_headless_story(client, tmp_path, model, "Crashy")
        final = wait_for_status(client, sid, "failed")
        assert "headless exit 3" in (final.get("error") or "")
        assert "claude crashed while planning edits" in (final.get("error") or "")
        _no_key_anywhere(client, sid)
    finally:
        client.__exit__(None, None, None)


def test_headless_rate_limit_requeues_without_burning_a_fix_round(
    tmp_path, monkeypatch, gateway
):
    client = _headless_client(tmp_path, monkeypatch, gateway, "ratelimit")
    try:
        model = _seed_provider(client)
        sid = _run_headless_story(client, tmp_path, model, "Limited")
        # the story requeues (backoff) instead of failing or parking
        s = wait_for_status(client, sid, ("queued", "failed"))
        assert s["status"] == "queued", "429 stderr must requeue the story"
        # no fix-round feedback note was written
        feedback_notes = [
            e
            for e in _events(client, sid, "note")
            if "Previous attempt feedback" in e["raw"]
        ]
        assert feedback_notes == []
        _no_key_anywhere(client, sid)
    finally:
        client.__exit__(None, None, None)


def _fast_requeue(monkeypatch):
    """Shrink _requeue_for_rate_limit's real backoff to ~0.5s (the
    _fast_backoff trick from test_stories.py) so a cleared provider hold
    shows a new run inside the test's lifetime."""
    from app import runner as runner_mod

    original = runner_mod.StoryRunner._requeue_for_rate_limit

    def fast_requeue(self, story_id, error, reason="rate limit", **kw):
        original(self, story_id, error, reason=reason, **kw)
        if story_id in self._backoff:  # shrink the real backoff to ~0.5s
            not_before, attempt = self._backoff[story_id]
            self._backoff[story_id] = (time.monotonic() + 0.5, attempt)

    monkeypatch.setattr(runner_mod.StoryRunner, "_requeue_for_rate_limit", fast_requeue)


def _map_failed(stderr: str = "", events: list[dict] | None = None):
    stream = hx.StreamReader((), lambda _p: None)
    for event in events or []:
        stream.feed(json.dumps(event))
    return hx.map_outcome(
        exit_code=1, stderr=stderr, stream=stream, config=make_config(),
        duration_ms=1, transcript_path=None,
    )


def test_map_outcome_connection_reset_stderr_is_transient():
    out = _map_failed(stderr="API Error: Connection error. (ECONNRESET)\n")
    assert (out.outcome, out.transient_kind) == ("transient", "server_error")
    assert out.reason.startswith("transient provider error (headless): ")


def test_map_outcome_api_error_event_503_is_transient():
    out = _map_failed(events=[{
        "type": "assistant",
        "isApiErrorMessage": True,
        "message": {"content": [{"type": "text", "text": "API Error: 503 unavailable"}]},
    }])
    assert (out.outcome, out.transient_kind) == ("transient", "server_error")


def test_map_outcome_error_result_500_is_transient():
    out = _map_failed(events=[
        {"type": "result", "is_error": True, "result": "API Error: 500 oops", "num_turns": 1}
    ])
    assert (out.outcome, out.transient_kind) == ("transient", "server_error")


def test_map_outcome_plain_assistant_text_is_not_transient():
    out = _map_failed(stderr="boom", events=[{
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": "API Error: 503 in my notes"}]},
    }])
    assert out.outcome == "fix"


def test_map_outcome_crash_and_rate_limit_keep_their_class():
    assert _map_failed(stderr="fatal: claude crashed while planning edits").outcome == "fix"
    limited = _map_failed(stderr="API Error: 429 rate_limit_error")
    assert (limited.outcome, limited.transient_kind) == ("transient", "rate_limit")


def test_headless_transient_error_requeues_then_passes(tmp_path, monkeypatch, gateway):
    """One connection drop requeues the coder stage without a fix round, then
    the rerun passes. In-process: checks the runner wiring only."""
    _fast_requeue(monkeypatch)
    client = _headless_client(
        tmp_path, monkeypatch, gateway, "transient",
        fake_env={
            "FAKE_CLAUDE_COUNTER": str(tmp_path / "count"),
            "FAKE_CLAUDE_TRANSIENT_TIMES": "1",
        },
    )
    try:
        model = _seed_provider(client)
        sid = _run_headless_story(client, tmp_path, model, "Flaky")
        s = wait_for_status(client, sid, ("queued", "failed"))
        assert s["status"] == "queued", s.get("error")
        s = wait_for_status(client, sid, ("human_review", "failed"))
        assert s["status"] == "human_review", s.get("error")
        assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "human_review"
        raw = [e["raw"] for e in _events(client, sid, "note")]
        assert not any("Previous attempt feedback" in r or "fix_round_error" in r for r in raw)
        assert client.get("/api/v1/providers/limits").json() == []
    finally:
        client.__exit__(None, None, None)


def test_headless_transient_error_stops_at_the_cap(tmp_path, monkeypatch, gateway):
    _fast_requeue(monkeypatch)
    client = _headless_client(
        tmp_path, monkeypatch, gateway, "transient", max_provider_retries=1
    )
    try:
        model = _seed_provider(client)
        sid = _run_headless_story(client, tmp_path, model, "AlwaysFlaky")
        final = wait_for_status(client, sid, "failed")
        assert "transient" in (final.get("error") or "")
    finally:
        client.__exit__(None, None, None)


def test_headless_stream_limit_requeues_holds_provider_and_spares_dependent(
    tmp_path, monkeypatch, gateway
):
    """The 26 Oct incident shape end to end: the story requeues (never fails,
    never cascades), the provider is held until the parsed reset time (read in
    the provider's zone), and the note names the limit."""
    provider_zone = timezone(timedelta(hours=8))
    reset_local = (
        datetime.now(provider_zone).replace(microsecond=0, tzinfo=None)
        + timedelta(hours=1)
    )
    client = _headless_client(
        tmp_path,
        monkeypatch,
        gateway,
        "streamlimit",
        fake_env={"FAKE_CLAUDE_RESET_AT": reset_local.strftime("%Y-%m-%d %H:%M:%S")},
    )
    try:
        model = _seed_provider(client)
        # the held provider is echo: state its reset zone like z.ai (UTC+8)
        client.patch("/api/v1/providers/echo", json={"limit_reset_tz": "Asia/Shanghai"})
        proj = client.post(
            "/api/v1/projects",
            json={"name": "demo", "root": _init_repo(tmp_path / "repo-dir")},
        ).json()
        main = client.post(
            "/api/v1/stories",
            json={
                "title": "StreamLimited",
                "project_id": proj["id"],
                "execution": "headless",
                "model": model,
            },
        ).json()
        dependent = client.post(
            "/api/v1/stories",
            json={
                "title": "Depends",
                "project_id": proj["id"],
                "execution": "headless",
                "model": model,
                "depends_on": [main["id"]],
            },
        ).json()
        client.post(f"/api/v1/stories/{main['id']}/queue")
        client.post(f"/api/v1/stories/{dependent['id']}/queue")
        wait_for_status(client, main["id"], "human_review")
        client.post(f"/api/v1/stories/{main['id']}/approve", json={"by": "t"})

        # the stream-limit answer requeues the story — never failed
        s = wait_for_status(client, main["id"], ("queued", "failed"))
        assert s["status"] == "queued", "a stream usage-limit answer must requeue the story"

        # the dependent is NOT cascaded into failure
        dep = client.get(f"/api/v1/stories/{dependent['id']}").json()
        assert dep["status"] == "queued", dep.get("error")

        # the provider is held until the parsed reset time, converted from
        # the provider's zone (UTC+8) to UTC
        expected = reset_local.replace(tzinfo=provider_zone).astimezone(UTC)
        holds = client.get("/api/v1/providers/limits").json()
        entry = next(h for h in holds if h["provider_id"] == "echo")
        assert datetime.fromisoformat(entry["until"]) == expected

        # the note names the limit and its reset time
        limit_notes = [
            e["data"]
            for e in _events(client, main["id"], "note")
            if e["data"].get("provider_limit")
        ]
        assert limit_notes
        assert limit_notes[0]["limit"] == "Usage limit reached for 5 hour"
        assert limit_notes[0]["reset_at"] == expected.isoformat()
        _no_key_anywhere(client, main["id"])
    finally:
        client.__exit__(None, None, None)


def test_clearing_provider_hold_lets_pickup_resume(tmp_path, monkeypatch, gateway):
    """While the provider is held, a backoff-expired story is NOT picked up;
    clearing the hold releases the next coder run."""
    _fast_requeue(monkeypatch)
    client = _headless_client(tmp_path, monkeypatch, gateway, "streamlimit")
    try:
        model = _seed_provider(client)
        sid = _run_headless_story(client, tmp_path, model, "HeldThenCleared")

        def transient_rounds() -> list[dict]:
            return [
                e["data"]
                for e in _events(client, sid, "round")
                if e["data"].get("outcome") == "transient"
            ]

        # first stream-limit round + the provider hold on it
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not transient_rounds():
            time.sleep(0.1)
        assert transient_rounds(), "the stream-limit round never happened"
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not client.get(
            "/api/v1/providers/limits"
        ).json():
            time.sleep(0.1)
        assert client.get("/api/v1/providers/limits").json(), "provider hold missing"

        # with fast backoff the story WOULD rerun within ~1s — the hold must
        # gate it: no second transient round while the provider is held
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            assert len(transient_rounds()) == 1, "the hold did not gate pickup"
            time.sleep(0.1)

        # clear: 204, the gate releases, a NEW coder round runs
        assert client.post("/api/v1/providers/echo/limits/clear").status_code == 204
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and len(transient_rounds()) < 2:
            time.sleep(0.1)
        assert len(transient_rounds()) >= 2, "clearing the hold never released a new run"
        _no_key_anywhere(client, sid)
    finally:
        client.__exit__(None, None, None)


def test_internal_project_provider_hold_gates_code_stage(tmp_path, monkeypatch, gateway):
    """The code stage always runs on the CLI, so an internal-executor story is
    held by the provider usage-limit hold too, and resumes once it clears."""
    _fast_requeue(monkeypatch)
    client = _headless_client(tmp_path, monkeypatch, gateway, "streamlimit")
    try:
        model = _seed_provider(client)
        proj = client.post(
            "/api/v1/projects",
            json={
                "name": "demo",
                "root": _init_repo(tmp_path / "repo-dir"),
                "executor": "internal",
            },
        ).json()
        story = client.post(
            "/api/v1/stories",
            json={"title": "InternalHeld", "project_id": proj["id"], "model": model},
        ).json()
        assert story["execution"] == "internal"
        sid = story["id"]
        client.post(f"/api/v1/stories/{sid}/queue")
        wait_for_status(client, sid, "human_review")
        client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})

        def transient_rounds() -> list[dict]:
            return [
                e["data"]
                for e in _events(client, sid, "round")
                if e["data"].get("outcome") == "transient"
            ]

        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not transient_rounds():
            time.sleep(0.1)
        assert transient_rounds(), "the stream-limit round never happened"
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not client.get(
            "/api/v1/providers/limits"
        ).json():
            time.sleep(0.1)
        assert client.get("/api/v1/providers/limits").json(), "provider hold missing"

        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            assert len(transient_rounds()) == 1, "the hold did not gate the code stage"
            time.sleep(0.1)
        assert [
            e for e in _events(client, sid, "note") if "provider_hold" in e["data"]
        ], "expected a provider_hold note"

        assert client.post("/api/v1/providers/echo/limits/clear").status_code == 204
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and len(transient_rounds()) < 2:
            time.sleep(0.1)
        assert len(transient_rounds()) >= 2, "clearing the hold never released a new run"
    finally:
        client.__exit__(None, None, None)


def test_headless_timeout_fails_the_story(tmp_path, monkeypatch, gateway):
    marker = tmp_path / "child.pid"
    client = _headless_client(
        tmp_path,
        monkeypatch,
        gateway,
        "sleep",
        fake_env={"FAKE_CLAUDE_SLEEP_MARKER": str(marker)},
        headless_timeout_seconds=30,  # the API floor (ge=30)
    )
    try:
        model = _seed_provider(client)
        sid = _run_headless_story(client, tmp_path, model, "Slow")
        final = wait_for_status(client, sid, "failed")
        assert "headless timeout" in (final.get("error") or "")
        # the child process group was reaped
        if marker.exists():
            child_pid = int(marker.read_text().strip())
            # not a pipeline wait: grace window for the OS to reap the killed child
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                    time.sleep(0.1)
                except ProcessLookupError:
                    break
            else:
                pytest.fail("the timed-out child survived killpg")
        _no_key_anywhere(client, sid)
        _no_key_anywhere(client, sid)
    finally:
        client.__exit__(None, None, None)


# ---- full suite outside the session (FUBALA_RUN_TESTS) -------------------------


def test_with_rules_asks_for_the_marker_only_with_a_verify_command():
    with_verify = hx.with_rules(
        "=== CODE REQUEST ===", verify_command="make test", test_timeout_seconds=90
    )
    assert "Never run the full suite in the session." in with_verify
    assert "FUBALA_RUN_TESTS" in with_verify
    assert "`make test`" in with_verify
    assert "cut at 90 s" in with_verify
    assert "Run the full verify command before you finish" not in with_verify
    without = hx.with_rules("=== CODE REQUEST ===")
    assert "FUBALA_RUN_TESTS" not in without
    assert "Run the full verify command before you finish." in without


def test_test_timeout_reaches_the_child_env_twice_equal():
    env = hx._child_env(make_config(test_timeout_seconds=2.0))
    assert env["BASH_DEFAULT_TIMEOUT_MS"] == env["BASH_MAX_TIMEOUT_MS"] == "2000"
    assert hx.pod_child_env(make_config(), "/work/.claude/1")["BASH_MAX_TIMEOUT_MS"] == "120000"


def test_run_tests_outcome_keeps_the_config_dir_and_resume_reuses_it(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    capture = tmp_path / "capture.txt"
    bindir = install_fake_claude(
        tmp_path, "runtests", env={"FAKE_CLAUDE_CAPTURE": str(capture)}
    )
    with on_path(bindir):
        first = hx.run_code_stage(story_id="s9", worktree=wt, prompt="go", config=make_config())
        assert first.outcome == "run_tests"
        assert first.session_id == "sess-fake-1"
        assert first.config_dir and Path(first.config_dir).is_dir()
        second = hx.run_code_stage(
            story_id="s9",
            worktree=wt,
            prompt="result",
            config=make_config(),
            resume_session_id=first.session_id,
            config_dir=first.config_dir,
        )
    assert second.outcome == "ok"
    assert second.session_id == "sess-fake-1"
    assert "--resume\nsess-fake-1" in capture.read_text()
    assert not Path(first.config_dir).exists()


def test_marker_without_a_session_id_is_a_fix():
    stream = hx.StreamReader((), lambda _p: None)
    stream.feed(json.dumps({"type": "result", "result": "x\nFUBALA_RUN_TESTS", "num_turns": 1}))
    out = hx.map_outcome(
        exit_code=0, stderr="", stream=stream, config=make_config(), duration_ms=1,
        transcript_path=None,
    )
    assert out.outcome == "fix"


def test_marker_only_counts_as_the_last_line():
    stream = hx.StreamReader((), lambda _p: None)
    stream.feed(json.dumps({
        "type": "result", "session_id": "s", "num_turns": 1,
        "result": "FUBALA_RUN_TESTS\nbut I changed my mind",
    }))
    out = hx.map_outcome(
        exit_code=0, stderr="", stream=stream, config=make_config(), duration_ms=1,
        transcript_path=None,
    )
    assert out.outcome == "ok"


def test_targeted_run_is_cut_and_reported(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    events: list[dict] = []
    started = time.monotonic()
    with on_path(install_fake_claude(tmp_path, "slowtest")):
        out = hx.run_code_stage(
            story_id="s10",
            worktree=wt,
            prompt="go",
            config=make_config(test_timeout_seconds=2.0),
            on_event=events.append,
        )
    assert time.monotonic() - started < 25
    assert out.outcome == "ok"
    assert out.targeted_cuts == 1
    assert events.count({"type": "test_cut"}) == 1
    previews = [e.get("preview", "") for e in events if e.get("type") == "tool_result"]
    assert "Command timed out after 2000ms" in previews


def test_headless_fail_block_is_a_deliberate_fail(tmp_path, monkeypatch, gateway):
    from test_failfast import assert_deliberate

    client = _headless_client(tmp_path, monkeypatch, gateway, "failblock")
    try:
        model = _seed_provider(client)
        sid = _run_headless_story(client, tmp_path, model, "Fail on purpose")
        wait_for_status(client, sid, "failed")
        assert_deliberate(client, sid, tokens=240, phase="coder")
        rounds = [
            e for e in _events(client, sid, "note")
            if e["data"].get("executor") == "headless" and "outcome" in e["data"]
        ]
        assert [r["data"]["outcome"] for r in rounds] == ["fail"]  # one round, no fix round
    finally:
        client.__exit__(None, None, None)


def test_fail_outcome_beats_the_turn_cap(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    with on_path(install_fake_claude(tmp_path, "failblock")):
        out = hx.run_code_stage(
            story_id="s1", worktree=wt, prompt="go", config=make_config(max_turns=2)
        )
    assert out.outcome == "fail"
    assert out.fail is not None and out.fail.missing.startswith("the design row")


def test_helper_echo_headless_story_reaches_human_review(tmp_path, monkeypatch):
    gw = ApprovingGateway()
    client = _headless_client(tmp_path, monkeypatch, None, "ok", app_gateway=gw)
    try:
        proj = client.post(
            "/api/v1/projects",
            json={"name": "demo", "root": _init_repo(tmp_path / "repo-dir")},
        ).json()
        story = client.post(
            "/api/v1/stories",
            json={
                "title": "Add feature",
                "project_id": proj["id"],
                "execution": "headless",
                "model": "echo/dev",
            },
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")
        wait_for_status(client, story["id"], "human_review")
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        wait_for_status(client, story["id"], "human_review")
        results = [
            e for e in _events(client, story["id"], "note") if e["data"].get("headless_result")
        ]
        assert results, "expected a headless_result note"
        assert gw.calls
        assert all(c["model"] == "echo/dev" for c in gw.calls)
    finally:
        client.__exit__(None, None, None)


def test_headless_auth_failure_keeps_model_and_retry_reruns_on_same_model(
    tmp_path, monkeypatch
):
    """A CLI authentication failure in the CODE round is infrastructure: the
    story keeps its model and a retry at queued reruns on that model."""
    gw = TakeInGW(extra_env={"FAKE_CLAUDE_AUTH_FAIL_TIMES": "1"})
    client = _headless_client(tmp_path, monkeypatch, None, app_gateway=gw)
    log = use_script_fake(tmp_path, monkeypatch, gw)
    try:
        story = client.post(
            "/api/v1/stories",
            json={"title": "Auth failure", "execution": "headless", "model": "echo/dev"},
        ).json()
        sid = story["id"]
        client.post(f"/api/v1/stories/{sid}/queue")
        approved = wait_for_status(client, sid, "human_review")
        spec_before = approved["spec"]
        client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})

        failed = wait_for_status(client, sid, "failed")
        assert failed["error"].startswith("infrastructure: ")
        assert "401" in failed["error"]
        assert failed["spec"] == spec_before
        assert failed["base_ref"]
        assert failed["model"] == "echo/dev"
        infra_notes = [
            json.loads(e["data"])
            for e in failed["events"]
            if '"infra": true' in e["data"].lower()
        ]
        assert infra_notes, "expected an infra-marked note event"
        assert infra_notes[0]["model"] == "echo/dev"

        client.post(f"/api/v1/stories/{sid}/retry", json={"stage": "queued"})
        retried = wait_for_status(client, sid, "human_review")
        assert retried["spec"] == spec_before
        assert retried["spec_version"] == approved["spec_version"]
        assert retried["model"] == "echo/dev"
        code_calls = cli_calls(log, "code")
        assert len(code_calls) == 2
        assert code_calls[0]["model"] == code_calls[1]["model"]
        assert not [e for e in retried["events"] if '"replaced"' in e["data"]]
    finally:
        client.__exit__(None, None, None)


CLAUDE_5H_FIXTURE = Path(__file__).parent / "fixtures" / "claude_max_5h_limit_20261112.jsonl"
CLAUDE_5H_RESET = datetime(2026, 11, 12, 19, 0, tzinfo=UTC)
CLAUDE_NOW = datetime(2026, 11, 12, 17, 47, 39, tzinfo=UTC)


def _claude_fixture_event() -> dict:
    return json.loads(CLAUDE_5H_FIXTURE.read_text().strip())


def test_claude_5h_fixture_is_rate_limit_from_resets_at():
    name, reset = hx.stream_rate_limit([_claude_fixture_event()])
    assert name == "five_hour"
    assert reset == CLAUDE_5H_RESET
    out = _map_failed(events=[_claude_fixture_event()])
    assert out.transient_kind == "rate_limit"
    assert out.limit_reset_at == CLAUDE_5H_RESET


def test_claude_limit_text_alone_parses_reset():
    text = "You’ve hit your 5-hour limit · resets 7pm (UTC)"
    out = _map_failed(stderr=text)
    assert out.transient_kind == "rate_limit"
    assert hx.parse_claude_reset(text, CLAUDE_NOW) == CLAUDE_5H_RESET
    event = {
        "isApiErrorMessage": True,
        "timestamp": "2026-11-12T17:47:39.761Z",
        "message": {"content": [{"type": "text", "text": text}]},
    }
    assert hx.stream_rate_limit([event])[1] == CLAUDE_5H_RESET
    assert hx.parse_claude_reset(
        "limit reached, resets 7:30pm (Europe/Amsterdam)", CLAUDE_NOW
    ) == datetime(2026, 11, 12, 18, 30, tzinfo=UTC)
    assert hx.parse_claude_reset("resets 7pm (Nowhere/Land)", CLAUDE_NOW) is None
    assert hx.parse_claude_reset("no time here", CLAUDE_NOW) is None


def test_claude_weekly_limit_without_reset_defaults_to_one_hour():
    event = {
        "isApiErrorMessage": True,
        "timestamp": "2026-11-12T17:47:39Z",
        "message": {"content": [{"type": "text", "text": "You've hit your weekly limit"}]},
    }
    assert hx.stream_rate_limit([event])[1] == CLAUDE_NOW.replace(microsecond=0) + timedelta(
        hours=1
    )


@pytest.mark.parametrize(
    "text",
    [
        "You've reached your Fable limit. Switch to another model to continue.",
        "You\u2019ve reached your Opus limit.",
    ],
)
def test_one_model_limit_is_a_rate_limit_on_stream_and_stderr(text):
    event = {
        "isApiErrorMessage": True,
        "timestamp": "2026-11-12T17:47:39Z",
        "message": {"content": [{"type": "text", "text": text}]},
    }
    out = _map_failed(events=[event])
    assert (out.outcome, out.transient_kind) == ("transient", "rate_limit")
    assert out.limit_note == text
    assert out.limit_reset_at == CLAUDE_NOW.replace(microsecond=0) + hx.CLAUDE_LIMIT_DEFAULT_WAIT
    out = _map_failed(stderr=text)
    assert (out.outcome, out.transient_kind) == ("transient", "rate_limit")
    assert out.limit_reset_at is not None


def test_claude_limit_text_without_error_flag_is_ignored():
    event = {"message": {"content": [{"type": "text", "text": "limit reached"}]}}
    assert hx.stream_rate_limit([event]) is None


CLAUDE_SYNTHETIC_FIXTURE = (
    Path(__file__).parent / "fixtures" / "claude_max_5h_limit_stdout_synthetic.jsonl"
)


def _synthetic_event(text: str | None = None, model: str = "<synthetic>") -> dict:
    """The constructed stdout shape: model `<synthetic>`, zero usage, no
    isApiErrorMessage/apiError fields."""
    event = json.loads(CLAUDE_SYNTHETIC_FIXTURE.read_text().strip())
    assert "isApiErrorMessage" not in event and "apiError" not in event
    event["message"]["model"] = model
    if text is not None:
        event["message"]["content"][0]["text"] = text
    return event


def test_synthetic_limit_event_without_the_flag_is_rate_limit():
    before = datetime.now(UTC)
    out = _map_failed(events=[_synthetic_event()])
    assert (out.outcome, out.transient_kind) == ("transient", "rate_limit")
    assert out.fail_kind is None
    # "resets 12:20am (UTC)": the next 00:20 UTC
    reset = out.limit_reset_at
    assert reset is not None and (reset.hour, reset.minute) == (0, 20)
    assert before < reset <= datetime.now(UTC) + timedelta(days=1)
    assert len(out.synthetic_raw) == 1 and "<synthetic>" in out.synthetic_raw[0]


def test_synthetic_event_5xx_is_transient_and_auth_is_infra():
    out = _map_failed(events=[_synthetic_event("API Error: 503 service unavailable")])
    assert (out.outcome, out.transient_kind) == ("transient", "server_error")
    out = _map_failed(events=[_synthetic_event("API Error: Connection error. (ECONNRESET)")])
    assert (out.outcome, out.transient_kind) == ("transient", "server_error")
    out = _map_failed(events=[_synthetic_event('{"type":"authentication_error"}')])
    assert out.outcome == "infra"


def test_limit_text_from_a_real_model_is_not_a_limit():
    out = _map_failed(events=[_synthetic_event(model="claude-sonnet-5-5")])
    assert out.outcome == "fix"
    assert out.fail_kind == "headless_crash"
    assert out.synthetic_raw == []
    # a synthetic model that spent tokens is model text too
    spent = _synthetic_event()
    spent["message"]["usage"]["output_tokens"] = 12
    assert hx.stream_rate_limit([spent]) is None


def test_unclassified_exit_is_classified_from_the_transcript_tail(tmp_path):
    flagged = CLAUDE_5H_FIXTURE.read_text().strip()
    plain = json.dumps({"type": "user", "message": {"content": "go"}})
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("\n".join([plain, flagged, plain]) + "\n")

    def mapped(path: Path):
        return hx.map_outcome(
            exit_code=1, stderr="", stream=hx.StreamReader((), lambda _p: None),
            config=make_config(), duration_ms=1, transcript_path=path,
        )

    out = mapped(transcript)
    assert (out.outcome, out.transient_kind) == ("transient", "rate_limit")
    assert out.limit_reset_at == CLAUDE_5H_RESET
    assert (out.reason or "").endswith(" (from transcript)")
    assert out.transcript_path == str(transcript)
    # the tail only: an old error in a resumed session does not match
    transcript.write_text("\n".join([flagged] + [plain] * 20) + "\n")
    assert mapped(transcript).fail_kind == "headless_crash"
    # an unreadable transcript falls through
    assert mapped(tmp_path / "gone.jsonl").fail_kind == "headless_crash"


def test_unexplained_exit_reason_says_what_is_known():
    stream = hx.StreamReader((), lambda _p: None)
    stream.feed(json.dumps({
        "type": "user",
        "message": {"content": [{"type": "tool_result", "content": "1 file changed"}]},
    }))
    stream.feed(json.dumps({
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": "running the tests next"}]},
    }))

    def mapped(exit_code: int, stderr: str = ""):
        return hx.map_outcome(
            exit_code=exit_code, stderr=stderr, stream=stream, config=make_config(),
            duration_ms=1167797, transcript_path=None,
        )

    out = mapped(1)
    assert (out.outcome, out.fail_kind) == ("fix", "headless_crash")
    assert re.fullmatch(
        r"headless exit 1: no result event; ran 1167\.8s; exited 20[0-9:TZ-]+; "
        r"tool calls 0; last event assistant: running the tests next; stderr empty",
        out.reason,
    )
    assert "headless exit -9 (SIGKILL): " in mapped(-9).reason
    assert mapped(1, "fatal: boom\n").reason.endswith("; stderr: fatal: boom")
    # a result event: its subtype, and its error text as the last error event
    stream.feed(json.dumps({
        "type": "result", "subtype": "error_during_execution", "is_error": True,
        "result": "something broke",
    }))
    reason = mapped(1).reason
    assert "result subtype=error_during_execution" in reason
    assert "last error event: something broke" in reason
    assert "(no stderr)" not in reason


def test_key_in_a_synthetic_event_is_redacted():
    def mapped(text: str):
        stream = hx.StreamReader((SECRET_KEY,), lambda _p: None)
        stream.feed(json.dumps(_synthetic_event(text)))
        return hx.map_outcome(
            exit_code=1, stderr="", stream=stream,
            config=make_config(api_key=SECRET_KEY), duration_ms=1, transcript_path=None,
        )

    crashed = mapped(f"something odd with {SECRET_KEY}")
    assert crashed.fail_kind == "headless_crash"
    assert "last error event: something odd with [REDACTED" in crashed.reason
    limited = mapped(f"You've hit your 5-hour limit {SECRET_KEY}")
    assert limited.transient_kind == "rate_limit"
    for out in (crashed, limited):
        assert out.synthetic_raw
        assert SECRET_KEY not in out.reason
        assert SECRET_KEY not in json.dumps(out.synthetic_raw)


def test_headless_synthetic_limit_requeues_and_holds_the_provider(
    tmp_path, monkeypatch, gateway
):
    client = _headless_client(tmp_path, monkeypatch, gateway, "synthlimit")
    try:
        model = _seed_provider(client)
        sid = _run_headless_story(client, tmp_path, model, "SyntheticLimited")
        s = wait_for_status(client, sid, ("queued", "failed"))
        assert s["status"] == "queued", "a synthetic limit event must requeue the story"
        assert not [
            e for e in _events(client, sid, "status") if e["data"].get("to") == "failed"
        ]
        holds = client.get("/api/v1/providers/limits").json()
        entry = next(h for h in holds if h["provider_id"] == "echo")
        notes = [e["data"] for e in _events(client, sid, "note")]
        limit_notes = [n for n in notes if n.get("provider_limit")]
        assert limit_notes and limit_notes[0]["reset_at"]
        assert limit_notes[0]["reset_at"] == entry["until"] == limit_notes[0]["held_until"]
        raw_notes = [n for n in notes if n.get("headless_synthetic_raw")]
        assert raw_notes and "<synthetic>" in raw_notes[0]["lines"][0]
        assert raw_notes[0]["feedback"] is False
        _no_key_anywhere(client, sid)
    finally:
        client.__exit__(None, None, None)


def test_internal_project_story_code_stage_runs_headless(tmp_path, monkeypatch, gateway):
    """Headless-only 8: the pump coder is gone. A story of an executor=internal
    project (no per-story override) runs its CODE stage on the CLI, and the
    app gateway never sees a CODE REQUEST."""
    gw = PromptRecordingGateway()
    client = _headless_client(tmp_path, monkeypatch, gateway, "ok", app_gateway=gw)
    try:
        model = _seed_provider(client)
        proj = client.post(
            "/api/v1/projects",
            json={
                "name": "demo",
                "root": _init_repo(tmp_path / "repo-dir"),
                "executor": "internal",
            },
        ).json()
        story = client.post(
            "/api/v1/stories",
            json={"title": "Internal", "project_id": proj["id"], "model": model},
        ).json()
        assert story["execution"] == "internal"
        client.post(f"/api/v1/stories/{story['id']}/queue")
        wait_for_status(client, story["id"], "human_review")
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        final = wait_for_status(client, story["id"], ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        results = [
            e for e in _events(client, story["id"], "note") if e["data"].get("headless_result")
        ]
        assert results, "expected a headless_result note"
        assert not [p for p in gw.prompts if p.startswith("=== CODE REQUEST ===")]
    finally:
        client.__exit__(None, None, None)


# ---- unrecognized_model: probable Max limit (17/18 Nov incident) -----------

UNRECOGNIZED_MODEL_STDERR = (
    Path(__file__).parent / "fixtures" / "claude_max_unrecognized_model_20261118.txt"
).read_text()
MAX_MODEL = "claude-max/claude-fable-5-2"


def _executing_max_story(client, tmp_path, model: str = MAX_MODEL) -> str:
    """A story parked in `executing` on a claude-max model, outside the
    scheduler: the helper is called directly."""
    from sqlmodel import Session

    from app.models import Story, StoryStatus

    res = client.post(
        "/api/v1/providers/claude-max/models", json={"model_id": "claude-fable-5-2"}
    )
    assert res.status_code in (200, 201, 409), res.text
    proj = client.post(
        "/api/v1/projects",
        json={"name": "demo", "root": _init_repo(tmp_path / "repo-dir")},
    ).json()
    sid = client.post(
        "/api/v1/stories", json={"title": "max", "project_id": proj["id"]}
    ).json()["id"]
    with Session(client.app.state.story_runner.engine) as db:
        story = db.get(Story, sid)
        story.model = model
        story.status = StoryStatus.EXECUTING
        db.add(story)
        db.commit()
    return sid


def _re_execute(client, sid: str, event: dict | None = None) -> None:
    from sqlmodel import Session

    from app.models import Story, StoryStatus
    from app.runner import record_event

    with Session(client.app.state.story_runner.engine) as db:
        if event is not None:
            record_event(db, sid, "status", event)
        story = db.get(Story, sid)
        story.status = StoryStatus.EXECUTING
        db.add(story)
        db.commit()


def _held_seconds(runner, provider_id: str = "claude-max") -> float:
    (hold,) = [h for h in runner.provider_holds() if h["provider_id"] == provider_id]
    return (datetime.fromisoformat(hold["until"]) - datetime.now(UTC)).total_seconds()


def test_map_outcome_unrecognized_model_is_transient():
    out = _map_failed(stderr=UNRECOGNIZED_MODEL_STDERR)
    assert (out.outcome, out.transient_kind) == ("transient", "unrecognized_model")
    assert out.reason.startswith("headless exit 1: [claude-code:unrecognized_model]")


def test_map_outcome_real_limit_text_wins_over_unrecognized_model():
    out = _map_failed(
        stderr=UNRECOGNIZED_MODEL_STDERR
        + "You've hit your 5-hour limit · resets 7pm (UTC)\n"
    )
    assert (out.outcome, out.transient_kind) == ("transient", "rate_limit")
    assert out.limit_reset_at is not None
    assert (out.limit_reset_at.hour, out.limit_reset_at.minute) == (19, 0)


def test_unrecognized_model_requeues_and_holds_the_provider(client, tmp_path, monkeypatch):
    runner = client.app.state.story_runner
    # race: live scheduler re-picks the story after clear_provider_hold
    client.portal.call(runner.stop)
    monkeypatch.delenv("FUBALA_UNRECOGNIZED_MODEL_HOLD_S", raising=False)
    sid = _executing_max_story(client, tmp_path)
    reason = "headless exit 1: " + UNRECOGNIZED_MODEL_STDERR.strip()
    assert runner._handle_unrecognized_model(sid, MAX_MODEL, reason) is True
    assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "queued"
    last = _events(client, sid, "status")[-1]["data"]
    assert "probable Max limit (unrecognized_model)" in last["note"]
    assert last["provider"] == {"unrecognized_model": True, "model": MAX_MODEL}
    assert 880 < _held_seconds(runner) <= 900

    runner.clear_provider_hold("claude-max")
    monkeypatch.setenv("FUBALA_UNRECOGNIZED_MODEL_HOLD_S", "60")
    _re_execute(client, sid)
    assert runner._handle_unrecognized_model(sid, MAX_MODEL, reason) is True
    assert 40 < _held_seconds(runner) <= 60

    # a non-integer or non-positive value falls back to the default
    for bad in ("abc", "0", "-5"):
        runner.clear_provider_hold("claude-max")
        monkeypatch.setenv("FUBALA_UNRECOGNIZED_MODEL_HOLD_S", bad)
        _re_execute(client, sid, {"from": "executing", "to": "queued"})
        assert runner._handle_unrecognized_model(sid, MAX_MODEL, reason) is True
        assert 880 < _held_seconds(runner) <= 900


def test_real_limit_replaces_probe_hold_and_probe_keeps_longer_hold(
    client, tmp_path, monkeypatch
):
    runner = client.app.state.story_runner
    monkeypatch.delenv("FUBALA_UNRECOGNIZED_MODEL_HOLD_S", raising=False)
    sid = _executing_max_story(client, tmp_path)
    assert runner._handle_unrecognized_model(sid, MAX_MODEL, "boom") is True
    assert _held_seconds(runner) <= 900
    # the real limit message arrives: its reset replaces the probe hold
    real = datetime.now(UTC) + timedelta(hours=3)
    runner.set_provider_hold("claude-max", real, "rate limit (headless): 5-hour limit")
    assert runner.provider_holds()[0]["until"] == real.isoformat()
    # a later probe leaves the longer real hold alone
    _re_execute(client, sid)
    assert runner._handle_unrecognized_model(sid, MAX_MODEL, "boom") is True
    (hold,) = runner.provider_holds()
    assert hold["until"] == real.isoformat()
    assert hold["reason"] == "rate limit (headless): 5-hour limit"


def test_unrecognized_model_hold_seconds_non_positive_falls_back_to_default(monkeypatch):
    """Pins the fallback for a hold of zero or less. Red when
    `hold if hold > 0 else ...` becomes `hold`. The end-to-end test cannot
    catch that, because `set_provider_hold` also falls back to 900 s for a
    reset that is not in the future."""
    from app import runner as runner_mod

    for value in ("0", "-1", "-5"):
        monkeypatch.setenv("FUBALA_UNRECOGNIZED_MODEL_HOLD_S", value)
        assert (
            runner_mod.unrecognized_model_hold_seconds()
            == runner_mod.UNRECOGNIZED_MODEL_HOLD_DEFAULT_SECONDS
        )
    monkeypatch.setenv("FUBALA_UNRECOGNIZED_MODEL_HOLD_S", "60")
    assert runner_mod.unrecognized_model_hold_seconds() == 60


def test_unrecognized_model_not_in_provider_list_fails(client, tmp_path):
    runner = client.app.state.story_runner
    # race: the live scheduler launches the executing story and fails it first
    client.portal.call(runner.stop)
    model = "claude-max/claude-nope-9"
    sid = _executing_max_story(client, tmp_path, model=model)
    assert runner._handle_unrecognized_model(sid, model, "boom") is False
    detail = client.get(f"/api/v1/stories/{sid}").json()
    assert detail["status"] == "failed"
    assert model in detail["error"] and "not in provider model list" in detail["error"]
    assert runner.provider_holds() == []


def test_unrecognized_model_on_a_non_claude_code_provider_fails(client, tmp_path):
    runner = client.app.state.story_runner
    sid = _executing_max_story(client, tmp_path, model="echo/dev")
    assert runner._handle_unrecognized_model(sid, "echo/dev", "boom") is False
    assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "failed"
    assert runner.provider_holds() == []


def test_unrecognized_model_fourth_in_a_row_fails_and_other_event_resets(
    client, tmp_path
):
    runner = client.app.state.story_runner
    sid = _executing_max_story(client, tmp_path)
    for _ in range(3):
        assert runner._handle_unrecognized_model(sid, MAX_MODEL, "boom") is True
        assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "queued"
        _re_execute(client, sid)
    # a status event without the flag (a real-limit requeue) resets the streak
    _re_execute(client, sid, {"from": "executing", "to": "queued", "provider_requeue": True})
    for _ in range(3):
        assert runner._handle_unrecognized_model(sid, MAX_MODEL, "boom") is True
        _re_execute(client, sid)
    assert runner._handle_unrecognized_model(sid, MAX_MODEL, "boom") is False
    detail = client.get(f"/api/v1/stories/{sid}").json()
    assert detail["status"] == "failed"
    assert "4 times in a row" in detail["error"] and MAX_MODEL in detail["error"]


def _unrecognized_model_session(client, monkeypatch, sid: str, status: str) -> None:
    """Run the story's spec + review task with the session of `status`
    (in_progress = spec, ai_review = AI review) ending in the fixture exit, as
    parsed by the Claude Code provider."""
    from sqlmodel import Session

    from app.models import Story
    from app.providers import claude_code as cc
    from app.runner import StoryRunner

    runner = client.app.state.story_runner
    with Session(runner.engine) as db:
        story = db.get(Story, sid)
        model = story.model
        story.status = status
        db.add(story)
        db.commit()

    async def session(self, story_id):
        cc.parse_cli_result(
            "claude-max", "tok", 1, b"", UNRECOGNIZED_MODEL_STDERR, model=model
        )

    async def skipped(self, story_id):
        return None

    spec = status == "in_progress"
    monkeypatch.setattr(StoryRunner, "_generate_spec", session if spec else skipped)
    monkeypatch.setattr(StoryRunner, "_run_ai_review", skipped if spec else session)
    asyncio.run(runner._run_story(sid))


@pytest.mark.parametrize("status", ["in_progress", "ai_review"])
def test_unrecognized_model_in_spec_or_review_session_requeues_and_holds(
    client, tmp_path, monkeypatch, status
):
    runner = client.app.state.story_runner
    client.portal.call(runner.stop)  # race: live scheduler re-picks the requeued story
    monkeypatch.delenv("FUBALA_UNRECOGNIZED_MODEL_HOLD_S", raising=False)
    sid = _executing_max_story(client, tmp_path)
    _unrecognized_model_session(client, monkeypatch, sid, status)
    assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "queued"
    last = _events(client, sid, "status")[-1]["data"]
    assert last["from"] == status
    assert last["provider"] == {"unrecognized_model": True, "model": MAX_MODEL}
    assert 880 < _held_seconds(runner) <= 900

    # the fourth occurrence in a row fails the story
    for _ in range(2):
        _unrecognized_model_session(client, monkeypatch, sid, status)
        assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "queued"
    _unrecognized_model_session(client, monkeypatch, sid, status)
    detail = client.get(f"/api/v1/stories/{sid}").json()
    assert detail["status"] == "failed"
    assert "4 times in a row" in detail["error"] and MAX_MODEL in detail["error"]


@pytest.mark.parametrize("status", ["in_progress", "ai_review"])
def test_unrecognized_model_in_spec_or_review_session_unlisted_model_fails(
    client, tmp_path, monkeypatch, status
):
    runner = client.app.state.story_runner
    model = "claude-max/claude-nope-9"
    sid = _executing_max_story(client, tmp_path, model=model)
    _unrecognized_model_session(client, monkeypatch, sid, status)
    detail = client.get(f"/api/v1/stories/{sid}").json()
    assert detail["status"] == "failed"
    assert model in detail["error"] and "not in provider model list" in detail["error"]
    assert runner.provider_holds() == []


def test_unrecognized_model_during_a_real_limit_hold_waits_and_does_not_count(
    client, tmp_path
):
    runner = client.app.state.story_runner
    sid = _executing_max_story(client, tmp_path)
    real = datetime.now(UTC) + timedelta(hours=3)
    reason = "[claude-max] rate limit: You've hit your 5-hour limit"
    runner.set_provider_hold("claude-max", real, reason)
    for _ in range(5):
        assert runner._handle_unrecognized_model(sid, MAX_MODEL, "boom") is True
        assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "queued"
        last = _events(client, sid, "status")[-1]["data"]
        assert "unrecognized_model" not in last["provider"]
        assert "provider claude-max limited until" in last["note"]
        (hold,) = runner.provider_holds()
        assert (hold["until"], hold["reason"]) == (real.isoformat(), reason)
        _re_execute(client, sid)

    # the hold is cleared (early reset): the 4-in-a-row bound counts from zero
    assert runner.clear_provider_hold("claude-max") is True
    for _ in range(3):
        assert runner._handle_unrecognized_model(sid, MAX_MODEL, "boom") is True
        assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "queued"
        _re_execute(client, sid)
    assert runner._handle_unrecognized_model(sid, MAX_MODEL, "boom") is False
    detail = client.get(f"/api/v1/stories/{sid}").json()
    assert detail["status"] == "failed"
    assert "4 times in a row" in detail["error"]


def test_coder_note_section_with_note_and_marker():
    from app.runner import _coder_note_section

    assert _coder_note_section("mutation table: x") == "## Coder's note\nmutation table: x"
    for empty in (None, "", "  "):
        out = _coder_note_section(empty)
        assert out.startswith("## Coder's note\n")
        assert "no completion note" in out


def test_mcp_coder_note_text_or_marker():
    from app import mcp_tools

    base = {
        "id": "s1", "status": "human_review", "title": "t", "priority": "normal",
        "kind": "code",
    }
    assert "## Coder's note\nall done" in mcp_tools._compact_text(
        {**base, "coder_note": "all done"}
    )
    for empty in (None, ""):
        assert "(no completion note: the coder ended without a summary)" in (
            mcp_tools._compact_text({**base, "coder_note": empty})
        )
    from app.runner import _coder_note_section

    assert _coder_note_section(None) == "## Coder's note\n" + mcp_tools._NO_CODER_NOTE
    assert mcp_tools._coder_note_block({**base, "status": "in_progress"}) is None


# ---- the prompt goes on stdin, never on the command line --------------------


def test_prompt_is_in_no_argv_element_first_or_resumed(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    capture = tmp_path / "capture.txt"
    bindir = install_fake_claude(tmp_path, "runtests", env={"FAKE_CLAUDE_CAPTURE": str(capture)})
    seen: list[list[str]] = []
    real_popen = hx.procs.popen

    def spy(argv, **kw):
        seen.append(list(argv))
        return real_popen(argv, **kw)

    monkeypatch.setattr(hx.procs, "popen", spy)
    config = make_config()
    with on_path(bindir):
        first = hx.run_code_stage(
            story_id="in1", worktree=wt, prompt="FIRST-PROMPT-MARKER", config=config
        )
        hx.run_code_stage(
            story_id="in1",
            worktree=wt,
            prompt="SECOND-PROMPT-MARKER",
            config=config,
            resume_session_id=first.session_id,
            config_dir=first.config_dir,
        )
    assert len(seen) == 2
    assert not any("PROMPT-MARKER" in element for argv in seen for element in argv)
    # every other element, in order, right after -p
    rest = [
        "-p", "--output-format", "stream-json", "--verbose",
        "--permission-mode", "bypassPermissions",
        "--disallowedTools", *hx.DISALLOWED_TOOLS,
        "--max-turns", str(config.max_turns),
    ]  # fmt: skip
    assert seen[0] == [hx.CLAUDE_BIN, *rest]
    assert seen[1] == [hx.CLAUDE_BIN, *rest, "--resume", first.session_id]
    assert Path(f"{capture}.prompt").read_text() == "SECOND-PROMPT-MARKER"


def test_a_300_kb_prompt_reaches_the_cli_complete(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    capture = tmp_path / "argv.txt"
    bindir = install_fake_claude(tmp_path, "capture", env={"FAKE_CLAUDE_CAPTURE": str(capture)})
    prompt = "line \u00e9\u4e2d\r\n" * 30_000
    assert len(prompt.encode()) >= 300_000
    with on_path(bindir):
        out = hx.run_code_stage(story_id="big", worktree=wt, prompt=prompt, config=make_config())
    assert out.outcome == "ok", out.reason
    assert Path(f"{capture}.prompt").read_bytes() == prompt.encode()


def test_a_failing_prompt_write_is_a_fix_and_starts_no_child(tmp_path, monkeypatch):
    def full_disk(*_args, **_kw):
        raise OSError(28, "No space left on device")

    started: list[object] = []
    monkeypatch.setattr(hx.tempfile, "TemporaryFile", full_disk)
    monkeypatch.setattr(hx.procs, "popen", lambda *a, **kw: started.append(a))
    out = hx.run_code_stage(story_id="nospace", worktree=tmp_path, prompt="p", config=make_config())
    assert out.outcome == "fix"
    assert "the prompt could not be written" in out.reason
    assert "No space left on device" in out.reason
    assert not started


HINT = "the run probably ended its own process: "


def _signal_exit_reason(exit_code: int, *commands: str, then_read: bool = False) -> str:
    stream = hx.StreamReader((SECRET_KEY,), lambda _payload: None)
    blocks = [{"type": "tool_use", "name": "Bash", "input": {"command": c}} for c in commands]
    if then_read:
        blocks.append({"type": "tool_use", "name": "Read", "input": {"file_path": "x"}})
    for block in blocks:
        stream.feed(json.dumps({"type": "assistant", "message": {"content": [block]}}))
    out = hx.map_outcome(
        exit_code=exit_code,
        stderr="",
        stream=stream,
        config=make_config(),
        duration_ms=1000,
        transcript_path=None,
    )
    assert out.outcome == "fix"
    return out.reason


@pytest.mark.parametrize("exit_code", [143, 137, -15, -9])
def test_signal_exit_after_a_kill_names_the_command(exit_code):
    command = "ps -eo pid,args | grep '[b]ench' | awk '{print $1}' | xargs kill"
    head, _, rest = _signal_exit_reason(exit_code, "ls", command).partition(": ")
    assert head.startswith(f"headless exit {exit_code}")
    assert rest.startswith(f"{HINT}{command}; ")


def test_the_named_kill_command_is_redacted_then_clipped():
    command = f"pkill -f {SECRET_KEY} " + "x" * 1000
    reason = _signal_exit_reason(143, command)
    assert SECRET_KEY not in reason
    named = reason.split(HINT)[1].split("; ")[0]
    assert named.startswith("pkill -f [REDACTED")
    assert len(named) == hx.CRASH_EXCERPT_CAP and named.endswith("\u2026")


@pytest.mark.parametrize(
    ("exit_code", "commands", "then_read"),
    [
        (143, ("ls",), False),
        (143, ("killall node", "ls"), False),
        (143, ("pkill node",), True),
        (143, ("timeout --kill-after=10 5 true",), False),
        (143, ("cat skill",), False),
        (1, ("pkill node",), False),
    ],
)
def test_other_exits_keep_the_old_text(exit_code, commands, then_read):
    reason = _signal_exit_reason(exit_code, *commands, then_read=then_read)
    assert reason.startswith(f"headless exit {exit_code}: no result event; ")
    assert HINT not in reason
