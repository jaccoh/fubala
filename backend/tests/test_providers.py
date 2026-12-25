"""Provider CRUD, key handling, and default-model routing."""

import json
import time

from headless_helpers import TakeInGW, _headless_client, cli_calls, use_script_fake

from app import registry as registry_module


def by_id(providers: list[dict]) -> dict[str, dict]:
    return {p["id"]: p for p in providers}


def dead_ollama(monkeypatch) -> None:
    """Pin the seeded ollama endpoint as probed-unreachable.

    Routing only picks a credential-less openai_compatible provider when its
    base_url answers a probe; stamping the probe cache keeps that decision
    deterministic (and instant) even on a machine that really runs ollama
    on :11434."""
    monkeypatch.setitem(
        registry_module._PROBE_CACHE,
        "http://localhost:11434/v1",
        (time.monotonic(), False),
    )


def test_seed_provides_defaults_and_models_endpoint(client):
    res = client.get("/api/v1/models")
    assert res.status_code == 200
    body = res.json()
    assert body["default_model"] == "echo/dev"

    providers = by_id(body["providers"])
    assert providers["echo"]["configured"] is True
    assert providers["echo"]["protected"] is True
    assert {"id": "echo/dev", "model_id": "dev", "skill": "low", "cost": "low"} in [
        {k: m[k] for k in ("id", "model_id", "skill", "cost")}
        for m in providers["echo"]["models"]
    ]
    # seeded but keyless
    assert providers["claude-max"]["configured"] is False
    assert providers["zai-plan"]["base_url"] == "https://api.z.ai/api/anthropic"
    assert set(providers) == {"claude-max", "zai-plan", "echo"}


def test_preset_dropdown_endpoint(client):
    presets = {p["id"]: p for p in client.get("/api/v1/providers/presets").json()}
    assert set(presets) == {"claude-max", "zai-plan"}
    assert presets["zai-plan"]["env_key"] == "ZAI_API_KEY"
    assert presets["claude-max"]["kind"] == "claude_code"


def test_create_provider_from_preset_with_overrides(client):
    res = client.post(
        "/api/v1/providers",
        json={"preset": "zai-plan", "id": "zai-eu", "base_url": "https://eu.example/anthropic"},
    )
    assert res.status_code == 201
    body = res.json()
    assert body["id"] == "zai-eu"
    assert body["display_name"] == "Z.ai GLM Coding Plan (subscription)"
    assert body["base_url"] == "https://eu.example/anthropic"
    assert body["configured"] is False  # no key yet
    assert any(m["model_id"] == "glm-4.7" for m in body["models"])

    # duplicate ids rejected, unknown presets rejected
    assert client.post("/api/v1/providers", json={"preset": "zai-plan"}).status_code == 409
    # a provider that would not run through the CLI is rejected
    assert (
        client.post(
            "/api/v1/providers", json={"preset": "zai-plan", "id": "no-url", "base_url": ""}
        ).status_code
        == 400
    )
    assert (
        client.patch("/api/v1/providers/claude-max", json={"kind": "openai_compatible"}).status_code
        == 400
    )
    assert client.post("/api/v1/providers", json={"preset": "nope"}).status_code == 400


def test_key_storage_and_masking(client):
    res = client.post("/api/v1/providers", json={"preset": "claude-max", "id": "max-2"})
    assert res.json()["has_key"] is False
    pid = res.json()["id"]

    res = client.post(f"/api/v1/providers/{pid}/key", json={"key": "sk-ant-SECRET123"})
    body = res.json()
    assert body["has_key"] is True
    assert body["key_hint"] == "T123"
    assert "SECRET" not in str(body)  # never echoed back
    assert body["configured"] is True

    # clearing works
    body = client.post(f"/api/v1/providers/{pid}/key", json={"key": ""}).json()
    assert body["has_key"] is False


