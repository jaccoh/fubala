"""The capture sweep: recorded events become candidate facts, on Postgres."""

import json
import logging
import math
import threading
import time
from contextlib import contextmanager
from datetime import timedelta

import pytest
from conftest import MINIMAL_SPEC, FakeGateway, park_scheduler
from fastapi.testclient import TestClient
from headless_helpers import wait_for_condition, wait_for_status
from sqlalchemy import insert, select, text, update
from sqlmodel import Session
from test_respec_flow import ScriptedGateway, make_client
from test_story_gates import (
    GateScriptedGW,
    gate_client,
)

from app import memory, memory_capture, memory_contradictions
from app.main import create_app
from app.memory_models import memory_captures, memory_facts, memory_log, memory_runs
from app.models import DiscardRecord, Epic, Project, Story, StoryEvent, utcnow
from app.providers import Delta, Usage
from app.runner import record_event

SWEEP = memory_capture.sweep
BASE = "/api/v1/memory"


@pytest.fixture(autouse=True)
def _postgres(memory_pg, monkeypatch):
    """Postgres, and only the tests sweep, not the scheduler."""
    monkeypatch.setattr(memory_capture, "sweep", lambda engine: None)
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")


@contextmanager
def _app():
    with TestClient(create_app(gateway=FakeGateway())) as client:
        yield client


@pytest.fixture
def client():
    with _app() as c:
        with Session(c.app.state.engine) as db:
            db.add(Project(id="pa", name="alpha", root="/tmp/pa", coordinator="Kim"))
            db.add(Epic(id="ep", title="Exports epic"))
            db.commit()
            db.add(Story(id="s1", title="Order export", status="backlog", project_id="pa"))
            db.commit()
        _sweep(c)  # the first run: everything after this is captured
        yield c


def _sweep(client):
    SWEEP(client.app.state.engine)


def _event(client, kind, data, story="s1"):
    with Session(client.app.state.engine) as db:
        record_event(db, story, kind, data)
        db.commit()


def _rows(client, table):
    with client.app.state.engine.connect() as conn:
        return [dict(r) for r in conn.execute(select(table)).mappings()]


def _facts(client):
    return sorted(_rows(client, memory_facts), key=lambda f: f["doc"]["source"]["event_id"])


def _captured(client):
    """(kind, text) of every candidate after a sweep, oldest event first."""
    _sweep(client)
    return [(f["kind"], f["doc"]["text"]) for f in _facts(client)]


def _search(client, phrasing):
    res = client.post(f"{BASE}/search", json={"phrasings": [phrasing], "sources": "facts"})
    assert res.status_code == 200, res.text
    return res.json()["hits"]


def _age(client, days):
    """Make every recorded event `days` old."""
    with client.app.state.engine.begin() as conn:
        for table in ("story_events", "epic_events"):
            conn.execute(
                text(f"UPDATE {table} SET created_at = :at"),
                {"at": (utcnow() - timedelta(days=days)).replace(tzinfo=None)},
            )


def _human(client):
    res = client.post("/api/v1/auth/bootstrap", json={"label": "owner", "secret": "s3cret"})
    return {"Authorization": f"Bearer {res.json()['token']}"}


# ---- through the real pipeline ----------------------------------------------


def _one(client, moment_why, reason, sid):
    _sweep(client)
    (hit,) = [h for h in _search(client, reason) if reason in h["text"].lower()]
    assert (hit["kind"], hit["why"], hit["state"]) == ("lesson", moment_why, "candidate")
    assert hit["label"] == "not yet checked"
    assert hit["source"]["type"] == "story" and hit["source"]["id"] == sid
    assert hit["source"]["event_id"] and hit["source"]["at"] and hit["source"]["by"]
    assert reason in hit["text"].lower()
    return hit


