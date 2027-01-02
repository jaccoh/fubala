"""Facts become doubtful when their source changes. Postgres only."""

import json
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from conftest import FakeGateway, git
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlmodel import Session
from test_memory import _landing

from app import mcp_tools, memory_sources
from app.main import create_app
from app.memory_models import memory_facts, memory_log
from app.models import (
    DiscardRecord,
    Epic,
    EpicEvent,
    EpicProject,
    Project,
    Repo,
    Story,
    StoryEvent,
    StoryStatus,
)
from app.settings_store import save_settings

BASE = "/api/v1/memory"
SID, OTHER, EID = "a1" * 16, "b2" * 16, "c3" * 16
REAL_SWEEP = memory_sources.sweep


def _seed(app):
    with Session(app.state.engine) as db:
        db.add(Project(id="pa", name="alpha", root="/tmp/pa", coordinator="Kim"))
        db.add(Project(id="pb", name="beta", root="/tmp/pb", coordinator="Kim"))
        db.add(Epic(id=EID, title="Exports"))
        db.add(EpicProject(epic_id=EID, project_id="pa"))
        db.add(Story(id=SID, title="Invoice list", project_id="pa"))
        db.add(Story(id=OTHER, title="Queue move", project_id="pa"))
        db.commit()


@pytest.fixture
def client(memory_pg, monkeypatch):
    """The scheduler's own sweep is off; tests call REAL_SWEEP."""
    monkeypatch.setattr(memory_sources, "sweep", lambda engine, git: None)
    app = create_app(gateway=FakeGateway())
    with TestClient(app) as c:
        _seed(app)
        yield c


def _sweep(client, git_too=True):
    REAL_SWEEP(client.app.state.engine, git_too)


def _remember(client, source, kind="decision", **fields):
    body = {
        "by": "Kim",
        "kind": kind,
        "scope": "project",
        "project": "pa",
        "text": f"Exports stream row by row {len(_facts(client))}",
        "source": {"quote": "zo doen we het", "date": "2026-12-01", **source},
        "relation": "addition",
        **fields,
    }
    res = client.post(f"{BASE}/facts", json=body)
    assert res.status_code == 201, res.text
    return res.json()["id"]


def _facts(client):
    with client.app.state.engine.connect() as conn:
        return [dict(r) for r in conn.execute(select(memory_facts)).mappings()]


def _fact(client, fact_id):
    return client.get(f"{BASE}/facts/{fact_id}").json()


def _log_rows(client):
    with client.app.state.engine.connect() as conn:
        return conn.scalar(select(func.count()).select_from(memory_log))


def _confirm(client, fact_id):
    body = {"action": "confirm", "by": "Kim", "reason": "still true"}
    res = client.post(f"{BASE}/facts/{fact_id}/state", json=body)
    assert res.status_code == 200, res.text


def _items(client, name="Kim"):
    items = client.get("/api/v1/my_work", params={"as": name}).json()["items"]
    return [i for i in items if i["kind"] == "doubtful_facts"]


def _event(db, story_id, **data):
    db.add(StoryEvent(story_id=story_id, kind="status", data=json.dumps(data)))


def _record(db, reason):
    db.add(
        DiscardRecord(
            story_id=SID, action="discard", reason=reason, branch="b", commit="c"
        )
    )


def _supersede(client, story_id=SID, reason="replaced by the queue"):
    res = client.post(
        f"/api/v1/stories/{story_id}/supersede", json={"by": "Kim", "reason": reason}
    )
    assert res.status_code == 200, res.text


# one function per cause: change the source, return (source, extra fields, expected words)


def _superseded(client):
    _supersede(client)
    return {"type": "story", "id": SID[:8]}, {}, ["Invoice list", "replaced by the queue"]


def _carried(client):
    _supersede(client, OTHER)
    return {"type": "chat"}, {"carried_by": f"stories {OTHER[:12]}, deadbeef"}, ["Queue move"]