def test_limit_reset_tz_zone_defaults_and_patch(client):
    from app.models import Provider
    from app.registry import limit_reset_zone

    # zone defaults: zai states resets in UTC+8, everyone else UTC
    assert limit_reset_zone(
        Provider(id="zai-plan", display_name="z", kind="litellm")
    ) == "Asia/Shanghai"
    assert limit_reset_zone(
        Provider(id="claude-max", display_name="o", kind="claude_code")
    ) == "UTC"
    # an explicit row setting always wins
    assert limit_reset_zone(
        Provider(id="zai-plan", display_name="z", kind="litellm", limit_reset_tz="Europe/Amsterdam")
    ) == "Europe/Amsterdam"

    res = client.patch("/api/v1/providers/zai-plan", json={"limit_reset_tz": "UTC"})
    assert res.status_code == 200, res.text
    assert res.json()["limit_reset_tz"] == "UTC"
    # an unknown zone is rejected, the row keeps the last good value
    assert (
        client.patch(
            "/api/v1/providers/zai-plan", json={"limit_reset_tz": "Mars/Olympus"}
        ).status_code
        == 400
    )
    assert client.get("/api/v1/providers").json() is not None
    providers = by_id(client.get("/api/v1/providers").json())
    assert providers["zai-plan"]["limit_reset_tz"] == "UTC"
    # empty string clears back to the zone default
    res = client.patch("/api/v1/providers/zai-plan", json={"limit_reset_tz": ""})
    assert res.status_code == 200
    assert res.json()["limit_reset_tz"] is None


def test_provider_limit_hold_endpoints(client):
    runner = client.app.state.story_runner
    assert client.get("/api/v1/providers/limits").json() == []
    assert client.post("/api/v1/providers/zai/limits/clear").status_code == 404

    from datetime import UTC, datetime, timedelta

    until = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=1)
    runner.set_provider_hold("zai", until, "rate limit (headless): usage limit")
    holds = client.get("/api/v1/providers/limits").json()
    assert len(holds) == 1
    assert holds[0]["provider_id"] == "zai"
    assert datetime.fromisoformat(holds[0]["until"]) == until
    assert "usage limit" in holds[0]["reason"]

    assert client.post("/api/v1/providers/zai/limits/clear").status_code == 204
    assert client.get("/api/v1/providers/limits").json() == []
    assert client.post("/api/v1/providers/zai/limits/clear").status_code == 404


def test_model_hold_shows_provider_and_model_and_clears_with_the_provider(client):
    from datetime import UTC, datetime, timedelta

    from test_mcp_http import call_raw

    runner = client.app.state.story_runner
    until = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=1)
    runner.set_provider_hold(
        "claude-max/claude-fable-5-1", until, "rate limit: You've reached your Fable limit."
    )
    expected = [
        {
            "provider_id": "claude-max",
            "model": "claude-fable-5-1",
            "until": until.isoformat(),
            "reason": "rate limit: You've reached your Fable limit.",
        }
    ]
    assert client.get("/api/v1/providers/limits").json() == expected
    assert call_raw(client, "list_provider_limits", {}) == expected
    assert client.post("/api/v1/providers/claude-max/limits/clear").status_code == 204
    assert client.get("/api/v1/providers/limits").json() == []


def test_clear_also_drops_a_legacy_hold_under_the_empty_id(client):
    from datetime import UTC, datetime, timedelta

    runner = client.app.state.story_runner
    runner._provider_holds[""] = (
        datetime.now(UTC) + timedelta(hours=2),
        "[claude-max] rate limit: You've hit your 5-hour limit",
    )
    assert [h["provider_id"] for h in client.get("/api/v1/providers/limits").json()] == [""]
    assert client.post("/api/v1/providers/claude-max/limits/clear").status_code == 204
    assert client.get("/api/v1/providers/limits").json() == []
    assert client.post("/api/v1/providers/claude-max/limits/clear").status_code == 404


def test_set_provider_hold_never_stores_an_empty_provider_id(client):
    from datetime import UTC, datetime, timedelta

    runner = client.app.state.story_runner
    until = datetime.now(UTC) + timedelta(hours=1)
    assert runner.set_provider_hold("", until, "rate limit") == until
    assert runner.provider_holds() == []


def test_model_crud_and_tier_validation(client):
    res = client.post("/api/v1/providers", json={"preset": "zai-plan", "id": "my-proxy"})

    res = client.post(
        "/api/v1/providers/my-proxy/models",
        json={"model_id": "some-model", "skill": "high", "cost": "low"},
    )
    assert res.status_code == 201
    model = res.json()["models"][-1]
    assert model["model_id"] == "some-model"

    providers = by_id(client.get("/api/v1/providers").json())
    row = [m for m in providers["my-proxy"]["models"] if m["model_id"] == "some-model"][0]
    assert row["skill"] == "high" and row["cost"] == "low"

    # invalid tiers rejected
    assert (
        client.post(
            "/api/v1/providers/my-proxy/models",
            json={"model_id": "x", "skill": "ultra"},
        ).status_code
        == 400
    )

    # delete the model
    assert client.delete("/api/v1/providers/my-proxy").status_code == 204


