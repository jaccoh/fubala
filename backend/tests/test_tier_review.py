"""Spec stage checks a story's claimed tier against the scope."""

import json

from headless_helpers import wait_for_status
from sqlmodel import Session, select
from test_deliverable_guard import (
    VALID_SPEC,
    ScriptedGateway,
    _app_with,
    _close_clients,  # noqa: F401 - autouse: stops the app _app_with started
    _usage,
)

from app.models import Project, ProjectScopeVersion, Story, StoryEvent
from app.runner import _tier_claim_block


def _setup(tmp_path, monkeypatch, name, spec_text, coordinator=None):
    gateway = ScriptedGateway(
        [
            {"deltas": [spec_text], "usage": _usage(400)},
            {"deltas": ["approved\n\nVERDICT: APPROVED"], "usage": _usage(50)},
        ]
    )
    client = _app_with(gateway, monkeypatch, tmp_path, name)
    root = tmp_path / f"{name}-root"
    root.mkdir()
    body = {"name": name, "root": str(root)}
    res = client.post("/api/v1/projects", json=body)
    assert res.status_code in (200, 201), res.text
    pid = res.json()["id"]
    with Session(client.app.state.engine) as db:
        if coordinator:
            project = db.get(Project, pid)
            project.coordinator = coordinator
            db.add(project)
        db.add(
            ProjectScopeVersion(
                project_id=pid, version=1, in_scope="backend/app", boundaries="only backend/app"
            )
        )
        db.commit()
    return client, pid


def _file(client, pid, tier=1, tier_reason="small"):
    res = client.post(
        "/api/v1/stories",
        json={"title": "T", "project_id": pid, "tier": 1, "tier_reason": tier_reason},
    )
    assert res.status_code == 201, res.text
    story = res.json()
    if tier != 1:
        with Session(client.app.state.engine) as db:
            row = db.get(Story, story["id"])
            row.tier = tier
            db.add(row)
            db.commit()
    client.post(f"/api/v1/stories/{story['id']}/queue")
    return story["id"]


def _events(client, sid, kind):
    with Session(client.app.state.engine) as db:
        rows = db.exec(
            select(StoryEvent).where(StoryEvent.story_id == sid, StoryEvent.kind == kind)
        ).all()
        return [json.loads(r.data) for r in rows]


def _tier(client, sid):
    with Session(client.app.state.engine) as db:
        return db.get(Story, sid).tier


def test_raise_to_tier_3_proposes_and_keeps_spec(tmp_path, monkeypatch):
    spec = (
        "FUBALA_TIER: 3 outside: project scope boundaries "
        "reason: touches .gitea outside the boundaries\n" + VALID_SPEC
    )
    client, pid = _setup(tmp_path, monkeypatch, "raise", spec)
    sid = _file(client, pid)
    story = wait_for_status(client, sid, "proposed")
    assert story["tier"] == 3
    assert "## Goal" in story["spec"] and "FUBALA_TIER" not in story["spec"]
    events = _events(client, sid, "tier")
    assert len(events) == 1
    assert events[0] == {
        "from": 1,
        "to": 3,
        "reason": "touches .gitea outside the boundaries",
        "actor_role": "agent",
    }
    digest = client.get(f"/api/v1/projects/{pid}/digest", params={"since": "1970-01-01T00:00:00Z"})
    assert digest.status_code == 200, digest.text
    moves = digest.json()["tier_moves"]
    assert [(m["from"], m["to"], m["reason"]) for m in moves] == [
        (1, 3, "touches .gitea outside the boundaries")
    ]


def test_raise_to_tier_2_with_coordinator_stays_in_review(tmp_path, monkeypatch):
    spec = "FUBALA_TIER: 2 outside: epic scope reason: shared api\n" + VALID_SPEC
    client, pid = _setup(tmp_path, monkeypatch, "raise2", spec, coordinator="alice")
    sid = _file(client, pid)
    story = wait_for_status(client, sid, "human_review")
    assert story["tier"] == 2
    assert story["tier_decided_by"] is None
    assert len(_events(client, sid, "tier")) == 1


def test_raise_to_tier_2_without_coordinator_becomes_tier_3(tmp_path, monkeypatch):
    spec = "FUBALA_TIER: 2 outside: project scope reason: shared api\n" + VALID_SPEC
    client, pid = _setup(tmp_path, monkeypatch, "raise2none", spec)
    with Session(client.app.state.engine) as db:
        assert not (db.get(Project, pid).coordinator or "").strip()
    sid = _file(client, pid)
    story = wait_for_status(client, sid, "proposed")
    assert story["tier"] == 3
    events = _events(client, sid, "tier")
    assert len(events) == 1
    assert (events[0]["from"], events[0]["to"]) == (1, 3)


def test_lower_assessment_is_only_a_note(tmp_path, monkeypatch):
    spec = "FUBALA_TIER: 1 reason: trivial\n" + VALID_SPEC
    client, pid = _setup(tmp_path, monkeypatch, "lower", spec)
    sid = _file(client, pid, tier=2)
    story = wait_for_status(client, sid, "human_review")
    assert story["tier"] == 2
    assert _events(client, sid, "tier") == []
    notes = _events(client, sid, "note")
    assert any("assessed tier 1" in n.get("reason", "") and "trivial" in n["reason"] for n in notes)


def test_missing_line_adds_note(tmp_path, monkeypatch):
    client, pid = _setup(tmp_path, monkeypatch, "missing", VALID_SPEC)
    sid = _file(client, pid)
    story = wait_for_status(client, sid, "human_review")
    assert story["tier"] == 1
    assert _events(client, sid, "tier") == []
    assert {"reason": "tier assessment missing or malformed; tier unchanged", "by": "fubala"} in (
        _events(client, sid, "note")
    )


