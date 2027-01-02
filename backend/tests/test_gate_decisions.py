"""Every gate decision records who decided: the role of the request's token."""

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from finish_guard_helpers import commit_file, seed, wt_of
from headless_helpers import wait_for_status
from sqlmodel import Session, select
from test_land_conflict_round import Env, stub_coder
from test_mcp_http import call
from test_story_gates import (
    gate_client,
    make_project,
)
from test_train_ops import _ci, _post, train_env

from app import mcp_tools
from app.auth import token_hash
from app.db import session_scope
from app.main import create_app
from app.models import (
    HumanToken,
    Project,
    Story,
    StoryEvent,
    StoryKind,
    StoryStatus,
    utcnow,
)
from app.routers import stories
from app.runner import StoryRunner
from app.settings_store import save_settings, set_api_token

LEGACY = "fubal_legacy"
HUMAN = "fubal_human"
AGENT_H = {"Authorization": f"Bearer {LEGACY}"}
HUMAN_H = {"Authorization": f"Bearer {HUMAN}"}


def add_human_token(engine) -> None:
    with session_scope(engine) as db:
        db.add(HumanToken(label="alex", token_hash=token_hash(HUMAN), hint="uman"))


def drop_human_tokens(c) -> None:
    with session_scope(c.app.state.engine) as db:
        for row in db.exec(select(HumanToken)).all():
            db.delete(row)


@pytest.fixture
def client(tmp_path, monkeypatch):
    async def idle(self, model_slots):
        pass

    # the seeded stories are in flight without a run: nothing may pick them up
    monkeypatch.setattr(StoryRunner, "_tick", idle)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "gate.db"))
    with TestClient(create_app()) as c:
        set_api_token(c.app.state.engine, LEGACY)
        add_human_token(c.app.state.engine)
        yield c


def new_story(c, status=StoryStatus.HUMAN_REVIEW, **kw) -> str:
    with session_scope(c.app.state.engine) as db:
        fields = {"title": "s", "spec": "## Goal\nx\n", "kind": StoryKind.INFO} | kw
        story = Story(status=status, **fields)
        db.add(story)
        db.flush()
        return story.id


def add_event(c, sid, kind, data, age_days=0) -> None:
    with session_scope(c.app.state.engine) as db:
        db.add(
            StoryEvent(
                story_id=sid,
                kind=kind,
                data=json.dumps(data),
                created_at=utcnow() - timedelta(days=age_days),
            )
        )


def recorded(c, sid) -> list[dict]:
    with Session(c.app.state.engine) as db:
        rows = db.exec(
            select(StoryEvent).where(StoryEvent.story_id == sid).order_by(StoryEvent.id)
        ).all()
    return [json.loads(e.data) for e in rows if e.kind == "gate_decision"]


def who(c, sid) -> tuple:
    (data,) = recorded(c, sid)
    return data["actor_role"], data.get("actor_label")


def decided(c, sid) -> list[dict]:
    return c.get(f"/api/v1/stories/{sid}", headers=AGENT_H).json()["decisions"]


def post(c, sid, verb, headers, **body):
    return c.post(f"/api/v1/stories/{sid}/{verb}", json=body, headers=headers)


ROLES = [(AGENT_H, ("agent", None)), (HUMAN_H, ("human", "alex"))]


@pytest.mark.parametrize("headers,expected", ROLES)
def test_approve_records_the_role_of_the_token(client, headers, expected):
    sid = new_story(client)
    res = post(client, sid, "approve", headers)
    assert res.status_code == 200, res.text
    assert who(client, sid) == expected
    (row,) = decided(client, sid)  # the status event is not listed as old
    want = "approved by alex (owner)" if expected[0] == "human" else "approved by local (agent)"
    assert row["text"] == want


@pytest.mark.parametrize("headers,expected", ROLES)
@pytest.mark.parametrize(
    "tool,args", [("approve_story", {}), ("story_action", {"action": "approve"})]
)
def test_mcp_forwards_the_identity(client, headers, expected, tool, args):
    sid = new_story(client)
    token = headers["Authorization"].split()[1]
    call(client, tool, {"story_id": sid, **args}, bearer=token)
    assert who(client, sid) == expected


