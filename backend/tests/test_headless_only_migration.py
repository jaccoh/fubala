"""Headless-only: _migrate disables (never deletes) providers the gateway can
no longer reach, using is_cli_provider as the single source of truth."""

from sqlmodel import Session, select

from app.main import _migrate
from app.models import Provider, ProviderModel, Story
from app.providers.claude_code import is_cli_provider

LEGACY = [
    Provider(id="openai", display_name="OpenAI", kind="litellm", litellm_prefix="openai"),
    Provider(
        id="local", display_name="Local", kind="openai_compatible",
        base_url="http://localhost:11434/v1",
    ),
]


def _seed_legacy(client) -> None:
    with Session(client.app.state.engine) as db:
        for p in LEGACY:
            db.add(Provider(**p.model_dump()))
        db.add(ProviderModel(provider_id="openai", model_id="gpt-5.2"))
        db.commit()


def _enabled(client) -> dict[str, bool]:
    with Session(client.app.state.engine) as db:
        return {p.id: p.enabled for p in db.exec(select(Provider)).all()}


def test_migrate_disables_removed_kinds_and_keeps_cli_and_echo(client):
    _seed_legacy(client)
    _migrate(client.app.state.engine)
    with Session(client.app.state.engine) as db:
        rows = db.exec(select(Provider)).all()
    assert {r.id for r in rows} >= {"claude-max", "zai-plan", "openai", "local", "echo"}
    for row in rows:
        assert row.enabled == (is_cli_provider(row) or row.kind == "echo"), row.id


def test_zai_plan_stays_enabled_across_two_migrations(client):
    _seed_legacy(client)
    engine = client.app.state.engine
    _migrate(engine)
    first = _enabled(client)
    _migrate(engine)
    assert _enabled(client) == first
    with Session(engine) as db:
        plan = db.get(Provider, "zai-plan")
    assert (plan.kind, plan.litellm_prefix) == ("litellm", "anthropic") and plan.base_url
    assert plan.enabled is True


def test_story_on_a_disabled_provider_still_loads_and_resolves(client):
    _seed_legacy(client)
    sid = client.post("/api/v1/stories", json={"title": "Legacy model"}).json()["id"]
    with Session(client.app.state.engine) as db:
        story = db.get(Story, sid)
        story.model = "openai/gpt-5.2"
        db.add(story)
        db.commit()
    _migrate(client.app.state.engine)

    res = client.get(f"/api/v1/stories/{sid}")
    assert res.status_code == 200
    assert res.json()["model"] == "openai/gpt-5.2"
    assert client.app.state.registry.resolve("openai/gpt-5.2").model_id == "gpt-5.2"
    with Session(client.app.state.engine) as db:
        openai = db.get(Provider, "openai")
        assert openai is not None and openai.enabled is False
        assert db.exec(select(ProviderModel).where(ProviderModel.provider_id == "openai")).all()