def test_rejects_at_the_spec_and_code_gate(tmp_path, monkeypatch):
    with gate_client(tmp_path, monkeypatch, "rejects.db") as (client, _):
        _sweep(client)
        sid = client.post(
            "/api/v1/stories", json={"title": "Order export", "execution": "headless"}
        ).json()["id"]
        client.post(f"/api/v1/stories/{sid}/queue")
        wait_for_status(client, sid, ("human_review",))
        park_scheduler(client)
        client.post(
            f"/api/v1/stories/{sid}/reject", json={"reason": "stream the rows", "by": "owner"}
        )
        _one(client, "rejected at the spec gate", "stream the rows", sid)

        client.patch("/api/v1/settings", json={"story_poll_interval": 0.05})
        client.portal.call(client.app.state.story_runner._drain_wake.set)
        wait_for_status(client, sid, ("human_review",))
        client.post(f"/api/v1/stories/{sid}/approve", json={"by": "owner"})

        def reviewed():
            story = wait_for_status(client, sid, ("human_review",))
            if story["ai_review"] and any(e["kind"] == "spec_approved" for e in story["events"]):
                return story

        wait_for_condition(reviewed, "the AI review after the spec approval")
        park_scheduler(client)
        res = client.post(
            f"/api/v1/stories/{sid}/reject", json={"reason": "paginate the export", "by": "owner"}
        )
        assert res.status_code == 200, res.text
        _one(client, "rejected at the code gate", "paginate the export", sid)
        body = {"phrasings": ["paginate"], "sources": "facts"}
        out = client.post(f"{BASE}/search", json=body).json()
        assert out["hits"][0]["label"] == "not yet checked"


def test_ai_review_park_and_not_the_retry_before_it(tmp_path, monkeypatch):
    gateway = ScriptedGateway(lambda user: "nope\n\nVERDICT: REJECTED - far too vague")
    with make_client(tmp_path, monkeypatch, gateway) as client:
        _sweep(client)
        sid = client.post("/api/v1/stories", json={"title": "vague"}).json()["id"]
        client.post(f"/api/v1/stories/{sid}/queue")
        deadline = time.monotonic() + 60
        while "times by AI review" not in json.dumps(
            client.get(f"/api/v1/stories/{sid}").json()["events"]
        ):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        _one(client, "parked by repeated AI review rejections", "far too vague", sid)
        assert len(_facts(client)) == 1


def test_code_review_park(tmp_path, monkeypatch):
    gateway = GateScriptedGW(code_review_verdict="rejected", rewrite_content="VALUE = 2\n")
    with gate_client(tmp_path, monkeypatch, "park.db", gateway=gateway) as (client, _):
        _sweep(client)
        sid = client.post(
            "/api/v1/stories",
            json={"title": "loop", "execution": "headless", "gate_spec": "auto"},
        ).json()["id"]
        client.post(f"/api/v1/stories/{sid}/queue")
        deadline = time.monotonic() + 90
        while "code review rejected" not in (
            client.get(f"/api/v1/stories/{sid}").json()["error"] or ""
        ):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        _sweep(client)
        (fact,) = _facts(client)
        assert fact["doc"]["why"] == "parked by repeated code review rejections"
        assert fact["doc"]["text"].startswith("code review rejected ")


def test_spec_gate_held_by_a_rejecting_review(tmp_path, monkeypatch):
    gateway = GateScriptedGW(spec_verdict="rejected - no rollback plan")
    with gate_client(tmp_path, monkeypatch, "held.db", gateway=gateway) as (client, _):
        _sweep(client)
        sid = client.post(
            "/api/v1/stories",
            json={"title": "held", "execution": "headless", "gate_spec": "auto"},
        ).json()["id"]
        client.post(f"/api/v1/stories/{sid}/queue")
        wait_for_status(client, sid, ("human_review",))
        deadline = time.monotonic() + 30
        while not client.get(f"/api/v1/stories/{sid}").json()["ai_verdict"] == "rejected":
            assert time.monotonic() < deadline
            time.sleep(0.05)
        hit = _one(client, "parked by a rejecting AI review at the spec gate", "rollback", sid)
        assert hit["source"]["by"] == "ai-reviewer"


class _FailingSpec(FakeGateway):
    async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None):
        yield Delta(
            text=f"{MINIMAL_SPEC}\nFUBALA_FAIL\nreason: no sales data\n"
            "missing: 28 days\nunblock: wait\n"
        )
        yield Usage(prompt_tokens=1, completion_tokens=1)