def test_human_token_through_mcp_gets_no_human_rights(client):
    sid = new_story(client, base_ref="abc", scope_verdict="out_of_scope")
    text = call(client, "approve_story", {"story_id": sid}, bearer=HUMAN)
    assert "403" in text
    assert recorded(client, sid) == []
    assert mcp_tools._ACTOR.get() is None


def test_body_and_header_do_not_choose_the_role(client):
    sid = new_story(client)
    res = post(
        client,
        sid,
        "approve",
        {**AGENT_H, "fubala_actor": "human", "actor_role": "human"},
        by="owner",
        actor_role="human",
    )
    assert res.status_code == 200, res.text
    assert who(client, sid) == ("agent", None)


@pytest.mark.parametrize("headers,expected", ROLES)
def test_reject_and_retry(client, headers, expected):
    sid = new_story(client)
    assert post(client, sid, "reject", headers, reason="no").status_code == 200
    assert who(client, sid) == expected
    failed = new_story(client, StoryStatus.FAILED)
    assert post(client, failed, "retry", headers, stage="human_review").status_code == 200
    assert who(client, failed) == expected
    queued = new_story(client, StoryStatus.FAILED)
    assert post(client, queued, "retry", headers, stage="queued").status_code == 200
    assert recorded(client, queued) == []


@pytest.mark.parametrize("base_ref", [None, "abc"], ids=["spec", "code"])
def test_reject_commits_the_reason_with_the_status(client, monkeypatch, base_ref):
    sid = new_story(client, base_ref=base_ref)
    publish = stories.bus.publish
    snapshots = []

    def spy(kind, data):
        story = data.get("story") or {}
        if story.get("id") == sid and story.get("status") == StoryStatus.QUEUED:
            # a second session sees only what is committed by now
            with Session(client.app.state.engine) as db:
                rows = db.exec(
                    select(StoryEvent).where(StoryEvent.story_id == sid).order_by(StoryEvent.id)
                ).all()
                snapshots.append([(e.kind, json.loads(e.data)) for e in rows])
        publish(kind, data)

    monkeypatch.setattr(stories.bus, "publish", spy)
    res = post(client, sid, "reject", AGENT_H, reason="not this", by="bo")
    assert res.status_code == 200, res.text
    assert len(snapshots) == 1
    (events,) = snapshots
    assert "gate_decision" in [kind for kind, _ in events]
    notes = [i for i, (kind, data) in enumerate(events) if kind == "note" and "reason" in data]
    assert len(notes) == 1, events
    (at,) = notes
    assert events[at][1] == {"reason": "not this", "by": "bo"}
    markers = [i for i, (_, data) in enumerate(events) if data.get("code_reject")]
    if base_ref:
        assert markers == [at - 1]
        marker = events[at - 1][1]
        assert (marker["gate"], marker["by"]) == ("code", "bo")
    else:
        assert markers == []


@pytest.mark.parametrize("headers,expected", ROLES)
def test_override_records_the_role(client, guard_world, headers, expected):
    sid = seed(client, guard_world[0])
    with session_scope(client.app.state.engine) as db:
        db.get(Story, sid).verify_result = json.dumps({"passed": False, "attempts": 1})
    assert post(client, sid, "approve", headers).status_code == 409
    assert post(client, sid, "approve", headers, override_verify=True).status_code == 422
    assert recorded(client, sid) == []
    res = post(client, sid, "approve", headers, override_verify=True, justification="flaky")
    assert res.status_code == 200, res.text
    (data,) = recorded(client, sid)
    assert who(client, sid) == expected
    assert data["override_verify"] is True and data["gate"] == "code"
    (row,) = decided(client, sid)
    assert row["text"].endswith(", verify overridden, review skipped")


@pytest.mark.parametrize(
    "headers,by,status,expected",
    [
        (AGENT_H, "other", 403, None),
        (AGENT_H, "boss", 200, ("agent", None)),
        (HUMAN_H, "other", 200, ("human", "alex")),
        (AGENT_H, "other", 200, ("legacy", None)),
    ],
    ids=["agent", "coordinator", "human", "legacy"],
)
def test_discard_of_unmerged_code_per_role(client, guard_world, headers, by, status, expected):
    if expected == ("legacy", None):
        drop_human_tokens(client)
    sid = seed(client, guard_world[0], work=False)
    commit_file(wt_of(guard_world, sid), "feature.txt")
    with session_scope(client.app.state.engine) as db:
        db.get(Project, db.get(Story, sid).project_id).coordinator = "boss"
    res = post(client, sid, "discard", headers, by=by, reason="old")
    assert res.status_code == status, res.text
    discards = client.get(f"/api/v1/stories/{sid}/discards", headers=AGENT_H).json()
    if expected is None:
        assert recorded(client, sid) == [] and discards == []
        return
    assert who(client, sid) == expected
    (discard,) = discards
    assert discard["actor_role"] == expected[0]