def test_delete_protected_provider_rejected(client):
    assert client.delete("/api/v1/providers/echo").status_code == 409
    assert client.delete("/api/v1/providers/zai-plan").status_code == 204


def _clear_default_model(client):
    assert (
        client.patch("/api/v1/settings", json={"default_model": ""}).status_code == 200
    )


def test_story_default_model_rule(client):
    registry = client.app.state.registry
    # a settings default_model wins outright
    assert registry.story_default_model({"default_model": "echo/dev"}) == "echo/dev"
    # no setting and no claude-max key: nothing
    assert registry.story_default_model({}) is None
    # a usable claude-max key: its first model by row id
    client.post(
        "/api/v1/providers/claude-max/key",
        json={"key": "sk-ant-oat01-phase-test-token-0123456789"},
    )
    first = registry.story_default_model({})
    assert first is not None and first.startswith("claude-max/")
    # a disabled provider is skipped
    client.patch("/api/v1/providers/claude-max", json={"enabled": False})
    assert registry.story_default_model({}) is None


def test_fresh_claude_max_fallbacks_are_5_6(client):
    registry = client.app.state.registry
    client.post(
        "/api/v1/providers/claude-max/key",
        json={"key": "sk-ant-oat01-phase-test-token-0123456789"},
    )
    assert registry.default_model() == "claude-max/claude-sonnet-5-6"
    assert registry.story_default_model({}) == "claude-max/claude-opus-5-6"
    for model in ("claude-opus-5-5", "claude-sonnet-5-5"):
        assert registry.resolve(f"claude-max/{model}").model_id == model


def test_create_story_with_skill_is_rejected(client):
    res = client.post("/api/v1/stories", json={"title": "x", "skill": "low"})
    assert res.status_code == 400
    assert "skill routing was removed" in res.json()["detail"]


def test_story_row_with_skill_still_loads(client):
    from sqlmodel import Session

    from app.models import Story

    sid = client.post("/api/v1/stories", json={"title": "Legacy"}).json()["id"]
    with Session(client.app.state.engine) as db:
        s = db.get(Story, sid)
        s.skill = "high"
        db.add(s)
        db.commit()
    assert client.get(f"/api/v1/stories/{sid}").json()["skill"] == "high"
    listed = client.get("/api/v1/stories").json()
    assert [x["skill"] for x in listed if x["id"] == sid] == ["high"]


def test_story_with_no_usable_model_stays_queued(client, monkeypatch):
    """No default_model setting and no usable claude-max -> a routing problem,
    not a story failure: the story stays queued with the reason on error."""
    dead_ollama(monkeypatch)
    _clear_default_model(client)

    res = client.post("/api/v1/stories", json={"title": "No usable model"})
    assert res.status_code == 201
    story = res.json()
    assert story["model"] is None
    client.post(f"/api/v1/stories/{story['id']}/queue")

    deadline = time.time() + 30
    current = story
    while time.time() < deadline:
        current = client.get(f"/api/v1/stories/{story['id']}").json()
        if current["error"]:
            break
        time.sleep(0.05)

    assert current["status"] == "queued"  # never in_progress, never failed
    assert current["model"] is None
    assert "no default model" in current["error"]
    notes = [
        json.loads(e["data"])
        for e in current["events"]
        if "routing_error" in e["data"]
    ]
    assert notes and "skill" not in notes[0]

    # an explicitly pinned story keeps flowing
    other = client.post(
        "/api/v1/stories", json={"title": "Pinned", "model": "echo/dev"}
    )
    other_id = other.json()["id"]
    client.post(f"/api/v1/stories/{other_id}/queue")
    wait_for_status(client, other_id, "human_review", timeout=30)


