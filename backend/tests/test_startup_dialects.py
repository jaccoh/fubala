"""App startup runs on SQLite and on a fresh Postgres, and is idempotent."""

import os

from conftest import FakeGateway
from fastapi.testclient import TestClient

from app.main import _fk_cleanup, _migrate, create_app


def test_startup_and_second_migrate(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "startup.db"))
    app = create_app(gateway=FakeGateway())
    with TestClient(app) as client:
        assert client.get("/api/v1/health").status_code == 200
        engine = app.state.engine
        if os.environ.get("FUBALA_TEST_DATABASE_URL"):
            assert engine.dialect.name == "postgresql"
        _migrate(engine)
        _fk_cleanup(engine)