def test_legacy_approval_wording(client):
    drop_human_tokens(client)
    sid = new_story(client)
    assert post(client, sid, "approve", AGENT_H).status_code == 200
    (row,) = decided(client, sid)
    assert row["text"] == "approved by local (shared token, no owner token set)"


@pytest.mark.parametrize(
    "verb,status,body",
    [
        ("discard", StoryStatus.HUMAN_REVIEW, {"by": "boss"}),
        ("retry", StoryStatus.FAILED, {"stage": "human_review"}),
    ],
)
def test_a_secret_in_the_reason_is_redacted(client, verb, status, body):
    secret = "sk-ant-abcdefgh12345678ijkl"
    sid = new_story(client, status, base_ref="abc")
    res = post(client, sid, verb, HUMAN_H, reason=f"leaked {secret}", **body)
    assert res.status_code == 200, res.text
    with Session(client.app.state.engine) as db:
        rows = db.exec(select(StoryEvent.data).where(StoryEvent.story_id == sid)).all()
    assert all(secret not in data for data in rows)
    decisions = decided(client, sid)
    assert secret not in json.dumps(decisions)
    (row,) = decisions
    assert row["reason"] == "leaked [REDACTED:anthropic-key]"


def test_reject_clears_the_approver(client):
    save_settings(client.app.state.engine, {"write_tools_enabled": True})
    sid = new_story(client, kind=StoryKind.CODE)
    assert post(client, sid, "approve", AGENT_H).status_code == 200
    with session_scope(client.app.state.engine) as db:
        story = db.get(Story, sid)
        assert story.approved_by
        story.status = StoryStatus.HUMAN_REVIEW
    assert post(client, sid, "reject", AGENT_H, reason="no").status_code == 200
    with Session(client.app.state.engine) as db:
        assert db.get(Story, sid).approved_by is None


@pytest.mark.parametrize("headers,expected", ROLES)
@pytest.mark.parametrize(
    "tool,args,status",
    [
        ("reject_story", {"reason": "no"}, StoryStatus.HUMAN_REVIEW),
        ("discard_story", {"by": "boss"}, StoryStatus.HUMAN_REVIEW),
        ("retry_story", {"stage": "human_review"}, StoryStatus.FAILED),
    ],
)
def test_mcp_gate_tools_record_the_role(client, headers, expected, tool, args, status):
    sid = new_story(client, status, base_ref="abc")
    token = headers["Authorization"].split()[1]
    call(client, tool, {"story_id": sid, **args}, bearer=token)
    assert who(client, sid) == expected


@pytest.mark.parametrize("headers,expected", ROLES)
def test_mcp_force_merge_records_every_member(tmp_path, monkeypatch, headers, expected):
    with train_env(tmp_path, monkeypatch) as (t, server, sids, batch):
        set_api_token(t.client.app.state.engine, LEGACY)
        add_human_token(t.client.app.state.engine)
        _ci(t, batch, {"ci / test": "success"})
        args = {"project_id": t.project_id, "batch_id": batch["id"], "by": "ops", "reason": "r"}
        token = headers["Authorization"].split()[1]
        call(t.client, "force_merge_train_batch", args, bearer=token)
        for sid in sids:
            forced = [d for d in recorded(t.client, sid) if d["decision"] == "force_merge"]
            assert [(d["actor_role"], d.get("actor_label")) for d in forced] == [expected]


def test_a_green_approve_does_not_claim_an_override(client, guard_world):
    sid = seed(client, guard_world[0])
    add_event(client, sid, "status", {"from": "queued", "to": "executing"})
    add_event(client, sid, "ai_review", {"verdict": "approved"})
    res = post(client, sid, "approve", AGENT_H, override_verify=True, justification="x")
    assert res.status_code == 200, res.text
    (data,) = recorded(client, sid)
    assert data["override_verify"] is False and data["review_skipped"] is False