def test_deliberate_fail():
    with TestClient(create_app(gateway=_FailingSpec())) as client:
        _sweep(client)
        sid = client.post("/api/v1/stories", json={"title": "forecast"}).json()["id"]
        client.post(f"/api/v1/stories/{sid}/queue")
        wait_for_status(client, sid, ("failed",))
        hit = _one(client, "deliberate fail", "no sales data", sid)
        assert hit["text"] == "no sales data; Missing: 28 days; Unblock: wait"


# ---- the other moments --------------------------------------------------------


def test_superseded_declined_and_vetoed(client):
    _event(client, "status", {"to": "superseded", "reason": "merged into s2", "by": "Kim"})
    _event(client, "status", {"to": "superseded", "declined": True, "reason": "not wanted"})
    _event(client, "status", {"to": "proposed", "vetoed": True, "reason": "too risky"})
    _event(client, "status", {"to": "superseded"})  # no reason
    assert _captured(client) == [
        ("decision", "merged into s2"),
        ("decision", "not wanted"),
        ("decision", "too risky"),
    ]
    assert [f["doc"]["source"]["by"] for f in _facts(client)] == ["Kim", "owner", "owner"]


def _discard_record(client, reason, action="discard"):
    with Session(client.app.state.engine) as db:
        db.add(
            DiscardRecord(
                story_id="s1", action=action, reason=reason, by="Kim", branch="b", commit="c"
            )
        )
        db.commit()


def test_discarded_takes_the_reason_of_its_own_discard(client):
    discarded = {"from": "human_review", "to": "backlog", "discarded": True}
    _discard_record(client, "wrong approach")
    _discard_record(client, "newer wrong approach")
    _discard_record(client, "a respec, not a discard", action="respec")
    _event(client, "status", discarded)
    _event(client, "status", discarded)  # nothing recorded since the previous discard
    assert _captured(client) == [("decision", "newer wrong approach")]
    assert _facts(client)[0]["doc"]["source"]["by"] == "Kim"


def test_binding_note_through_the_api(client):
    url = "/api/v1/stories/s1/notes"
    client.post(url, json={"body": "use the blue palette", "author": "Kim", "as_feedback": True})
    client.post(url, json={"body": "plain remark", "author": "Kim"})
    client.post(url, json={"body": "from the pipeline", "author": "fubala", "as_feedback": True})
    assert _captured(client) == [("decision", "use the blue palette")]


def test_landings(client):
    _event(client, "status", {"to": "done", "merged": True})
    _event(client, "status", {"to": "done", "confirmed_landed": True, "by": "Kim"})
    _event(client, "land_reconciled", {"to": "done"})
    _event(client, "status", {"to": "done"})  # closed as no code
    assert _captured(client) == [("fact", "Landed: Order export")] * 3
    fact = _facts(client)[0]
    assert fact["doc"]["valid_from"] == utcnow().date().isoformat()
    assert (fact["scope"], fact["project_id"], fact["epic_id"]) == ("project", "pa", None)


def test_a_malformed_landing_row_gives_no_fact(client):
    with Session(client.app.state.engine) as db:
        db.add(StoryEvent(story_id="s1", kind="land_reconciled", data="{broken"))
        db.commit()
    assert _captured(client) == []


def test_story_asks_both_kinds(client):
    owner = {"title": "a", "asked_by": "owner", "asked_words": "nooit zonder backup"}
    created = client.post("/api/v1/stories", json=owner).json()["id"]
    ending = client.post(
        "/api/v1/stories",
        json={**owner, "asked_words": "maak een export", "done_when": "export works"},
    ).json()["id"]
    res = client.patch(
        "/api/v1/stories/s1",
        json={"asked_by": "Noor", "asked_words": "graag donker", "asked_at": "2026-12-01"},
    )
    assert res.status_code == 200, res.text
    assert _captured(client) == [
        ("owner_rule", "nooit zonder backup"),
        ("open_point", "maak een export"),
        ("open_point", "graag donker"),
    ]
    first, _, last = _facts(client)
    assert first["doc"]["source"]["quote"] == "nooit zonder backup"
    assert first["doc"]["source"]["id"] == created != ending
    assert last["doc"]["source"]["date"] == "2026-12-01"
    # the same words again give nothing new, changed words do
    client.patch("/api/v1/stories/s1", json={"asked_words": "graag donker"})
    client.patch("/api/v1/stories/s1", json={"asked_words": "graag licht"})
    assert [t for _, t in _captured(client)][3:] == ["graag licht"]


