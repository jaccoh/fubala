"""The diff scope verdict of the code review: parsed from the reviewer's
`SCOPE_VERDICT:` line, stored on the story, returned by the API and MCP,
counted in the digest, and human-only at the code gate when not in_scope.

The reviewer output is stubbed: these tests prove the plumbing, not the
accuracy of a live reviewer's judgement."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select
from test_review_session import ReviewGW, _run, _setup

from app import mcp_tools, settings_store
from app.db import session_scope
from app.main import create_app
from app.models import Epic, ProjectScopeVersion, Story, StoryEvent, StoryGate, StoryStatus
from app.runner import evaluate_code_gate, parse_scope_verdict
from app.settings_store import set_api_token

LEGACY = "fubal_legacy"
AGENT = {"Authorization": f"Bearer {LEGACY}"}
FORMAT = "SCOPE_VERDICT: <in_scope|out_of_scope|scope_growth> - <reason>"


def _scoped(tmp_path, monkeypatch, verdict_text, *, gate=StoryGate.HUMAN, extra=None):
    """A story in ai_review whose project and epic have a scope; `extra` adds
    one more changed path to the sample diff."""
    r, wt = _setup(tmp_path, monkeypatch, gw=ReviewGW(verdict=verdict_text), gate=gate)
    if extra:
        (wt / extra).parent.mkdir(parents=True, exist_ok=True)
        (wt / extra).write_text("x = 1\n")
    with session_scope(r.engine) as db:
        db.add(
            ProjectScopeVersion(
                project_id="p1", version=1, in_scope="the calculator",
                out_of_scope="billing is excluded", boundaries="this repo only",
            )
        )
        db.add(Epic(id="e1", title="calc epic", in_scope="adding two numbers"))
        story = db.get(Story, "s1")
        story.epic_id = "e1"
        db.add(story)
    return r


def _stored(r):
    with session_scope(r.engine) as db:
        story = db.get(Story, "s1")
        return story.scope_verdict, story.scope_verdict_reason, story.scope_verdict_at


def _events(r) -> list[dict]:
    with session_scope(r.engine) as db:
        rows = db.exec(select(StoryEvent).where(StoryEvent.story_id == "s1")).all()
        return [json.loads(e.data) for e in rows]


def test_parse_scope_verdict():
    assert parse_scope_verdict("SCOPE_VERDICT: in_scope - 'the calculator'") == (
        "in_scope", "'the calculator'",
    )  # fmt: skip
    # the last matching line wins; the keyword is case-insensitive
    text = "SCOPE_VERDICT: in_scope - a\n  scope_verdict: OUT_OF_SCOPE - b.py \nVERDICT: APPROVED"
    assert parse_scope_verdict(text) == ("out_of_scope", "b.py")
    assert parse_scope_verdict("SCOPE_VERDICT: scope_growth-new setting") == (
        "scope_growth", "new setting",
    )  # fmt: skip
    # a reason is required, the verdict must be one of the three
    for bad in (
        "", "VERDICT: APPROVED", "SCOPE_VERDICT: in_scope", "SCOPE_VERDICT: in_scope - ",
        "SCOPE_VERDICT: fine - x", "the SCOPE_VERDICT: in_scope - x",
    ):  # fmt: skip
        assert parse_scope_verdict(bad) == (None, None), bad


def test_out_of_scope_verdict_is_stored_with_path_and_scope_line(tmp_path, monkeypatch):
    reply = (
        "SCOPE_VERDICT: out_of_scope - billing/invoice.py changes what "
        "'billing is excluded' rules out\nVERDICT: APPROVED"
    )
    r = _scoped(tmp_path, monkeypatch, reply, extra="billing/invoice.py")
    _run(r)
    verdict, reason, at = _stored(r)
    assert verdict == "out_of_scope" and at is not None
    assert "billing/invoice.py" in reason and "billing is excluded" in reason
    # the code verdict is untouched by the scope verdict
    with session_scope(r.engine) as db:
        assert db.get(Story, "s1").ai_verdict == "approved"


@pytest.mark.parametrize(
    ("verdict", "reason", "extra"),
    [
        ("in_scope", "calc.py is 'the calculator'", None),
        ("scope_growth", "settings.py adds a setting beyond 'adding two numbers'", "settings.py"),
    ],
)
def test_in_scope_and_scope_growth_are_stored(tmp_path, monkeypatch, verdict, reason, extra):
    reply = f"SCOPE_VERDICT: {verdict} - {reason}\nVERDICT: APPROVED"
    r = _scoped(tmp_path, monkeypatch, reply, extra=extra)
    _run(r)
    stored, stored_reason, at = _stored(r)
    assert (stored, stored_reason) == (verdict, reason) and at is not None


def test_review_prompt_holds_both_scopes_and_the_line_format(tmp_path, monkeypatch):
    r = _scoped(tmp_path, monkeypatch, "SCOPE_VERDICT: in_scope - x\nVERDICT: APPROVED")
    _run(r)
    prompt, evidence = (c["last"] for c in r.gateway.calls[:2])
    assert prompt.index("## Scope pass") < prompt.index("## Diff (unified, vs base)")
    assert "## Project scope v1" in prompt and "billing is excluded" in prompt
    assert "## Epic scope: calc epic" in prompt and "adding two numbers" in prompt
    assert FORMAT in prompt
    assert "out_of_scope = the diff changes something the project's out-of-scope" in prompt
    assert "scope_growth = the diff stays inside the project scope" in prompt
    assert "separate from the code verdict" in prompt
    # repeated in the phase C message: a prompt override may lack it
    assert evidence.startswith("=== REVIEW EVIDENCE") and FORMAT in evidence


def test_project_without_scope_is_in_scope_and_not_asked(tmp_path, monkeypatch):
    # a stray line in the reply is ignored: without a scope nothing is parsed
    gw = ReviewGW(verdict="SCOPE_VERDICT: out_of_scope - x\nVERDICT: APPROVED")
    r, _ = _setup(tmp_path, monkeypatch, gw=gw, gate=StoryGate.HUMAN)
    _run(r)
    verdict, reason, at = _stored(r)
    assert (verdict, reason) == ("in_scope", "no scope set") and at is not None
    assert all("Scope pass" not in c["last"] and "SCOPE_VERDICT" not in c["last"] for c in gw.calls)


def test_missing_scope_line_stores_null_and_records_a_note(tmp_path, monkeypatch):
    r = _scoped(tmp_path, monkeypatch, "VERDICT: APPROVED")
    with session_scope(r.engine) as db:  # a stale verdict of an earlier round
        story = db.get(Story, "s1")
        story.scope_verdict, story.scope_verdict_reason = "out_of_scope", "old"
        db.add(story)
    _run(r)
    assert _stored(r) == (None, None, None)
    assert {
        "feedback": False,
        "reason": "scope pass produced no verdict",
        "by": "code-reviewer",
    } in _events(r)
    with session_scope(r.engine) as db:
        assert db.get(Story, "s1").ai_verdict == "approved"


def test_code_gate_check_passes_only_in_scope():
    def check(verdict):
        checks = evaluate_code_gate(
            ai_verdict="approved", verify=None, diff_text="", human_rejected=False,
            protected_globs=None, frozen_globs=None, auto_max_diff_lines=400,
            scope_verdict=verdict, story_kind="code", verify_command="true",
        )  # fmt: skip
        return next(c for c in checks if c.name == "scope_in_scope")

    assert check("in_scope").passed
    for verdict in ("out_of_scope", "scope_growth", None):
        assert not check(verdict).passed
    assert "scope_growth" in check("scope_growth").detail


@pytest.mark.parametrize("verdict", ["out_of_scope", "scope_growth"])
def test_auto_code_gate_parks_on_a_verdict_other_than_in_scope(tmp_path, monkeypatch, verdict):
    reply = f"SCOPE_VERDICT: {verdict} - 'this repo only'\nVERDICT: APPROVED"
    r = _scoped(tmp_path, monkeypatch, reply, gate=StoryGate.AUTO)
    settings_store.save_settings(r.engine, {"verify_command": "true"})
    _run(r)
    with session_scope(r.engine) as db:
        assert db.get(Story, "s1").status == StoryStatus.HUMAN_REVIEW
    gate = [n for n in _events(r) if n.get("gate") == "code" and "checks" in n]
    assert [c["name"] for c in gate[-1]["checks"] if not c["passed"]] == ["scope_in_scope"]


def _client(r, tmp_path, monkeypatch) -> TestClient:
    """An app on the runner's database, with the legacy token set."""
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "procs.db"))
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    set_api_token(r.engine, LEGACY)
    return TestClient(create_app())