def test_malformed_line_is_stripped_with_note(tmp_path, monkeypatch):
    client, pid = _setup(tmp_path, monkeypatch, "bad", "FUBALA_TIER: 9 reason: x\n" + VALID_SPEC)
    sid = _file(client, pid)
    story = wait_for_status(client, sid, "human_review")
    assert story["tier"] == 1 and "FUBALA_TIER" not in story["spec"]
    assert len([n for n in _events(client, sid, "note") if n.get("by") == "fubala"]) == 1


def test_spec_prompt_tier_claim_names_closed_epic(tmp_path, monkeypatch):
    spec = "FUBALA_TIER: 2 reason: ok\n" + VALID_SPEC
    client, pid = _setup(tmp_path, monkeypatch, "epic", spec, coordinator="alice")
    epic = client.post("/api/v1/epics", json={"title": "Old epic", "in_scope": "EPICSCOPE"}).json()
    client.patch(f"/api/v1/epics/{epic['id']}", json={"status": "archived"})
    body = {"title": "T", "project_id": pid, "epic_id": epic["id"], "filed_by": "alice"}
    res = client.post("/api/v1/stories", json=body)
    assert res.status_code == 201, res.text
    assert res.json()["tier"] == 2
    sid = res.json()["id"]
    client.post(f"/api/v1/stories/{sid}/queue")
    wait_for_status(client, sid, "human_review")
    system = client.app.state.gateway.calls[0]["messages"][0]["content"]
    claim = system.split("## Tier claim")[1]
    assert "Epic: Old epic (status archived, closed)" in claim
    assert "both the project scope and the epic scope above" in claim
    assert "closed epic (done or archived) is at least tier 2" in claim
    # the epic scope block comes before the tier claim that points at it
    assert system.index("## Epic scope: Old epic") < system.index("## Tier claim")


OWNER_REASON = 'Owner rule 19 Nov 2026: "dan moet renovate maar kloppen"'
RISK_REASON = (
    "only Renovate config, one structure test and one doc change; nothing under src/ "
    "and nothing on the battery or car control path."
)


def _tier_reason(client, sid):
    with Session(client.app.state.engine) as db:
        return db.get(Story, sid).tier_reason


def test_raise_without_scope_source_is_a_note(tmp_path, monkeypatch):
    # replay of ems story be3cb031: a risk answer must not raise the tier
    spec = f"FUBALA_TIER: 3 reason: {RISK_REASON}\n" + VALID_SPEC
    client, pid = _setup(tmp_path, monkeypatch, "replay", spec)
    sid = _file(client, pid, tier_reason=OWNER_REASON)
    story = wait_for_status(client, sid, "human_review")
    assert story["tier"] == 1
    assert _events(client, sid, "tier") == []
    notes = [n.get("reason", "") for n in _events(client, sid, "note")]
    assert any("not applied" in n and RISK_REASON in n for n in notes)
    assert _tier_reason(client, sid) == OWNER_REASON


def test_raise_without_scope_source_and_no_owner_rule_is_a_note(tmp_path, monkeypatch):
    spec = f"FUBALA_TIER: 3 reason: {RISK_REASON}\n" + VALID_SPEC
    client, pid = _setup(tmp_path, monkeypatch, "nosource", spec)
    sid = _file(client, pid, tier_reason="fits backend/app")
    story = wait_for_status(client, sid, "human_review")
    assert story["tier"] == 1
    assert _events(client, sid, "tier") == []
    notes = [n.get("reason", "") for n in _events(client, sid, "note")]
    assert any("not applied" in n and "`outside:`" in n and RISK_REASON in n for n in notes)
    assert _tier_reason(client, sid) == "fits backend/app"


def test_raise_against_owner_rule_needs_rebuttal(tmp_path, monkeypatch):
    spec = "FUBALA_TIER: 3 outside: project scope reason: new direction\n" + VALID_SPEC
    client, pid = _setup(tmp_path, monkeypatch, "ownerrule", spec)
    sid = _file(client, pid, tier_reason=OWNER_REASON)
    story = wait_for_status(client, sid, "human_review")
    assert story["tier"] == 1
    assert _events(client, sid, "tier") == []
    notes = [n.get("reason", "") for n in _events(client, sid, "note")]
    assert any("not applied" in n and "owner_rule" in n for n in notes)
    assert _tier_reason(client, sid) == OWNER_REASON


def test_applied_raise_keeps_filer_tier_and_reason(tmp_path, monkeypatch):
    spec = (
        "FUBALA_TIER: 3 outside: project scope boundaries reason: adds a frontend app\n"
        + VALID_SPEC
    )
    client, pid = _setup(tmp_path, monkeypatch, "applied", spec)
    sid = _file(client, pid, tier_reason="fits backend/app")
    story = wait_for_status(client, sid, "proposed")
    assert story["tier"] == 3
    reason = _tier_reason(client, sid)
    assert "adds a frontend app" in reason
    assert "outside: project scope boundaries" in reason
    assert "filed as tier 1" in reason and "fits backend/app" in reason
    events = _events(client, sid, "tier")
    assert len(events) == 1 and events[0]["reason"] == "adds a frontend app"


def test_tier_claim_block_scope_only_and_owner_rule():
    block = _tier_claim_block(Story(title="T", tier=1, tier_reason=OWNER_REASON))
    assert OWNER_REASON in block
    assert "Size, risk, file count and whether control paths are touched are never" in block
    assert "`owner_rule:`" in block
    assert "`outside:`" in block
    plain = _tier_claim_block(Story(title="T", tier=1, tier_reason="small"))
    assert "`owner_rule:` with why" not in plain