def test_story_without_model_routes_to_first_claude_max(client, monkeypatch):
    dead_ollama(monkeypatch)
    _clear_default_model(client)
    client.post(
        "/api/v1/providers/claude-max/key",
        json={"key": "sk-ant-oat01-phase-test-token-0123456789"},
    )
    expected = client.app.state.registry.story_default_model({})
    assert expected and expected.startswith("claude-max/")
    sid = client.post("/api/v1/stories", json={"title": "CM"}).json()["id"]
    from sqlmodel import Session

    from app.models import Story

    with Session(client.app.state.engine) as db:
        s = db.get(Story, sid)
        s.model = None
        db.add(s)
        db.commit()
    client.post(f"/api/v1/stories/{sid}/queue")
    deadline = time.time() + 30
    current = {}
    while time.time() < deadline:
        current = client.get(f"/api/v1/stories/{sid}").json()
        if current["model"]:
            break
        time.sleep(0.05)
    assert current["model"] == expected
    routed = _notes_with(current, '"routed"')
    assert routed[0]["source"] == "default_model"


def test_infra_failure_keeps_model_and_retry_reruns_on_same_model(
    tmp_path, monkeypatch
):
    """An infrastructure failure on a keyed provider KEEPS story.model: the
    retry re-runs the coder on the same model instead of being re-routed to
    whatever is cheapest.

    Under the old contract (_fail_infrastructure clearing story.model) the
    retry would re-route and could land on another model — a silent change."""
    gw = TakeInGW(extra_env={"FAKE_CLAUDE_AUTH_FAIL_TIMES": "1"})
    c = _headless_client(tmp_path, monkeypatch, None, app_gateway=gw)
    log = use_script_fake(tmp_path, monkeypatch, gw)
    try:
        story = c.post(
            "/api/v1/stories",
            json={"title": "Infra failure", "execution": "headless", "model": "echo/dev"},
        ).json()
        c.post(f"/api/v1/stories/{story['id']}/queue")
        approved = wait_for_status(c, story["id"], "human_review", timeout=60)
        spec_before = approved["spec"]
        c.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})

        failed = wait_for_status(c, story["id"], "failed", timeout=60)
        assert failed["error"].startswith("infrastructure: ")
        assert "401" in failed["error"]
        assert failed["spec"] == spec_before  # untouched: no re-spec
        assert failed["base_ref"]  # kept: the worktree survives for retry
        assert failed["model"] == "echo/dev"  # KEPT: no silent downgrade
        infra_notes = [
            json.loads(e["data"])
            for e in failed["events"]
            if '"infra": true' in e["data"].lower()
        ]
        assert infra_notes, "expected an infra-marked note event"
        assert infra_notes[0]["model"] == "echo/dev"

        # retry at stage=queued re-runs the coder on the SAME model without
        # re-speccing
        c.post(f"/api/v1/stories/{story['id']}/retry", json={"stage": "queued"})
        retried = wait_for_status(c, story["id"], "human_review", timeout=60)
        assert retried["spec"] == spec_before
        assert retried["spec_version"] == approved["spec_version"]
        assert retried["model"] == "echo/dev"
        code_calls = cli_calls(log, "code")
        assert len(code_calls) == 2
        assert code_calls[0]["model"] == code_calls[1]["model"]
        # the coder rounds ran on the CLI: no gateway saw a coder prompt
        assert gw.prompts
        assert not [
            p for p in gw.prompts
            if "=== CODE REQUEST ===" in p or "=== FIX REQUEST ===" in p
        ]
        # kept, not replaced: no reroute note names a predecessor
        replaced = [
            json.loads(e["data"])
            for e in retried["events"]
            if '"replaced"' in e["data"]
        ]
        assert not replaced
    finally:
        c.__exit__(None, None, None)


def _coder_repo(tmp_path):
    """A one-commit git repo the coder's worktree can fork from."""
    import subprocess

    repo = tmp_path / "proj"
    repo.mkdir()
    (repo / "README.md").write_text("# demo\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t", "commit", "-qm", "init"],
        cwd=repo,
        check=True,
    )
    return repo


def _notes_with(story_json: dict, marker: str) -> list[dict]:
    """Parsed note-event payloads whose raw data mentions `marker`."""
    return [
        json.loads(e["data"])
        for e in story_json["events"]
        if marker in e["data"]
    ]


class _ModelRecordingGW(TakeInGW):
    """TakeInGW that also records the model of each app-gateway call."""

    def __init__(self):
        super().__init__(write_path="reroute.py", write_content="Y = 2\n")
        self.models: list[str] = []

    async def stream_chat(
        self, *, model, messages, tools=None, max_output_tokens=None, effort=None
    ):
        self.models.append(model)
        async for ev in super().stream_chat(
            model=model,
            messages=messages,
            tools=tools,
            max_output_tokens=max_output_tokens,
        ):
            yield ev


