"""Phase deliverable guard: a thinking-only ending must not turn stale
narration into the spec.

Regression suite for the non-CLI spec path and the
section validation in Runner._generate_spec.
"""

import json
import time

import pytest


def create_story(client, **body) -> dict:
    res = client.post("/api/v1/stories", json={"title": "Guard story", **body})
    assert res.status_code == 201
    return res.json()


CAP_SPEC = "## Goal\nx\n## Implementation steps\n1. y\n## Acceptance checks\n- [ ] z\n"






def wait_for_status(client, story_id: str, want: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    story = None
    while time.time() < deadline:
        story = client.get(f"/api/v1/stories/{story_id}").json()
        if story["status"] == want:
            return story
        time.sleep(0.05)
    pytest.fail(f"story never reached {want}; last status: {story and story['status']}")


# ---- fakes ---------------------------------------------------------------


class ScriptedGateway:
    """Replays a list of scripted rounds; records every stream_chat call.

    Each round is a dict:
        deltas:  list[str]          streamed text (optional)
        calls:   list[ToolCall]     tool calls (optional)
        usage:   Usage              usage event (optional)
    """

    def __init__(self, rounds: list[dict]):
        self.rounds = [dict(r) for r in rounds]
        self.calls: list[dict] = []

    async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None):
        from app.providers import Delta, Usage

        self.calls.append(
            {
                "model": model,
                "messages": messages,
                "tools": tools,
                "max_output_tokens": max_output_tokens,
            }
        )
        index = min(len(self.calls) - 1, len(self.rounds) - 1)
        round_ = self.rounds[index]
        for chunk in round_.get("deltas", []):
            yield Delta(text=chunk)
        for call in round_.get("calls", []):
            yield call
        if round_.get("usage"):
            yield round_["usage"]
        elif "usage" not in round_:
            yield Usage(prompt_tokens=1, completion_tokens=1)


def _echo(name: str, arguments: str = "{}") -> object:
    from app.providers import ToolCall

    return ToolCall(id=f"call_{name}", name=name, arguments=arguments)


def _usage(completion_tokens: int = 1, finish_reason: str | None = None) -> object:
    from app.providers import Usage

    return Usage(
        prompt_tokens=5, completion_tokens=completion_tokens, finish_reason=finish_reason
    )






# ---- step 1: red-first — stale narration must not become the deliverable










# ---- step 3: Usage.finish_reason + max_output_tokens plumbing




# ---- step 4: cap hit -> one escalation, then the ordinary nudge path








# ---- step 6: _generate_spec validation, nudge, and failure


VALID_SPEC = (
    "## Goal\nAdd the guard.\n\n"
    "## Context\nThe agent loop caches narration.\n\n"
    "## Implementation steps\n1. Fix the loop\n2. Add tests\n\n"
    "## Risks & edge cases\n- Signature changes\n\n"
    "## Acceptance checks\n- [ ] tests pass\n"
)


_open_clients: list = []


@pytest.fixture(autouse=True)
def _close_clients():
    # an entered TestClient keeps its scheduler ticking in this xdist worker:
    # it drained review_trigger's process-global dirty set behind later tests
    yield
    while _open_clients:
        _open_clients.pop().__exit__(None, None, None)


def _app_with(gateway, monkeypatch, tmp_path, name: str):
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / f"{name}.db"))
    client = TestClient(create_app(gateway=gateway))
    client.__enter__()
    _open_clients.append(client)
    client.patch("/api/v1/settings", json={"story_poll_interval": 0.05})
    return client


def test_spec_sections_helper():
    from app.runner import REQUIRED_SPEC_SECTIONS, _spec_sections_ok

    assert set(REQUIRED_SPEC_SECTIONS) == {
        "## Goal",
        "## Implementation steps",
        "## Acceptance checks",
    }
    assert _spec_sections_ok(VALID_SPEC)
    assert _spec_sections_ok("## goal\nlower\n## implementation steps\nx\n## acceptance checks")
    assert not _spec_sections_ok("## Goal\nno steps")
    assert not _spec_sections_ok("")
    assert not _spec_sections_ok(None)
    assert not _spec_sections_ok("[System: thinking]")


def test_runner_fails_story_when_spec_phase_is_silent(tmp_path, monkeypatch):
    """The core regression: silent spec phase → FAILED with 'spec phase
    produced no spec', and the story NEVER reaches AI review."""
    gateway = ScriptedGateway(
        [
            {"calls": [_echo("list_files")], "usage": _usage(4)},
            {
                "deltas": ["Reading the repo to understand the task..."],
                "calls": [_echo("read_file", '{"path": "README.md"}')],
                "usage": _usage(20),
            },
            {"deltas": ["[System: thinking]"], "usage": _usage(900)},
            {"deltas": [], "usage": _usage(900)},
            {"deltas": ["[System: thinking]"], "usage": _usage(900)},
            {"deltas": [], "usage": _usage(900)},
            {"deltas": [], "usage": _usage(900)},
            {"deltas": [], "usage": _usage(900)},
        ]
    )
    client = _app_with(gateway, monkeypatch, tmp_path, "silent-spec")
    story = create_story(client)
    client.post(f"/api/v1/stories/{story['id']}/queue")

    failed = wait_for_status(client, story["id"], "failed")
    assert failed["error"] == "spec phase produced no spec"
    assert not failed["spec"]

    events = client.get(f"/api/v1/stories/{story['id']}").json()["events"]
    # no AI-review event: the story was never handed off for review
    assert not [e for e in events if e["kind"] == "ai_review"]
    statuses = [
        json.loads(e["data"]).get("to")
        for e in events
        if e["kind"] == "status"
    ]
    assert "ai_review" not in statuses