def _discarded(client):
    with Session(client.app.state.engine) as db:
        _record(db, "wrong approach")
        _event(db, SID, to="backlog", discarded=True)
        db.commit()
    said = f'Story {SID[:8]} "Invoice list" had its work discarded: wrong approach.'
    return {"type": "story", "id": SID}, {}, [said]


def _gone(client):
    assert client.delete(f"/api/v1/stories/{SID}").status_code == 204
    return {"type": "story", "id": SID}, {}, [SID[:8], "no longer exists"]


def _abandoned(client):
    with Session(client.app.state.engine) as db:
        db.get(Epic, EID).status = "archived"
        db.add(EpicEvent(epic_id=EID, kind="abandoned", data="{}"))
        db.commit()
    return {"type": "epic", "id": EID}, {}, ["Exports", "abandoned"]


def _deleted(client):
    assert client.delete(f"/api/v1/epics/{EID}").status_code == 204
    return {"type": "epic", "id": EID}, {}, [EID[:8], "was deleted"]


def _setting(client):
    save_settings(client.app.state.engine, {"model_slots": 5})
    source = {"type": "setting", "id": "model_slots", "value": 2}
    return source, {}, ["model_slots is now 5", "recorded with 2"]


CAUSES = [_superseded, _carried, _discarded, _gone, _abandoned, _deleted, _setting]


@pytest.mark.parametrize("cause", CAUSES)
def test_each_cause_doubts_a_fact_and_only_notes_an_owner_rule(client, cause):
    source, fields, words = cause(client)
    fact_id = _remember(client, source, **fields)
    rule_id = _remember(client, source, kind="owner_rule", **fields)
    _sweep(client)

    fact, rule = _fact(client, fact_id), _fact(client, rule_id)
    assert fact["state"] == "doubtful" and rule["state"] == "current"
    for word in words:
        assert word in fact["doubt_reason"] and word in rule["source_note"]
    assert rule["doubt_reason"] is None
    [item] = _items(client)
    assert fact_id in item["detail"] and rule_id in item["detail"]
    assert item["title"].endswith(": 2")

    rows, facts = _log_rows(client), _facts(client)
    _sweep(client)
    with TestClient(create_app(gateway=FakeGateway())) as restarted:
        _sweep(restarted)
    assert (_log_rows(client), _facts(client)) == (rows, facts)

    _confirm(client, fact_id)
    _confirm(client, rule_id)
    _sweep(client)
    assert _fact(client, fact_id)["state"] == "current"
    assert _fact(client, rule_id)["source_note"] is None
    assert _items(client) == []


def test_a_confirmed_fact_is_marked_again_for_a_new_cause(client):
    fact_id = _remember(client, {"type": "story", "id": SID}, carried_by=OTHER)
    _supersede(client)
    _sweep(client)
    _confirm(client, fact_id)
    _supersede(client, OTHER)
    _sweep(client)
    fact = _fact(client, fact_id)
    assert fact["state"] == "doubtful"
    assert "Queue move" in fact["doubt_reason"]
    assert "Invoice list" not in fact["doubt_reason"]


def test_a_discard_followed_by_done_and_an_ambiguous_prefix_are_not_judged(client):
    with Session(client.app.state.engine) as db:
        _event(db, SID, to="backlog", discarded=True)
        _event(db, SID, to="done")
        db.add(Story(id="d4" * 4 + "0" * 24, title="one", status=StoryStatus.SUPERSEDED))
        db.add(Story(id="d4" * 4 + "1" * 24, title="two", status=StoryStatus.SUPERSEDED))
        db.commit()
    done = _remember(client, {"type": "story", "id": SID})
    ambiguous = _remember(client, {"type": "story", "id": "d4" * 4})
    _sweep(client)
    assert _fact(client, done)["state"] == "current"
    assert _fact(client, ambiguous)["state"] == "current"


def test_a_discard_without_a_record_does_not_repeat_an_older_reason(client):
    with Session(client.app.state.engine) as db:
        _record(db, "wrong approach")
        _event(db, SID, to="backlog", discarded=True)
        db.commit()
        _event(db, SID, to="backlog", discarded=True)
        db.commit()
    fact_id = _remember(client, {"type": "story", "id": SID})
    _sweep(client)
    reason = _fact(client, fact_id)["doubt_reason"]
    assert "discarded" in reason and "wrong approach" not in reason