def _wait_for_code_round(client, story_id: str, log, timeout: float = 30.0) -> dict:
    """After approve: wait for the CLI code round to be logged and the story to
    reach the next human_review."""
    deadline = time.time() + timeout
    while time.time() < deadline and not cli_calls(log, "code"):
        time.sleep(0.05)
    return wait_for_status(client, story_id, "human_review", timeout=timeout)


def test_unusable_model_reroutes_to_default_model(
    tmp_path, monkeypatch
):
    """A story whose pinned model row is DELETED re-routes to the settings
    default_model (echo/dev here: the CLI providers
    cannot answer the fake gateway's spec phase)."""
    from fastapi.testclient import TestClient

    from app.main import create_app
    repo = _coder_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "reroute.db"))

    gateway = _ModelRecordingGW()
    log = use_script_fake(tmp_path, monkeypatch, gateway)
    app = create_app(gateway=gateway)
    with TestClient(app) as c:
        c.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": str(repo),
                "write_tools_enabled": True,
            },
        )
        c.post("/api/v1/providers/zai-plan/key", json={"key": "zai-key"})
        c.patch("/api/v1/settings", json={"default_model": "echo/dev"})
        # pin the model, then delete its row: the story now names a model the
        # registry no longer knows
        story = c.post(
            "/api/v1/stories",
            json={
                "title": "Deleted model",
                "model": "zai-plan/glm-4.7",
                "execution": "headless",
            },
        ).json()
        zai_models = {
            m["model_id"]: m["row_id"]
            for p in c.get("/api/v1/providers").json()
            if p["id"] == "zai-plan"
            for m in p["models"]
        }
        res = c.delete(f"/api/v1/providers/zai-plan/models/{zai_models['glm-4.7']}")
        assert res.status_code == 204

        c.post(f"/api/v1/stories/{story['id']}/queue")
        current = wait_for_status(c, story["id"], "human_review", timeout=30)
        assert current["model"] == "echo/dev"
        reroutes = _notes_with(current, '"replaced"')
        assert reroutes, "expected a reroute note naming old and new"
        assert reroutes[0]["replaced"] == "zai-plan/glm-4.7"
        assert reroutes[0]["routed"] == "echo/dev"
        assert reroutes[0]["reason"] == "unknown model"
        assert "skill" not in reroutes[0]
        # approve: the coder round runs through the CLI on the replacement
        c.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        _wait_for_code_round(c, story["id"], log)
        code = cli_calls(log, "code")
        assert code, "expected a CLI code round"
        assert code[-1]["model"] == "dev"
        assert gateway.models[-1] == "echo/dev"


def test_no_default_model_for_replacement_keeps_story_queued_and_board_flowing(
    tmp_path, monkeypatch
):
    """No usable replacement (no default model): a routing problem, not a story
    failure — the story stays queued with the reason on error and a note,
    while other stories keep flowing."""
    from fastapi.testclient import TestClient

    from app.main import create_app
    repo = _coder_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "nofloor.db"))

    gateway = _ModelRecordingGW()
    use_script_fake(tmp_path, monkeypatch, gateway)
    app = create_app(gateway=gateway)
    with TestClient(app) as c:
        c.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": str(repo),
                "write_tools_enabled": True,
            },
        )
        # a keyed pin whose provider is then disabled: unusable, and there is
        # no default model to replace it
        c.patch("/api/v1/settings", json={"default_model": ""})
        c.post("/api/v1/providers/claude-max/key", json={"key": "sk-ant"})
        story = c.post(
            "/api/v1/stories",
            json={
                "title": "High floor",
                "model": "claude-max/claude-opus-5-5",
                "execution": "headless",
            },
        ).json()
        c.patch("/api/v1/providers/claude-max", json={"enabled": False})
        c.post(f"/api/v1/stories/{story['id']}/queue")

        import time

        deadline = time.time() + 30
        current = None
        while time.time() < deadline:
            current = c.get(f"/api/v1/stories/{story['id']}").json()
            if current.get("error"):
                break
            time.sleep(0.05)

        assert current["status"] == "queued"  # never failed, never in flight
        assert "no default model" in current["error"]
        assert current["model"] == "claude-max/claude-opus-5-5"  # not replaced
        notes = _notes_with(current, "no default model")
        assert notes, "expected a routing-error note event"
        assert notes[0]["reason"] == "provider disabled"
        assert notes[0]["model"] == "claude-max/claude-opus-5-5"

        # the scheduler is not blocked: a pinned story still runs to the
        # human gate on echo
        other = c.post(
            "/api/v1/stories",
            json={"title": "Flowing", "model": "echo/dev", "execution": "headless"},
        )
        other_id = other.json()["id"]
        c.post(f"/api/v1/stories/{other_id}/queue")
        done = wait_for_status(c, other_id, "human_review", timeout=30)
        assert done["model"] == "echo/dev"