def test_sectionless_spec_gets_one_corrective_nudge_then_accepts(tmp_path, monkeypatch):
    """Round 1 narrates instead of speccing; the nudge round produces a valid
    spec → accepted (AI_REVIEW path continues to human_review)."""
    gateway = ScriptedGateway(
        [
            {"deltas": ["Let me think about this story."], "usage": _usage(50)},
            {"deltas": [VALID_SPEC], "usage": _usage(400)},
            {"deltas": ["approved\n\nVERDICT: APPROVED"], "usage": _usage(50)},
        ]
    )
    client = _app_with(gateway, monkeypatch, tmp_path, "nudge-accept")
    story = create_story(client)
    client.post(f"/api/v1/stories/{story['id']}/queue")

    done = wait_for_status(client, story["id"], "human_review")
    assert "## Goal" in done["spec"]

    # exactly one corrective nudge was sent
    corrective = [
        m
        for c in gateway.calls
        for m in c["messages"]
        if m.get("role") == "user" and "not a usable spec" in (m.get("content") or "")
    ]
    assert len(corrective) == 1


def test_sectionless_spec_still_bad_after_nudge_fails(tmp_path, monkeypatch):
    gateway = ScriptedGateway(
        [
            {"deltas": ["thinking aloud, no sections"], "usage": _usage(50)},
            {"deltas": ["still narrating"], "usage": _usage(50)},
        ]
    )
    client = _app_with(gateway, monkeypatch, tmp_path, "nudge-fail")
    story = create_story(client)
    client.post(f"/api/v1/stories/{story['id']}/queue")

    failed = wait_for_status(client, story["id"], "failed")
    assert failed["error"] == "spec phase produced no spec"
    assert len(gateway.calls) == 2, "exactly one corrective nudge, no third call"


def test_valid_spec_first_try_has_no_nudge(tmp_path, monkeypatch):
    gateway = ScriptedGateway(
        [
            {"deltas": [VALID_SPEC], "usage": _usage(400)},
        ]
    )
    client = _app_with(gateway, monkeypatch, tmp_path, "happy-spec")
    story = create_story(client)
    client.post(f"/api/v1/stories/{story['id']}/queue")

    done = wait_for_status(client, story["id"], "human_review")
    assert done["spec"] == VALID_SPEC
    assert len(gateway.calls) == 2  # spec + ai review, no corrective round


def test_spec_budget_comes_from_settings(tmp_path, monkeypatch):
    gateway = ScriptedGateway([{"deltas": [VALID_SPEC], "usage": _usage(400)}])
    client = _app_with(gateway, monkeypatch, tmp_path, "budget-settings")
    client.patch("/api/v1/settings", json={"spec_max_output_tokens": 2048})
    story = create_story(client)
    client.post(f"/api/v1/stories/{story['id']}/queue")

    wait_for_status(client, story["id"], "human_review")
    assert gateway.calls[0]["max_output_tokens"] == 2048


# ---- coordinator gate fixes (16 Oct) --------------------------------------


def test_spec_budget_defaults_to_the_gateway_round_budget(tmp_path, monkeypatch):
    """Gate fix 1: with default settings the spec phase requests
    Settings.max_output_tokens (the budget the gateway already sends), never a
    smaller hard-coded default that would halve every round."""
    from app.config import get_settings

    gateway = ScriptedGateway([{"deltas": [VALID_SPEC], "usage": _usage(400)}])
    client = _app_with(gateway, monkeypatch, tmp_path, "budget-default")
    story = create_story(client)
    client.post(f"/api/v1/stories/{story['id']}/queue")

    wait_for_status(client, story["id"], "human_review")
    assert gateway.calls[0]["max_output_tokens"] == get_settings().max_output_tokens


def test_info_story_without_spec_sections_reaches_review(tmp_path, monkeypatch):
    """Gate fix 2: an info story's deliverable is the finished document, which
    has no implementation steps -- the section check is for code stories only.
    (A code story with section-less text still gets the nudge: see
    test_sectionless_spec_gets_one_corrective_nudge_then_accepts.)"""
    doc = "# Findings\n\nThe answer is 42; the table below shows why.\n"
    gateway = ScriptedGateway(
        [
            {"deltas": [doc], "usage": _usage(400)},
            {"deltas": ["fine\n\nVERDICT: APPROVED"], "usage": _usage(50)},
        ]
    )
    client = _app_with(gateway, monkeypatch, tmp_path, "info-doc")
    story = create_story(client, kind="info")
    client.post(f"/api/v1/stories/{story['id']}/queue")

    done = wait_for_status(client, story["id"], "human_review")
    assert done["spec"] == doc
    nudges = [
        m
        for c in gateway.calls
        for m in c["messages"]
        if m.get("role") == "user" and "not a usable spec" in (m.get("content") or "")
    ]
    assert not nudges