def test_reverted_landing_counts_unless_the_revert_is_reverted(client, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")

    def commit(name):
        (repo / name).write_text(name)
        git(repo, "add", name)
        git(repo, "commit", "-m", name)
        return git(repo, "rev-parse", "HEAD").strip()

    def revert(sha):
        git(repo, "revert", "--no-edit", sha)
        return git(repo, "rev-parse", "HEAD").strip()

    def publish():
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    commit("base")
    taken, restored = commit("taken"), commit("restored")
    taken_revert = revert(taken)
    revert(revert(restored))
    publish()
    with Session(client.app.state.engine) as db:
        db.add(
            Repo(
                id="ra",
                project_id="pa",
                name="alpha",
                clone_url=str(repo),
                local_path=str(repo),
            )
        )
        db.get(Project, "pa").primary_repo_id = "ra"
        db.get(Story, SID).landed_sha = taken
        db.get(Story, OTHER).landed_sha = restored
        db.commit()
    fact_id = _remember(client, {"type": "story", "id": SID})
    rule_id = _remember(client, {"type": "story", "id": SID}, kind="owner_rule")
    kept = _remember(client, {"type": "story", "id": OTHER})

    _sweep(client, git_too=False)
    assert _fact(client, fact_id)["state"] == "current"
    _sweep(client)
    assert taken_revert[:8] in _fact(client, fact_id)["doubt_reason"]
    assert _fact(client, fact_id)["state"] == "doubtful"
    assert _fact(client, rule_id)["state"] == "current"
    assert taken_revert[:8] in _fact(client, rule_id)["source_note"]
    assert _fact(client, kept)["state"] == "current"
    assert len(_items(client)) == 1


def test_a_confirm_racing_the_sweep_is_not_overwritten(client, monkeypatch):
    fact_id = _remember(client, {"type": "story", "id": SID})
    _supersede(client)
    real = memory_sources._mark

    def raced(engine, ident, causes):
        real(engine, ident, causes)
        _confirm(client, ident)
        real(engine, ident, causes)

    monkeypatch.setattr(memory_sources, "_mark", raced)
    _sweep(client)
    assert _fact(client, fact_id)["state"] == "current"


def test_setting_is_compared_by_meaning_and_the_value_is_redacted(client):
    same = _remember(client, {"type": "setting", "id": "model_slots", "value": "2"})
    truth = _remember(client, {"type": "setting", "id": "chat_tools_enabled", "value": "true"})
    alias = _remember(client, {"type": "setting", "id": "max_parallel_stories", "value": 2})
    _sweep(client)
    assert {_fact(client, i)["state"] for i in (same, truth, alias)} == {"current"}

    planted = "gh" + "p_" + "a" * 36  # split: the hygiene scan flags the prefix
    changed = _remember(client, {"type": "setting", "id": "allowed_commands", "value": "ls"})
    save_settings(client.app.state.engine, {"allowed_commands": f"{planted} {'x' * 200}"})
    _sweep(client)
    reason = _fact(client, changed)["doubt_reason"]
    assert planted not in reason and len(reason) < 200


@pytest.mark.parametrize(
    "source",
    [
        {"type": "setting", "id": "api_token", "value": "zzz-input"},
        {"type": "setting", "id": "zzz-input", "value": 1},
        {"type": "setting", "id": "model_slots"},
    ],
)
def test_a_bad_setting_source_is_refused_without_echo(client, source):
    body = {"by": "Kim", "kind": "fact", "scope": "general", "text": "t", "source": source}
    res = client.post(f"{BASE}/facts", json=body)
    assert res.status_code == 422
    assert "zzz-input" not in res.text
    assert _facts(client) == []


@pytest.mark.parametrize(("days", "shown"), [(179, False), (181, True)])
def test_an_unchecked_source_shows_its_age(client, days, shown):
    fact_id = _remember(client, {"type": "chat"})
    checked = _remember(client, {"type": "story", "id": SID})
    confirmed = datetime.now(UTC) - timedelta(days=days, hours=1)
    with client.app.state.engine.begin() as conn:
        for fact in _facts(client):
            doc = {**fact["doc"], "confirmed_at": confirmed.isoformat()}
            conn.execute(
                update(memory_facts).where(memory_facts.c.id == fact["id"]).values(doc=doc)
            )
    _sweep(client)
    text = f"not confirmed since {confirmed.date().isoformat()}"
    hits = client.post(f"{BASE}/search", json={"phrasings": ["exports"]}).json()["hits"]
    said = {h["id"]: h["not_confirmed"] for h in hits if h["type"] == "fact"}
    assert said == {fact_id: text if shown else None, checked: None}
    assert _fact(client, fact_id)["not_confirmed"] == (text if shown else None)
    assert _fact(client, fact_id)["state"] == "current"
    pack = client.get(f"{BASE}/pack", params={"project": "pa"}).json()["pack"]
    assert pack.count(text) == (1 if shown else 0)


def test_one_item_per_project_and_one_for_general_facts(client):
    source = {"type": "story", "id": SID}
    _remember(client, source)
    _remember(client, source, project="pb")
    _remember(client, source, scope="general", project=None)
    _remember(client, {"type": "story", "id": SID}, scope="epic", project=None, epic=EID)
    _supersede(client)
    _sweep(client)
    titles = {i["project_id"]: i["title"][-1] for i in _items(client)}
    assert titles == {"pa": "2", "pb": "1", None: "1"}


def test_search_shows_why(client):
    fact_id = _remember(client, {"type": "story", "id": SID})
    _supersede(client)
    _sweep(client)
    [hit] = [
        h
        for h in client.post(f"{BASE}/search", json={"phrasings": ["exports"]}).json()["hits"]
        if h["type"] == "fact"
    ]
    assert hit["id"] == fact_id and "was superseded" in hit["doubt_reason"]


def _wait(check):
    deadline = time.monotonic() + 30
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.05)