def _human(c) -> dict:
    """Bootstraps the owner; from here on the legacy token is an agent."""
    res = c.post(
        "/api/v1/auth/bootstrap", json={"label": "owner", "secret": "s3cret"}, headers=AGENT
    )
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['token']}"}


@pytest.mark.parametrize("verdict", ["out_of_scope", "scope_growth"])
@pytest.mark.usefixtures("stub_proof")
def test_code_gate_approve_is_human_only_for_a_flagged_verdict(tmp_path, monkeypatch, verdict):
    reply = f"SCOPE_VERDICT: {verdict} - 'this repo only'\nVERDICT: APPROVED"
    r = _scoped(tmp_path, monkeypatch, reply)
    _run(r)
    with _client(r, tmp_path, monkeypatch) as c:
        human = _human(c)
        refused = c.post("/api/v1/stories/s1/approve", json={"by": "bot"}, headers=AGENT)
        assert refused.status_code == 403, refused.text
        assert (
            f"scope verdict {verdict}: ask the owner or file a proposal"
            in refused.json()["detail"]
        )
        assert c.get("/api/v1/stories/s1", headers=AGENT).json()["status"] == "human_review"
        ok = c.post("/api/v1/stories/s1/approve", json={"by": "owner"}, headers=human)
        assert ok.status_code == 200, ok.text
        assert ok.json()["status"] == "done"