def test_words_set_after_creation_come_from_the_ask_event(client):
    sid = client.post("/api/v1/stories", json={"title": "later"}).json()["id"]
    client.patch(
        f"/api/v1/stories/{sid}", json={"asked_by": "owner", "asked_words": "toch maar wel"}
    )
    assert _captured(client) == [("owner_rule", "toch maar wel")]
    (fact,) = _facts(client)
    kinds = {r["moment"] for r in _rows(client, memory_captures)}
    assert kinds == {"ask"} and fact["doc"]["source"]["by"] == "owner"


def test_epic_ask(client):
    headers = _human(client)
    res = client.post(
        "/api/v1/epics",
        json={"title": "Big", "asked_by": "owner", "asked_words": "alles in het Engels"},
        headers=headers,
    )
    assert res.status_code == 201, res.text
    epic_id = res.json()["id"]
    res = client.patch(
        f"/api/v1/epics/{epic_id}",
        json={"asked_words": "alles in het Nederlands"},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    assert _captured(client) == [
        ("owner_rule", "alles in het Engels"),
        ("owner_rule", "alles in het Nederlands"),
    ]
    fact = _facts(client)[0]
    assert (fact["scope"], fact["epic_id"]) == ("epic", epic_id)
    assert fact["doc"]["source"]["type"] == "epic" and fact["doc"]["words"] == "Big"


def test_bookkeeping_gives_no_candidate(client):
    for data in (
        {"reason": "coder produced no changes; requeued", "by": "code-reviewer"},
        {"reason": "rejected by code reviewer", "by": "code-reviewer", "code_review_reject": True},
        {"reason": "too vague", "by": "ai-reviewer"},
        {"reason": "lease released", "by": "scheduler"},
        {"reason": "blocked", "by": "Kim", "feedback": False},
        {"reason": "interrupted", "kind": "proc_cleanup"},
        {"reason": "no by"},
        {"declined": True, "reason": "x", "by": "Kim", "feedback": False},
        {"ask": "dropped", "reason": "x", "by": "Kim", "feedback": False},
        {"code_reject": True, "gate": "code", "by": "Kim", "head": ""},
    ):
        _event(client, "note", data)
    _event(client, "ai_review", {"verdict": "rejected"})
    _event(client, "gate_auto", {"gate": "code", "approved": False})
    _event(client, "ai_review", {"verdict": "rejected"})
    _event(client, "note", {"reason": "   ", "by": "Kim"})
    with client.app.state.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO story_events (story_id, kind, data, created_at) "
                "VALUES ('s1', 'note', '{broken', now())"
            )
        )
    _event(client, "note", {"reason": "after the bad ones", "by": "Kim"})
    assert _captured(client) == [("lesson", "after the bad ones")]


# ---- position, safety and use -------------------------------------------------


def _reject(client, reason):
    _event(client, "note", {"reason": reason, "by": "Kim"})