def test_the_scheduler_sweeps_right_after_a_supersede(memory_pg):
    with TestClient(create_app(gateway=FakeGateway())) as c:
        _seed(c.app)
        fact_id = _remember(c, {"type": "story", "id": SID})
        _supersede(c)
        _wait(lambda: _fact(c, fact_id)["state"] == "doubtful")


def test_health_answers_while_a_sweep_is_blocked(memory_pg, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def blocked(engine, git):
        entered.set()
        release.wait(30)

    monkeypatch.setattr(memory_sources, "sweep", blocked)
    with TestClient(create_app(gateway=FakeGateway())) as c:
        try:
            assert entered.wait(30)
            assert c.get("/api/v1/health").status_code == 200
            assert not release.is_set()
        finally:
            release.set()


def test_a_rolled_back_change_raises_no_flag(client):
    memory_sources._changed.clear()
    with Session(client.app.state.engine) as db:
        db.get(Story, SID).status = StoryStatus.SUPERSEDED
        db.flush()
        db.rollback()
        db.commit()
    assert not memory_sources.pending()


@pytest.mark.parametrize(
    ("status", "merged", "state"),
    [("human_review", False, "doubtful"), ("done", False, "doubtful"), ("done", None, "current")],
)
def test_a_landing_is_doubted_when_its_story_is_taken_back(client, status, merged, state):
    """No route takes a landed story back, so the story's state is written directly."""
    with Session(client.app.state.engine) as db:
        story = db.get(Story, SID)
        story.status, story.merged = StoryStatus.DONE, True
        db.commit()
    fact_id = _landing(client, "Landed: Invoice list", story_id=SID)
    plain = _remember(client, {"type": "story", "id": SID})
    memory_sources._changed.clear()
    with Session(client.app.state.engine) as db:
        story = db.get(Story, SID)
        story.status, story.merged = status, merged
        db.commit()
    assert memory_sources.pending() is (state == "doubtful")
    _sweep(client)
    assert _fact(client, fact_id)["state"] == state
    assert _fact(client, plain)["state"] == "current"


@pytest.mark.parametrize(
    ("name", "value", "asked"),
    [
        ("status", "human_review", True),
        ("merged", False, True),
        ("status", StoryStatus.DONE, False),
    ],
)
def test_an_unread_overwrite_asks_for_a_sweep(client, name, value, asked):
    with Session(client.app.state.engine) as db:
        story = db.get(Story, SID)
        story.status, story.merged = StoryStatus.DONE, True
        db.commit()  # expires the story: the next write has no old value
        memory_sources._changed.clear()
        setattr(story, name, value)
        db.commit()
    assert memory_sources.pending() is asked


def test_a_new_story_that_is_not_done_asks_for_no_sweep(client):
    memory_sources._changed.clear()
    with Session(client.app.state.engine) as db:
        db.add(Story(title="New", project_id="pa", status="human_review", merged=False))
        db.commit()
    assert not memory_sources.pending()


def test_a_superseded_landing_is_not_also_reported_as_not_landed(client):
    fact_id = _landing(client, "Landed: Invoice list", story_id=SID)
    _supersede(client)
    _sweep(client)
    fact = next(f for f in _facts(client) if f["id"] == fact_id)
    assert fact["state"] == "doubtful"
    assert fact["doc"]["doubt_causes"] == [f"superseded:{SID}"]
    assert "is no longer landed" not in fact["doc"]["doubt_reason"]


def test_a_story_deleted_without_a_record_keeps_no_older_reason(client):
    with Session(client.app.state.engine) as db:
        db.add(
            DiscardRecord(
                story_id=SID,
                story_title="Invoice list",
                action="discard",
                reason="wrong approach",
                branch="b",
                commit="c",
            )
        )
        db.commit()
    assert client.delete(f"/api/v1/stories/{SID}").status_code == 204
    fact_id = _remember(client, {"type": "story", "id": SID})
    _sweep(client)
    reason = _fact(client, fact_id)["doubt_reason"]
    assert reason == f'Story {SID[:8]} "Invoice list" no longer exists.'


def test_a_failed_read_asks_for_another_sweep(client, monkeypatch):
    _remember(client, {"type": "story", "id": SID})

    def broken(*args):
        raise RuntimeError("database gone")

    monkeypatch.setattr(memory_sources, "_World", broken)
    memory_sources._changed.clear()
    with pytest.raises(RuntimeError):
        _sweep(client)
    assert memory_sources.pending()
    memory_sources._changed.clear()


def test_a_rule_confirmed_after_the_bulk_read_stays_without_a_note(client, monkeypatch):
    rule_id = _remember(client, {"type": "story", "id": SID}, kind="owner_rule")
    _supersede(client)
    _sweep(client)
    assert _fact(client, rule_id)["source_note"]
    real = memory_sources._mark

    def confirmed_first(engine, ident, causes):
        _confirm(client, ident)
        real(engine, ident, causes)

    monkeypatch.setattr(memory_sources, "_mark", confirmed_first)
    _sweep(client)
    rule = _fact(client, rule_id)
    assert (rule["state"], rule["source_note"]) == ("current", None)


def test_the_tools_show_why_a_fact_is_in_doubt():
    fact = {
        "id": "m-1",
        "state": "doubtful",
        "kind": "fact",
        "scope": "general",
        "text": "t",
        "source": {"type": "chat"},
        "trust": "human",
        "confirmed_at": "2026-01-01",
        "age_days": 200,
        "doubt_reason": "Story gone.",
        "source_note": "Epic deleted.",
        "not_confirmed": "not confirmed since 2026-01-01",
    }
    line = mcp_tools._fact_line(fact)
    for said in (
        "\n  doubtful: Story gone.",
        "\n  source changed: Epic deleted.",
        "\n  not confirmed since 2026-01-01",
    ):
        assert said in line
    item = {"kind": "doubtful_facts", "detail": "m-1 first\nm-2 second"}
    out = mcp_tools._render_my_work({"as": "Kim", "items": [item]})
    assert "\n    m-1 first\n    m-2 second" in out