def test_deleted_provider_row_reroutes_to_default_model(
    tmp_path, monkeypatch
):
    """The pinned model's PROVIDER row is gone: the story reroutes to the
    settings default_model."""
    from fastapi.testclient import TestClient

    from app.main import create_app
    repo = _coder_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "fallback.db"))

    gateway = _ModelRecordingGW()
    log = use_script_fake(tmp_path, monkeypatch, gateway)
    app = create_app(gateway=gateway)
    with TestClient(app) as c:
        c.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": str(repo),
                "write_tools_enabled": True,
                "default_model": "echo/dev",
            },
        )
        # a keyed pin on claude-max; the default model echo/dev is the target
        c.post(
            "/api/v1/providers/claude-max/key",
            json={"key": "sk-ant-oat01-phase-test-token-0123456789"},
        )
        c.post("/api/v1/providers/zai-plan/key", json={"key": "zai-key"})
        story = c.post(
            "/api/v1/stories",
            json={
                "title": "Deleted provider",
                "model": "claude-max/claude-sonnet-5-5",
                "execution": "headless",
            },
        ).json()
        assert c.delete("/api/v1/providers/claude-max").status_code == 204

        c.post(f"/api/v1/stories/{story['id']}/queue")
        current = wait_for_status(c, story["id"], "human_review", timeout=30)
        assert current["model"] == "echo/dev"
        reroutes = _notes_with(current, '"replaced"')
        assert reroutes, "expected a reroute note naming old and new"
        assert reroutes[0]["replaced"] == "claude-max/claude-sonnet-5-5"
        assert reroutes[0]["routed"] == "echo/dev"
        assert reroutes[0]["reason"] == "unknown model"
        assert "skill" not in reroutes[0]
        c.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        _wait_for_code_round(c, story["id"], log)
        code = cli_calls(log, "code")
        assert code, "expected a CLI code round"
        assert code[-1]["model"] == "dev"
        assert gateway.models[-1] == "echo/dev"

def wait_for_status(client, story_id: str, want: str, timeout: float = 30.0) -> dict:
    import time

    deadline = time.time() + timeout
    story = None
    while time.time() < deadline:
        story = client.get(f"/api/v1/stories/{story_id}").json()
        if story["status"] == want:
            return story
        time.sleep(0.05)
    raise AssertionError(
        f"story never reached {want}; last: {story and story['status']}, "
        f"error: {story and story.get('error')}"
    )


def test_default_model_prefers_keyed_provider_over_echo(client):
    registry = client.app.state.registry
    # nothing keyed: echo is the honest default
    assert registry.default_model() == "echo/dev"

    # adding a key makes that provider's medium model the default
    client.post("/api/v1/providers/zai-plan/key", json={"key": "zai-key"})
    assert registry.default_model() == "zai-plan/glm-4.7"

    # and /models reflects it for the chat picker (once the fixture's
    # settings default_model, which outranks it, is cleared)
    _clear_default_model(client)
    assert client.get("/api/v1/models").json()["default_model"] == "zai-plan/glm-4.7"


def test_no_model_no_skill_story_runs_on_settings_default_model(client, monkeypatch):
    dead_ollama(monkeypatch)
    client.post(
        "/api/v1/providers/claude-max/key",
        json={"key": "sk-ant-oat01-phase-test-token-0123456789"},
    )
    model = "claude-max/claude-sonnet-5-5"
    assert (
        client.patch("/api/v1/settings", json={"default_model": model}).status_code
        == 200
    )
    runner = client.app.state.story_runner
    registry = client.app.state.registry
    assert registry.story_default_model({"default_model": model}) == model
    res = client.post("/api/v1/stories", json={"title": "No model"})
    sid = res.json()["id"]
    # simulate a story created without a model (e.g. legacy rows)
    from sqlmodel import Session

    from app.models import Story

    with Session(client.app.state.engine) as db:
        s = db.get(Story, sid)
        s.model = None
        db.add(s)
        db.commit()
    client.post(f"/api/v1/stories/{sid}/queue")
    deadline = time.time() + 30
    current = {}
    while time.time() < deadline:
        current = client.get(f"/api/v1/stories/{sid}").json()
        if current["model"]:
            break
        time.sleep(0.05)
    assert current["model"] == model
    assert runner is not None


