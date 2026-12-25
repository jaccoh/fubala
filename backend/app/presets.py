"""Provider presets: the dropdown you create providers from.

A preset only pre-fills a new provider row — everything stays editable
afterwards. The DB is the catalog; this is just a convenient starting point.
"""

from __future__ import annotations

PRESETS: dict[str, dict] = {
    "zai-plan": {
        "display_name": "Z.ai GLM Coding Plan (subscription)",
        "kind": "litellm",
        "litellm_prefix": "anthropic",
        "env_key": "ZAI_API_KEY",
        "base_url": "https://api.z.ai/api/anthropic",
        "models": [
            {"model_id": "glm-4.7", "skill": "medium", "cost": "low"},
            {"model_id": "glm-4.7-flash", "skill": "low", "cost": "low"},
        ],
    },
    "claude-max": {
        "display_name": "Claude Max (Claude Code OAuth)",
        # runs through the Claude Code CLI: the key is the token from
        # `claude setup-token` (sk-ant-oat01-...), which is not an API key
        "kind": "claude_code",
        "litellm_prefix": None,
        "env_key": "CLAUDE_CODE_OAUTH_TOKEN",
        "base_url": None,
        "models": [
            {"model_id": "claude-opus-5-6", "skill": "high", "cost": "high"},
            {"model_id": "claude-sonnet-5-6", "skill": "medium", "cost": "medium"},
            {"model_id": "claude-opus-5-5", "skill": "high", "cost": "high"},
            {"model_id": "claude-sonnet-5-5", "skill": "medium", "cost": "medium"},
            {"model_id": "claude-haiku-5-5", "skill": "low", "cost": "low"},
        ],
    },
}

# The built-in test provider, seeded as a protected row.
ECHO_PROVIDER = {
    "id": "echo",
    "display_name": "Echo (test)",
    "kind": "echo",
    "litellm_prefix": None,
    "env_key": None,
    "base_url": None,
    "protected": True,
    "models": [{"model_id": "dev", "skill": "low", "cost": "low"}],
}
