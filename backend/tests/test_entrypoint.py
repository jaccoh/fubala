"""docker/entrypoint.sh: git host rewrite, identity and clones come from env."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ENTRYPOINT = Path(__file__).resolve().parents[2] / "docker" / "entrypoint.sh"


def run_entrypoint(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    base = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path / "home"),
        "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"),
        "FUBALA_DATA_DIR": str(tmp_path / "data"),
    }
    return subprocess.run(
        ["sh", str(ENTRYPOINT), "true"],
        env={**base, **env},
        capture_output=True,
        text=True,
        timeout=60,
    )


def git_config(tmp_path: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "config", "--file", str(tmp_path / "gitconfig"), *args],
        capture_output=True,
        text=True,
    )
    return res.stdout


def test_no_public_host_means_no_rewrite(tmp_path):
    res = run_entrypoint(tmp_path, GIT_INTERNAL_URL="http://gitea.internal:3000")
    assert res.returncode == 0, res.stderr
    assert "insteadof" not in git_config(tmp_path, "--list").lower()


def test_internal_url_and_public_host_give_three_rewrites(tmp_path):
    res = run_entrypoint(
        tmp_path, GIT_INTERNAL_URL="http://gitea.internal:3000", GIT_PUBLIC_HOST="git.example.com"
    )
    assert res.returncode == 0, res.stderr
    out = git_config(tmp_path, "--get-all", "url.http://gitea.internal:3000/.insteadOf")
    assert out.split() == [
        "git@git.example.com:",
        "ssh://git@git.example.com/",
        "https://git.example.com/",
    ]


def test_default_identity_email(tmp_path):
    res = run_entrypoint(tmp_path)
    assert res.returncode == 0, res.stderr
    assert git_config(tmp_path, "user.email").strip() == "fubala@localhost"
    assert git_config(tmp_path, "user.name").strip() == "fubala"


def test_clone_goes_through_the_rewrite(tmp_path):
    bare_root = tmp_path / "bare"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    (work / "f.txt").write_text("x")
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.test"]
    subprocess.run(["git", "-C", str(work), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work), *ident, "commit", "-qm", "init"], check=True)
    (bare_root / "acme").mkdir(parents=True)
    subprocess.run(
        ["git", "clone", "-q", "--bare", str(work), str(bare_root / "acme" / "app.git")],
        check=True,
    )
    res = run_entrypoint(
        tmp_path,
        GIT_INTERNAL_URL=f"file://{bare_root}",
        GIT_PUBLIC_HOST="example.test",
        FUBALA_REPOS="app=acme/app",
    )
    assert res.returncode == 0, res.stderr
    assert (tmp_path / "data" / "repos" / "app" / "f.txt").read_text() == "x"


def test_repos_without_public_host_fail(tmp_path):
    res = run_entrypoint(tmp_path, FUBALA_REPOS="app=acme/app")
    assert res.returncode != 0
    assert "GIT_PUBLIC_HOST" in res.stderr


GITEA_ENV = {"GIT_INTERNAL_URL": "http://gitea.internal:3000", "GIT_PUBLIC_HOST": "git.example.com"}


def credential_fill(tmp_path: Path, protocol: str, host: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "credential", "fill"],
        input=f"protocol={protocol}\nhost={host}\n\n",
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path / "home"),
            "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_credential_helper_is_scoped_to_gitea_hosts(tmp_path):
    token = tmp_path / "token"
    token.write_text("s3cret-token\n")
    res = run_entrypoint(tmp_path, GITEA_TOKEN_FILE=str(token), **GITEA_ENV)
    assert res.returncode == 0, res.stderr

    other = credential_fill(tmp_path, "https", "dev.azure.com")
    assert "s3cret-token" not in other.stdout

    for protocol, host in (("http", "gitea.internal:3000"), ("https", "git.example.com")):
        out = credential_fill(tmp_path, protocol, host)
        assert out.returncode == 0, out.stderr
        assert "password=s3cret-token" in out.stdout
        assert "username=fubala-bot" in out.stdout


def test_old_unscoped_helper_is_removed_and_scoped_keys_are_idempotent(tmp_path):
    token = tmp_path / "token"
    token.write_text("t\n")
    (tmp_path / "gitconfig").write_text("[credential]\n\thelper = old\n")
    for _ in range(2):
        res = run_entrypoint(tmp_path, GITEA_TOKEN_FILE=str(token), **GITEA_ENV)
        assert res.returncode == 0, res.stderr
    assert git_config(tmp_path, "--get-all", "credential.helper") == ""
    for key in ("credential.http://gitea.internal:3000.helper", "credential.https://git.example.com.helper"):
        assert len(git_config(tmp_path, "--get-all", key).splitlines()) == 1


def test_token_file_without_gitea_host_registers_no_helper(tmp_path):
    token = tmp_path / "token"
    token.write_text("t\n")
    res = run_entrypoint(tmp_path, GITEA_TOKEN_FILE=str(token))
    assert res.returncode == 0, res.stderr
    assert "no Gitea host; no credential helper" in res.stderr
    assert "helper" not in git_config(tmp_path, "--list").lower()
