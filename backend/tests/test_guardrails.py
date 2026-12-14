"""Guardrails: deny-lists, secret redaction, and budgets."""


import pytest

from app.guardrails import path_denied, redact_secrets


@pytest.fixture
def project(tmp_path):
    (tmp_path / ".env").write_text("API_KEY=sk-abc123def456ghi789jkl012\nDB=postgres")
    (tmp_path / "app.py").write_text('token = "ghp_' + "a" * 40 + '"\nprint("hi")\n')
    (tmp_path / "notes.md").write_text("nothing secret here")
    return tmp_path


# ---- static helpers ------------------------------------------------------


def test_redact_secrets_catches_common_shapes():
    text = "sk-ant-abc123def456ghi789jkl012 ghp_" + "a" * 40 + " AKIAIOSFODNN7EXAMPLE"
    red = redact_secrets(text)
    assert "sk-ant-abc" not in red and "ghp_" not in red and "AKIA" not in red
    assert "REDACTED" in red


def test_path_denied_defaults_and_globs():
    assert path_denied(".env") and path_denied("config/server.pem")
    assert path_denied("private.key")
    assert not path_denied("main.py")
    assert path_denied("Specs.MD", extra_globs=("*.md",))








# ---- budgets ---------------------------------------------------------------








# ---- stage toggles ---------------------------------------------------------


def test_spec_tools_can_be_disabled(client, monkeypatch, tmp_path):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "spec.db"))
    from fastapi.testclient import TestClient
    from test_stories import SequencedGateway

    from app.main import create_app

    gateway = SequencedGateway([["## Goal\nspec"], ["VERDICT: APPROVED"]])
    with TestClient(create_app(gateway=gateway)) as c:
        c.patch("/api/v1/settings", json={"story_poll_interval": 0.05, "spec_tools_enabled": False})
        story = c.post("/api/v1/stories", json={"title": "t"}).json()
        c.post(f"/api/v1/stories/{story['id']}/queue")

        import time

        deadline = time.time() + 30
        while time.time() < deadline:
            if c.get(f"/api/v1/stories/{story['id']}").json()["status"] in (
                "human_review", "failed", "done"
            ):
                break
            time.sleep(0.05)
        # the spec call was made with NO tools offered
        assert gateway.calls[0]["tools"] is None