@pytest.mark.usefixtures("stub_proof")
def test_code_gate_approve_by_an_agent_is_unaffected_when_in_scope(tmp_path, monkeypatch):
    reply = "SCOPE_VERDICT: in_scope - 'the calculator'\nVERDICT: APPROVED"
    r = _scoped(tmp_path, monkeypatch, reply)
    _run(r)
    with _client(r, tmp_path, monkeypatch) as c:
        _human(c)
        ok = c.post("/api/v1/stories/s1/approve", json={"by": "bot"}, headers=AGENT)
        assert ok.status_code == 200, ok.text
        assert ok.json()["status"] == "done"


def test_api_mcp_and_digest_return_the_verdict(tmp_path, monkeypatch):
    reason = "billing/invoice.py changes what 'billing is excluded' rules out"
    reply = f"SCOPE_VERDICT: out_of_scope - {reason}\nVERDICT: APPROVED"
    r = _scoped(tmp_path, monkeypatch, reply, extra="billing/invoice.py")
    _run(r)
    with _client(r, tmp_path, monkeypatch) as c:
        story = c.get("/api/v1/stories/s1", headers=AGENT).json()
        assert (story["scope_verdict"], story["scope_verdict_reason"]) == ("out_of_scope", reason)
        at = story["scope_verdict_at"]
        assert at

        async def fake_get(path):
            return c.get("/api/v1" + path, headers=AGENT).json()

        monkeypatch.setattr(mcp_tools, "_get", fake_get)
        line = f"scope verdict: out_of_scope ({reason}) at {at}"
        assert line in asyncio.run(mcp_tools.get_story("s1", view="full"))

        digest = c.get("/api/v1/projects/p1/digest", headers=AGENT).json()
        assert digest["scope_verdicts"] == {"in_scope": 0, "out_of_scope": 1, "scope_growth": 0}
        assert (
            "scope verdicts: in_scope 0, out_of_scope 1, scope_growth 0"
            in mcp_tools._digest_text(digest)
        )
        # the counts follow the digest window
        later = c.get(
            "/api/v1/projects/p1/digest", params={"since": "2999-01-01T00:00:00Z"}, headers=AGENT
        ).json()
        assert later["scope_verdicts"] == {"in_scope": 0, "out_of_scope": 0, "scope_growth": 0}