def test_a_crash_inside_a_page_gives_each_event_one_candidate(client, monkeypatch):
    for n in range(3):
        _reject(client, f"reason {n}")
    real, calls = memory_capture.memory.capture, []

    def crash_on_second(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise RuntimeError("crash")
        return real(*args, **kwargs)

    monkeypatch.setattr(memory_capture.memory, "capture", crash_on_second)
    with pytest.raises(RuntimeError):
        _sweep(client)
    assert _facts(client) == []  # the page rolled back as a whole
    monkeypatch.setattr(memory_capture.memory, "capture", real)
    with _app() as other:
        _sweep(other)
        assert [t for _, t in _captured(other)] == ["reason 0", "reason 1", "reason 2"]


def test_pages_and_a_late_commit_with_a_lower_id(client, monkeypatch):
    monkeypatch.setattr(memory_capture, "PAGE", 2)
    with client.app.state.engine.connect() as late:
        late.execute(
            text(
                "INSERT INTO story_events (story_id, kind, data, created_at) "
                "VALUES ('s1', 'note', :data, :at)"
            ),
            {
                "data": json.dumps({"reason": "committed late", "by": "Kim"}),
                "at": utcnow().replace(tzinfo=None),
            },
        )
        for n in range(3):
            _reject(client, f"early {n}")
        assert len(_captured(client)) == 3
        late.commit()
    assert [t for _, t in _captured(client)] == ["committed late", "early 0", "early 1", "early 2"]


def _position(client):
    with client.app.state.engine.connect() as conn:
        return json.loads(
            conn.scalar(text("SELECT value FROM app_settings WHERE key = 'memory_capture'"))
        )


def test_the_position_passes_only_settled_events(client):
    before = _position(client)["story_events"]
    _reject(client, "settles later")
    _sweep(client)
    assert _position(client)["story_events"] == before
    _age(client, 1)
    _sweep(client)
    assert _position(client)["story_events"] > before


def test_first_run_ignores_older_events_until_backfill(client):
    with client.app.state.engine.begin() as conn:
        conn.execute(text("DELETE FROM app_settings WHERE key = 'memory_capture'"))
    _reject(client, "three days old")
    _age(client, 3)
    assert _captured(client) == []
    url = "/api/v1/settings"
    for bad in (-1, 366):
        assert client.patch(url, json={"memory_capture_backfill_days": bad}).status_code == 422
    assert client.patch(url, json={"memory_capture_backfill_days": 2}).status_code == 200
    assert _captured(client) == []
    client.patch(url, json={"memory_capture_backfill_days": 5})
    assert _captured(client) == [("lesson", "three days old")]
    assert _captured(client) == [("lesson", "three days old")]
    assert _position(client)["backfill_days"] == 5
    reset = client.patch(url, json={"memory_capture_backfill_days": None}).json()
    assert reset["memory_capture_backfill_days"] == 0


def test_a_secret_is_skipped_and_never_written(client, caplog):
    secret = "gh" + "p_" + "a1B2" * 9
    _reject(client, "x" * 500 + f" token {secret}")
    with caplog.at_level(logging.WARNING, logger="app.memory_capture"):
        _sweep(client)
        _sweep(client)
    assert _facts(client) == []
    (row,) = _rows(client, memory_captures)
    assert row["skipped"] == "secret" and row["fact_id"] is None
    (record,) = [r for r in caplog.records if r.name == "app.memory_capture"]
    assert row["event_key"] in record.getMessage()
    written = [_rows(client, t) for t in (memory_captures, memory_facts, memory_log)]
    assert secret not in caplog.text + str(written) + str(_position(client))


def test_long_and_unstorable_text(client):
    _reject(client, "nul\x00 and \ud800 " + "long " * 200)
    (fact,) = _captured(client)
    assert len(fact[1]) == 400 and fact[1].endswith("...")
    assert fact[1].startswith("nul\ufffd and \ufffd ")
    source = _facts(client)[0]["doc"]["source"]
    assert source["id"] == "s1" and source["event_id"]


def test_candidates_stay_out_of_the_pack_and_need_a_coordinator(client):
    client.patch(
        "/api/v1/stories/s1", json={"asked_by": "owner", "asked_words": "altijd een backup"}
    )
    _sweep(client)
    (fact,) = _facts(client)
    for role in ("coordinator", "spec_writer", "coder", "reviewer"):
        pack = client.get(f"{BASE}/pack", params={"story": "s1", "role": role}).json()["pack"]
        assert fact["id"] not in pack and "altijd een backup" not in pack
    url = f"{BASE}/facts/{fact['id']}/state"
    body = {"action": "accept", "by": "some agent", "reason": "ok"}
    assert client.post(url, json=body).status_code == 403
    res = client.post(url, json={**body, "by": "Kim"})
    assert res.status_code == 200, res.text
    assert res.json()["state"] == "current" and "label" not in res.json()


def test_the_scheduler_runs_the_sweep(monkeypatch):
    monkeypatch.setattr(memory_capture, "sweep", SWEEP)
    monkeypatch.setattr(memory_capture, "INTERVAL", 0.05)
    with _app() as client:
        client.patch("/api/v1/settings", json={"story_poll_interval": 0.05})
        deadline = time.monotonic() + 30
        while True:
            with client.app.state.engine.connect() as conn:
                if conn.scalar(text("SELECT 1 FROM app_settings WHERE key = 'memory_capture'")):
                    break
            assert time.monotonic() < deadline
            time.sleep(0.05)
        sid = client.post("/api/v1/stories", json={"title": "t"}).json()["id"]
        client.post(
            f"/api/v1/stories/{sid}/notes",
            json={"body": "picked up by itself", "author": "Kim", "as_feedback": True},
        )
        while not _facts(client):
            assert time.monotonic() < deadline
            time.sleep(0.05)


def _done(client):
    with Session(client.app.state.engine) as db:
        db.get(Story, "s1").status = "done"
        db.commit()


def test_a_landing_is_current_at_once(client):
    _done(client)
    _event(client, "status", {"to": "done", "merged": True})
    _sweep(client)
    (hit,) = _search(client, "export")
    assert (hit["state"], hit["trust"], hit["text"]) == (
        "current",
        "pipeline",
        "Landed: Order export",
    )
    assert _rows(client, memory_runs) == []


def _start_step(client):
    """The start step as a fresh process runs it, one page per tick."""
    runner = client.app.state.story_runner
    runner._memory_due["memory_landings"] = 0.0
    deadline = time.monotonic() + 30
    while runner._memory_due["memory_landings"] != math.inf:
        assert time.monotonic() < deadline
        client.portal.call(runner._drain_wake.set)
        time.sleep(0.05)


def test_the_start_step_accepts_untouched_landing_candidates(client, monkeypatch):
    _done(client)
    for _ in range(6):
        _event(client, "land_reconciled", {"to": "done"})
    _sweep(client)
    ids = [f["id"] for f in _facts(client)]
    touched = ids[0]
    with client.app.state.engine.begin() as conn:
        conn.execute(update(memory_facts).values(state="candidate"))
        conn.execute(
            insert(memory_log).values(
                fact_id=touched, action="propose", by="x", role="system", at=utcnow()
            )
        )
    monkeypatch.setattr(memory_capture, "LANDING_PAGE", 2)
    _start_step(client)
    states = {f["id"]: f["state"] for f in _facts(client)}
    assert states == {i: "candidate" if i == touched else "current" for i in ids}
    log = _rows(client, memory_log)
    accepted = [r for r in log if r["action"] == "accept"]
    assert sorted(r["fact_id"] for r in accepted) == sorted(ids[1:])
    assert {(r["by"], r["role"]) for r in accepted} == {("memory-capture", "system")}
    assert accepted[0]["before"]["state"] == "candidate"
    _start_step(client)
    assert len(_rows(client, memory_log)) == len(log)


@pytest.mark.parametrize("side", ["reporting", "non-reporting"])
def test_the_start_step_leaves_a_contradicted_landing_a_candidate(client, monkeypatch, side):
    _done(client)
    for _ in range(2):
        _event(client, "land_reconciled", {"to": "done"})
    _sweep(client)
    landing, uninvolved = (f["id"] for f in _facts(client))
    ordinary = {
        "scope": "general",
        "project_id": None,
        "epic_id": None,
        "kind": "fact",
        "doc": {"text": "exports are off", "why": None, "source": {"type": "chat"}},
    }
    with client.app.state.engine.begin() as conn:
        conn.execute(update(memory_facts).values(state="candidate"))
        assert memory.capture(conn, "ordinary", "test", fact=ordinary)
        other = conn.scalar(
            select(memory_captures.c.fact_id).where(memory_captures.c.event_key == "ordinary")
        )
        pair = [memory.lock_fact(conn, i) for i in (landing, other)]
        if side == "non-reporting":
            pair.reverse()
        assert memory_contradictions.report(conn, *pair, "Kim", "agent")
    monkeypatch.setattr(memory_capture, "LANDING_PAGE", 1)
    _start_step(client)
    states = {f["id"]: f["state"] for f in _rows(client, memory_facts)}
    assert (states[landing], states[uninvolved]) == ("candidate", "current")
    accepted = [r["fact_id"] for r in _rows(client, memory_log) if r["action"] == "accept"]
    assert accepted == [uninvolved]


def test_health_answers_while_the_start_step_is_blocked(monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def blocked(engine):
        entered.set()
        release.wait(30)
        return 0

    monkeypatch.setattr(memory_capture, "accept_landings", blocked)
    with _app() as client:
        try:
            assert entered.wait(30)
            assert client.get("/api/v1/health").status_code == 200
            assert not release.is_set()
        finally:
            release.set()
