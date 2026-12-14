"""Secret scrubbing of GIT_CONFIG_VALUE_* values in git error text."""

from app import workspaces
from app.workspaces import _scrub_config_values

TOKEN = "tok3nABCDEFGH12345"


def test_short_whole_value_is_redacted():
    env = {"GIT_CONFIG_VALUE_0": "abc123"}
    assert _scrub_config_values("fatal: abc123 denied", env) == "fatal: [REDACTED] denied"


def test_multi_word_value_redacts_whole_and_long_parts():
    value = f"Authorization: Basic {TOKEN}"
    env = {"GIT_CONFIG_VALUE_0": value}
    text = f"header {value} and again {TOKEN} alone, Basic stays"
    out = _scrub_config_values(text, env)
    assert TOKEN not in out
    assert value not in out
    assert out == "header [REDACTED] and again [REDACTED] alone, Basic stays"


def test_part_over_eight_chars_alone_is_redacted():
    env = {"GIT_CONFIG_VALUE_0": "Bearer 123456789"}
    assert _scrub_config_values("saw 123456789", env) == "saw [REDACTED]"


def test_other_keys_are_never_used():
    env = {"GIT_CONFIG_KEY_0": "http.extraheader", "OTHER": "abc123"}
    assert _scrub_config_values("abc123 http.extraheader", env) == "abc123 http.extraheader"


def test_empty_value_and_none_env_leave_text_unchanged():
    assert _scrub_config_values("some text", {"GIT_CONFIG_VALUE_0": ""}) == "some text"
    assert _scrub_config_values("some text", None) == "some text"
    assert _scrub_config_values("", {"GIT_CONFIG_VALUE_0": "abc123"}) == ""


def test_ensure_target_remote_ref_scrubs_fetch_error(monkeypatch, tmp_path):
    def boom(*args, **kwargs):
        raise workspaces.WorkspaceError(f"fetch failed: bad credentials {TOKEN}")

    monkeypatch.setattr(workspaces, "_repo_root", lambda root: root)
    monkeypatch.setattr(workspaces, "_fetch_target_remote", boom)
    out = workspaces.ensure_target_remote_ref(
        str(tmp_path),
        "main",
        extra_env={"GIT_CONFIG_VALUE_0": TOKEN},
    )
    assert out == "fetch of origin/main failed: fetch failed: bad credentials [REDACTED]"