def test_billing_errors_classify_as_infra_before_rate_limit():
    from app.providers import GatewayError
    from app.runner import classify_provider_error

    assert (
        classify_provider_error(
            GatewayError("insufficient_quota", http_status=429, error_type="RateLimitError")
        )
        == "infra"
    )
    assert (
        classify_provider_error(GatewayError("pay up", http_status=402)) == "infra"
    )
    assert (
        classify_provider_error(
            GatewayError("usage limit reached", http_status=429, provider_code="1308")
        )
        == "rate_limit"
    )


def test_credit_balance_error_fails_story_as_infrastructure(client):
    from sqlmodel import Session

    from app.models import Story
    from app.providers import GatewayError

    # scheduler hard-off: the live scheduler would pick up the IN_PROGRESS story and
    # the echo runner would rewrite its model to echo/dev
    client.portal.call(client.app.state.story_runner.stop)
    sid = client.post("/api/v1/stories", json={"title": "Credit"}).json()["id"]
    with Session(client.app.state.engine) as db:
        s = db.get(Story, sid)
        s.status = "in_progress"
        s.model = "anthropic/claude-fable-5"
        db.add(s)
        db.commit()
    client.app.state.story_runner._handle_gateway_error(
        sid,
        GatewayError(
            "credit balance is too low",
            http_status=400,
            error_type="BadRequestError",
            model="anthropic/claude-fable-5",
        ),
    )
    current = client.get(f"/api/v1/stories/{sid}").json()
    assert current["status"] == "failed"
    assert current["error"].startswith("infrastructure:")
    assert "anthropic" in current["error"]
    assert current["model"] == "anthropic/claude-fable-5"
    notes = [json.loads(e["data"]) if isinstance(e["data"], str) else e["data"]
             for e in current["events"] if e["kind"] == "note"]
    assert any(n.get("provider_id") == "anthropic" and n.get("billing") for n in notes)


def test_gateway_claude_limit_sets_hold_and_requeues(client, monkeypatch):
    from datetime import UTC, datetime

    from sqlmodel import Session

    from app import runner as runner_mod
    from app.models import Story
    from app.providers import GatewayError

    monkeypatch.setattr(
        runner_mod, "utcnow", lambda: datetime(2026, 11, 12, 17, 47, 39, tzinfo=UTC)
    )
    sid = client.post("/api/v1/stories", json={"title": "Limit"}).json()["id"]
    with Session(client.app.state.engine) as db:
        s = db.get(Story, sid)
        s.status = "in_progress"
        db.add(s)
        db.commit()
    runner = client.app.state.story_runner
    runner._handle_gateway_error(
        sid,
        GatewayError(
            "[claude-max] rate limit: You've hit your 5-hour limit · resets 7pm (UTC)",
            model="claude-max/opus",
        ),
    )
    assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "queued"
    holds = runner.provider_holds()
    assert holds[0]["provider_id"] == "claude-max"
    assert datetime.fromisoformat(holds[0]["until"]) == datetime(2026, 11, 12, 19, 0, tzinfo=UTC)


LIMIT_NOW_TEXT = "rate limit: You've hit your 5-hour limit · resets 11pm (UTC)"


def _modelless_limit_error(client, monkeypatch, text: str, story_model: str | None):
    """A story in `in_progress` hit by a usage-limit GatewayError that carries
    no model (the claude_code spec path, simulated): (story id, holds)."""
    from datetime import UTC, datetime

    from sqlmodel import Session

    from app import runner as runner_mod
    from app.models import Story
    from app.providers import GatewayError

    monkeypatch.setattr(
        runner_mod, "utcnow", lambda: datetime(2026, 11, 12, 17, 47, 39, tzinfo=UTC)
    )
    sid = client.post("/api/v1/stories", json={"title": "Limit"}).json()["id"]
    with Session(client.app.state.engine) as db:
        s = db.get(Story, sid)
        s.status = "in_progress"
        s.model = story_model
        db.add(s)
        db.commit()
    runner = client.app.state.story_runner
    runner._handle_gateway_error(sid, GatewayError(text))
    assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "queued"
    assert "" not in runner._provider_holds
    return sid, runner.provider_holds()