def test_retry_without_a_review_then_approve_is_marked(client, guard_world):
    sid = seed(client, guard_world[0])
    # reviewed before the last coder run, not after it
    add_event(client, sid, "ai_review", {"verdict": "approved"})
    add_event(client, sid, "status", {"from": "queued", "to": "executing"})
    with session_scope(client.app.state.engine) as db:
        db.get(Story, sid).status = StoryStatus.FAILED
    assert post(client, sid, "retry", AGENT_H, stage="human_review").status_code == 200
    assert post(client, sid, "approve", AGENT_H).status_code == 200
    assert [d["review_skipped"] for d in recorded(client, sid)] == [False, True]


@pytest.mark.parametrize("headers,expected", ROLES)
def test_force_merge_records_every_member(tmp_path, monkeypatch, headers, expected):
    with train_env(tmp_path, monkeypatch) as (t, server, sids, batch):
        set_api_token(t.client.app.state.engine, LEGACY)
        add_human_token(t.client.app.state.engine)
        path = f"batches/{batch['id']}/force-merge"
        _ci(t, batch, {"ci / test": "failure"})
        assert _post(t, path, {"by": "ops", "reason": "r"}).status_code == 409

        def forced(sid):
            return [d for d in recorded(t.client, sid) if d["decision"] == "force_merge"]

        assert [forced(sid) for sid in sids] == [[], []]
        _ci(t, batch, {"ci / test": "success"})
        res = t.client.post(
            f"/api/v1/projects/{t.project_id}/train/{path}",
            json={"by": "ops", "reason": "r"},
            headers=headers,
        )
        assert res.status_code == 200, res.text
        for sid in sids:
            assert [(d["actor_role"], d.get("actor_label")) for d in forced(sid)] == [expected]


def test_auto_gates_record_auto(tmp_path, monkeypatch, legacy_review, stub_proof):
    with gate_client(tmp_path, monkeypatch, "auto.db") as (client, repo):
        project = make_project(client, repo, default_gate_spec="auto", default_gate_code="auto")
        story = client.post(
            "/api/v1/stories",
            json={"title": "g", "project_id": project["id"], "execution": "headless"},
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")
        done = wait_for_status(client, story["id"], ("done", "human_review", "failed"))
        assert done["status"] == "done", done.get("error")
        rows = client.get(f"/api/v1/stories/{story['id']}").json()["decisions"]
        assert [(r["gate"], r["actor_role"], r["text"]) for r in rows] == [
            ("spec", "auto", "approved (automatic)"),
            ("code", "auto", "approved (automatic)"),
        ]


def test_auto_approve_after_ai_review_records_auto(client):
    sid = new_story(client, StoryStatus.AI_REVIEW)
    client.app.state.story_runner._finish(
        sid, StoryStatus.DONE, StoryStatus.AI_REVIEW, approved_by="auto (ai-approved)"
    )
    assert who(client, sid) == ("auto", None)


def test_conflict_round_records_no_decision(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.main_commit("b.txt", "b changed on main\n")
    stub_coder(monkeypatch, env, {}, [])
    assert env.conflict(["a.txt"], ["x" * 32])
    env.run()
    assert env.story().approved_by == "auto (conflict round)"  # it did land
    with Session(env.engine) as db:
        kinds = db.exec(select(StoryEvent.kind).where(StoryEvent.story_id == env.sid)).all()
    assert "gate_decision" not in kinds


def test_old_events_read_role_not_recorded(client):
    sid = new_story(client, StoryStatus.DONE)
    add_event(client, sid, "status", {"to": "executing", "approved_by": "bo", "execute": True})
    add_event(client, sid, "note", {"code_reject": True, "gate": "code", "by": "bo"})
    add_event(client, sid, "verify", {"passed": True, "override": True, "by": "bo"})
    add_event(client, sid, "status", {"to": "human_review", "approved_by": "bo", "error": "e"})
    add_event(client, sid, "status", {"to": "done", "approved_by": "auto (gate)"})
    texts = [
        "approved by bo (role not recorded)",
        "rejected by bo (role not recorded)",
        "approved by auto (gate) (role not recorded), verify overridden",
    ]
    assert [d["text"] for d in decided(client, sid)] == texts
    for view in ("compact", "full"):
        out = call(client, "get_story", {"story_id": sid, "view": view}, bearer=LEGACY)
        assert "## Decisions" in out
        assert all(t in out for t in texts)
