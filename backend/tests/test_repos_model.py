import stat

import pytest
from sqlalchemy import text
from sqlmodel import Session, select

from app import secretbox
from app.config import get_settings
from app.db import init_db, make_engine
from app.models import Repo, RepoStatus

SENTINEL = "ghp_SENTINEL_0123456789abcdef"


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "fubala.db"))
    monkeypatch.delenv("FUBALA_SECRET_KEY_FILE", raising=False)
    return tmp_path


def test_encrypt_round_trip(data_dir):
    token = secretbox.encrypt("hello")
    assert token != "hello"
    assert secretbox.decrypt(token) == "hello"


def test_ssh_round_trip(data_dir):
    blob = secretbox.seal_ssh("PRIVATE", "host ssh-ed25519 AAAA")
    assert "PRIVATE" not in blob
    assert secretbox.open_ssh(blob) == {
        "private_key": "PRIVATE",
        "known_hosts": "host ssh-ed25519 AAAA",
    }


def test_ciphertext_at_rest(data_dir):
    engine = make_engine(get_settings())
    init_db(engine)
    with Session(engine) as db:
        db.add(
            Repo(
                name="r1",
                clone_url="https://example.com/r1.git",
                cred_kind="token",
                cred_blob=secretbox.encrypt(SENTINEL),
            )
        )
        db.commit()
    with Session(engine) as db:
        repo = db.exec(select(Repo).where(Repo.name == "r1")).one()
        assert repo.cred_blob is not None
        assert secretbox.decrypt(repo.cred_blob) == SENTINEL
    with engine.connect() as conn:
        stored = conn.execute(text("SELECT cred_blob FROM repos WHERE name = 'r1'")).scalar_one()
    engine.dispose()
    stored = stored.encode() if isinstance(stored, str) else bytes(stored)
    assert stored
    assert SENTINEL.encode() not in stored
    if engine.dialect.name == "sqlite":
        raw = b""
        for suffix in ("", "-wal", "-shm"):
            f = data_dir / f"fubala.db{suffix}"
            if f.exists():
                raw += f.read_bytes()
        assert raw
        assert SENTINEL.encode() not in raw


def test_missing_default_key_is_created_0600(data_dir):
    path = data_dir / "secret.key"
    assert not path.exists()
    secretbox.encrypt("x")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_missing_env_key_file_fails(data_dir, monkeypatch):
    missing = data_dir / "nope.key"
    monkeypatch.setenv("FUBALA_SECRET_KEY_FILE", str(missing))
    with pytest.raises(secretbox.SecretKeyError):
        secretbox.encrypt("x")
    assert not missing.exists()


def test_invalid_key_file(data_dir, monkeypatch):
    bad = data_dir / "bad.key"
    bad.write_text("not a key")
    monkeypatch.setenv("FUBALA_SECRET_KEY_FILE", str(bad))
    with pytest.raises(secretbox.SecretKeyError):
        secretbox.encrypt("x")


def test_wrong_key_raises_unreadable(data_dir, monkeypatch):
    from cryptography.fernet import Fernet

    key_a, key_b = data_dir / "a.key", data_dir / "b.key"
    key_a.write_bytes(Fernet.generate_key())
    key_b.write_bytes(Fernet.generate_key())
    monkeypatch.setenv("FUBALA_SECRET_KEY_FILE", str(key_a))
    token = secretbox.encrypt(SENTINEL)
    monkeypatch.setenv("FUBALA_SECRET_KEY_FILE", str(key_b))
    with pytest.raises(secretbox.SecretUnreadable):
        secretbox.decrypt(token)
    assert RepoStatus.CREDENTIALS_UNREADABLE == "credentials_unreadable"


def test_cred_blob_not_serialized():
    repo = Repo(name="r", clone_url="u", cred_blob="CIPHER")
    assert "cred_blob" not in repo.model_dump()
    assert "cred_blob" not in repo.model_dump_json()
