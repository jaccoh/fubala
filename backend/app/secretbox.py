"""Fernet encryption for stored repo credentials.

The key lives in a file: the one named by FUBALA_SECRET_KEY_FILE (must exist),
else <data dir>/secret.key, created 0600 on first use. The key is read on every
call, never cached. Plaintext and key bytes never appear in exceptions."""

import json
import os
import stat
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from .config import get_settings

KEY_FILE_ENV = "FUBALA_SECRET_KEY_FILE"


class SecretKeyError(Exception):
    """The key file is missing or does not hold a valid Fernet key."""


class SecretUnreadable(Exception):
    """The ciphertext cannot be decrypted with the current key."""


def key_path() -> Path:
    named = os.environ.get(KEY_FILE_ENV)
    if named:
        return Path(named)
    return Path(get_settings().database_path).parent / "secret.key"


def _create_default(path: Path) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    key = Fernet.generate_key()
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return path.read_bytes()
    with os.fdopen(fd, "wb") as fh:
        fh.write(key)
    os.chmod(path, stat.S_IMODE(0o600))
    return key


def _fernet() -> Fernet:
    path = key_path()
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        if os.environ.get(KEY_FILE_ENV):
            raise SecretKeyError(f"secret key file {path} does not exist") from None
        raw = _create_default(path)
    except OSError as exc:
        raise SecretKeyError(f"secret key file {path} is unreadable: {exc.strerror}") from None
    try:
        return Fernet(raw.strip())
    except (ValueError, TypeError):
        raise SecretKeyError(f"secret key file {path} holds an invalid key") from None


def encrypt(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt(token: str) -> str:
    fernet = _fernet()
    try:
        return fernet.decrypt(token.encode()).decode()
    except InvalidToken:
        raise SecretUnreadable("credential cannot be decrypted with the current key") from None


def seal_ssh(private_key: str, known_hosts: str) -> str:
    return encrypt(json.dumps({"private_key": private_key, "known_hosts": known_hosts}))


def open_ssh(blob: str) -> dict:
    try:
        data = json.loads(decrypt(blob))
    except ValueError:
        raise SecretUnreadable("ssh credential is not valid JSON") from None
    if not isinstance(data, dict):
        raise SecretUnreadable("ssh credential is not a JSON object")
    return data