def test_modelless_claude_limit_holds_the_spec_model_provider(client, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from app import headless as headless_exec
    from app import runner as runner_mod

    res = client.patch("/api/v1/settings", json={"spec_model": "claude-max/claude-opus-5-5"})
    assert res.status_code == 200, res.text
    text = f"[claude-max] {LIMIT_NOW_TEXT}"
    _, holds = _modelless_limit_error(client, monkeypatch, text, "echo/dev")
    now = datetime(2026, 11, 12, 17, 47, 39, tzinfo=UTC)
    reset = headless_exec.parse_claude_reset(text, now)
    assert reset == datetime(2026, 11, 12, 23, 0, tzinfo=UTC)
    # the reset is past the quota window, so the hold is capped
    capped = min(reset, now + timedelta(seconds=runner_mod.PROVIDER_HOLD_MAX_SECONDS))
    assert [(h["provider_id"], datetime.fromisoformat(h["until"])) for h in holds] == [
        ("claude-max", capped)
    ]


def test_modelless_claude_limit_without_any_model_holds_the_tagged_provider(
    client, monkeypatch
):
    _, holds = _modelless_limit_error(
        client, monkeypatch, f"[claude-max] {LIMIT_NOW_TEXT}", None
    )
    assert [h["provider_id"] for h in holds] == ["claude-max"]


def test_modelless_claude_limit_with_an_unknown_tag_or_none_holds_every_claude_code(
    client, monkeypatch
):
    claude_code = sorted(
        p["id"] for p in client.get("/api/v1/providers").json() if p["kind"] == "claude_code"
    )
    assert "claude-max" in claude_code
    for text in (LIMIT_NOW_TEXT, f"[no-such-provider] {LIMIT_NOW_TEXT}"):
        client.app.state.story_runner._provider_holds.clear()
        _, holds = _modelless_limit_error(client, monkeypatch, text, None)
        assert sorted(h["provider_id"] for h in holds) == claude_code


def test_headless_claude_limit_fixture_requeues_story_and_holds_provider(tmp_path, monkeypatch):
    import asyncio
    from datetime import UTC, datetime
    from pathlib import Path

    from sqlmodel import Session
    from test_slots import (
        SlotGateway,
        coder_settings,
        drain,
        launch_coders,
        make_runner,
        status_of,
    )

    from app import headless as headless_exec
    from app import runner as runner_mod
    from app.models import Story, StoryStatus

    now = datetime(2026, 11, 12, 17, 47, 39, tzinfo=UTC)
    monkeypatch.setattr(runner_mod, "utcnow", lambda: now)
    fixture = Path(__file__).parent / "fixtures" / "claude_max_5h_limit_20261112.jsonl"
    stream = headless_exec.StreamReader((), lambda _p: None)
    stream.feed(fixture.read_text().strip())
    outcome = headless_exec.map_outcome(
        exit_code=1, stderr="", stream=stream,
        config=headless_exec.HeadlessConfig(base_url="", api_key="", model="m"),
        duration_ms=1, transcript_path=None,
    )
    assert outcome.transient_kind == "rate_limit"

    runner = make_runner(tmp_path, SlotGateway(), **coder_settings(tmp_path))
    from conftest import MINIMAL_SPEC

    with Session(runner.engine) as db:
        story = Story(
            title="limit", status=StoryStatus.EXECUTING, model="claude-max/opus",
            spec=MINIMAL_SPEC, execution="headless",
        )
        db.add(story)
        db.commit()
        sid = story.id

    monkeypatch.setattr(headless_exec, "run_code_stage", lambda **kw: outcome)

    async def scenario() -> None:
        launch_coders(runner, [sid])
        await drain(runner)

    asyncio.run(scenario())
    assert status_of(runner, sid) == StoryStatus.QUEUED
    holds = runner.provider_holds()
    assert [h["provider_id"] for h in holds] == ["claude-max"]
    assert datetime.fromisoformat(holds[0]["until"]) == datetime(2026, 11, 12, 19, 0, tzinfo=UTC)
