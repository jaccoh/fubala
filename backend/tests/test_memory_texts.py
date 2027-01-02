"""Search over stories, specs, notes and briefs, on Postgres."""

import itertools
import json
import threading
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import FakeGateway
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import Session
from test_memory import BASE, _landing, _post, _search, _state, _tool

from app import memory, memory_index
from app.main import create_app
from app.models import (
    Epic,
    EpicProject,
    Project,
    ProjectBriefVersion,
    Story,
    StoryNote,
    utcnow,
)


@pytest.fixture
def client(memory_pg):
    app = create_app(gateway=FakeGateway())
    with TestClient(app) as c:
        with Session(app.state.engine) as db:
            # Kim's facts are checked (current); captured ones stay candidates
            db.add(Project(id="pa", name="alpha", root="/tmp/pa", coordinator="Kim"))
            db.add(Epic(id="ep", title="epic"))
            db.add(EpicProject(epic_id="ep", project_id="pa"))
            db.commit()
        yield c


def _add(client, *rows):
    with Session(client.app.state.engine, expire_on_commit=False) as db:
        for row in rows:
            db.add(row)
            db.commit()


def _story(story_id, title, **fields):
    return Story(id=story_id, title=title, **{"status": "done", "project_id": "pa", **fields})


def _index(client):
    engine = client.app.state.engine
    while memory_index.index_batch(engine):
        pass
    memory_index.tidy(engine)


def _rows(client, sql):
    with client.app.state.engine.connect() as conn:
        return [tuple(row) for row in conn.execute(text(sql))]


def _background(client, description):
    """Old texts that make words common: rarity counts every text whatever the
    filters, and the returned filter keeps them out of the hits."""
    old = utcnow() - timedelta(days=9000)
    _add(
        client,
        *[_story(f"bg{n}", "Filler", description=description, updated_at=old) for n in range(40)],
    )
    _index(client)
    return {"since": "2020-01-01T00:00:00Z"}


def _found(client, phrasing, **filters):
    hits = _search(client, phrasing, **filters)["hits"]
    return [(h["type"], h["id"]) for h in hits]


def test_old_story_is_found_over_rest_and_mcp(client):
    _add(client, _story("s1", "Invoice export", description="Stream the rows"))
    _index(client)
    (hit,) = _search(client, "invoice export")["hits"]
    date = hit.pop("date")
    assert date.endswith("+00:00") and date[:4] == str(utcnow().year)
    assert hit == {
        "type": "story",
        "id": "s1",
        "story_id": "s1",
        "title": "Invoice export",
        "project": "alpha",
        "snippet": "Stream the rows",
        "status": "done",
    }
    out = _tool(client.app, "search_memory", {"phrasings": ["invoice"]})
    for part in ("- story s1 story s1 [done]", date, "project alpha", "Stream the rows"):
        assert part in out
    only_facts = _tool(client.app, "search_memory", {"phrasings": ["invoice"], "sources": "facts"})
    assert only_facts == "not known"


def test_every_source_type_and_coder_note(client):
    _add(
        client,
        _story("s1", "First", spec="walrus plan", coder_note="pelican remark"),
        _story("s2", "Second", spec=" "),
    )
    _add(client, StoryNote(story_id="s1", body="giraffe observed"))
    _add(client, ProjectBriefVersion(project_id="pa", version=1, body="ocelot goals"))
    _index(client)
    assert _found(client, "walrus") == [("spec", "s1")]
    assert _found(client, "pelican") == [("story", "s1")]
    ((kind, _),) = _found(client, "giraffe")
    assert kind == "note"
    (brief,) = _search(client, "ocelot")["hits"]
    assert (brief["type"], brief["id"], brief["title"]) == ("brief", "pa", "Brief v1: alpha")
    assert (brief["story_id"], brief["status"], brief["project"]) == (None, None, "alpha")
    assert _rows(client, "SELECT source_id FROM memory_texts WHERE source_type = 'spec'") == [
        ("s1",)
    ]
    # an emptied spec loses its row
    with Session(client.app.state.engine) as db:
        story = db.get(Story, "s1")
        story.spec, story.updated_at = "", utcnow()
        db.add(story)
        db.commit()
    _index(client)
    assert _found(client, "walrus") == []


def test_facts_first_sources_and_shared_limit(client):
    _add(client, _story("s1", "Lint the code"))
    _index(client)
    for n in range(12):
        assert _post(client, f"Lint rule number {n}", relation="addition").status_code == 201
    found = _found(client, "lint")
    assert [kind for kind, _ in found] == ["fact"] * 9 + ["story"]
    assert [kind for kind, _ in _found(client, "lint", limit=1)] == ["fact"]
    assert [kind for kind, _ in _found(client, "lint", limit=3)] == ["fact", "fact", "story"]
    assert _found(client, "lint", sources="texts") == [("story", "s1")]
    assert [k for k, _ in _found(client, "lint", sources="facts")] == ["fact"] * 10
    # scope and kinds exist only on facts
    for filters in ({"scope": "general"}, {"kinds": ["decision"]}):
        assert {k for k, _ in _found(client, "lint", **filters)} == {"fact"}
        body = {"phrasings": ["lint"], "sources": "texts", **filters}
        assert client.post(f"{BASE}/search", json=body).status_code == 422


def test_unused_fact_places_go_to_texts(client):
    _add(client, *[_story(f"s{n}", f"Lint part {n}") for n in range(12)])
    _index(client)
    assert _post(client, "Lint before merge").status_code == 201
    assert [k for k, _ in _found(client, "lint")] == ["fact"] + ["story"] * 9


def test_status_is_live(client):
    _add(client, _story("s1", "Old plan"))
    _index(client)
    _rows_before = _rows(client, "SELECT source_at FROM memory_texts")
    with client.app.state.engine.begin() as conn:
        conn.execute(text("UPDATE stories SET status = 'superseded'"))
    assert _search(client, "plan")["hits"][0]["status"] == "superseded"
    assert _rows(client, "SELECT source_at FROM memory_texts") == _rows_before


def test_title_ranks_above_body(client):
    _add(
        client,
        _story("s1", "Other", description="kangaroo kangaroo"),
        _story("s2", "Kangaroo"),
    )
    _add(client, StoryNote(story_id="s2", body="nothing here"))
    _index(client)
    # the note is not found by its story's title
    assert _found(client, "kangaroo") == [("story", "s2"), ("story", "s1")]


def test_only_the_current_brief(client):
    _add(client, ProjectBriefVersion(project_id="pa", version=1, body="heron"))
    _index(client)
    assert _found(client, "heron") == [("brief", "pa")]
    _add(client, ProjectBriefVersion(project_id="pa", version=2, body="badger"))
    _index(client)
    assert _found(client, "heron") == []
    assert _search(client, "badger")["hits"][0]["title"] == "Brief v2: alpha"


def test_deleted_story_disappears(client):
    _add(client, _story("s1", "Ferret", spec="ferret spec"))
    _add(client, StoryNote(story_id="s1", body="ferret note"))
    _index(client)
    assert len(_found(client, "ferret")) == 1
    with client.app.state.engine.begin() as conn:
        conn.execute(text("DELETE FROM story_notes"))
        conn.execute(text("DELETE FROM stories"))
    assert _found(client, "ferret") == []
    memory_index.tidy(client.app.state.engine)
    assert _rows(client, "SELECT * FROM memory_texts") == []


def test_filters_follow_a_deleted_epic(client):
    _add(client, _story("s1", "Otter", epic_id="ep"), _story("s2", "Otter", project_id=None))
    _add(client, ProjectBriefVersion(project_id="pa", version=1, body="otter"))
    _index(client)
    for scope, key in (("project", {"project": "alpha"}), ("epic", {"epic": "ep"})):
        res = _post(client, f"Otter {scope} fact", scope=scope, relation="addition", **key)
        assert res.status_code == 201
    everything = {("story", "s1"), ("story", "s2"), ("brief", "pa")}

    def texts(**filters):
        return set(_found(client, "otter", sources="texts", **filters))

    def facts(**filters):
        return len(_found(client, "otter", sources="facts", **filters))

    assert texts() == everything
    assert texts(project="alpha") == {("story", "s1"), ("brief", "pa")}
    assert texts(epic="ep") == {("story", "s1")}
    assert texts(since="2000-01-01T00:00:00") == everything
    assert texts(since="2999-01-01T00:00:00Z") == set()
    assert (facts(project="alpha"), facts(epic="ep"), facts(since="2999-01-01T00:00:00Z")) == (
        1,
        1,
        0,
    )
    assert client.delete("/api/v1/epics/ep").status_code == 204
    assert texts(epic="ep") == set()
    assert texts(project="alpha") == {("story", "s1"), ("brief", "pa")}
    _index(client)
    (row,) = _rows(client, "SELECT epic_id FROM memory_texts WHERE source_id = 's1'")
    assert row[0] not in (None, "ep")
    assert texts(epic=row[0]) == {("story", "s1")}


def test_secrets_never_appear_in_hits(client):
    # built at runtime so the repo hygiene scan stays green
    token = "gh" + "p_" + "a1" * 20
    # the first match sits so that the snippet would end inside the token
    edge = "newt " + "x " * 110 + token
    _add(
        client,
        _story("s1", f"newt {token}", description=edge),
        _story("s2", token, spec=f"newt {token}"),
        _story("s3", token),
    )
    _add(client, StoryNote(story_id="s3", body=f"newt {token}"))
    _add(client, ProjectBriefVersion(project_id="pa", version=1, body=edge))
    _index(client)
    res = client.post(f"{BASE}/search", json={"phrasings": ["newt"]})
    assert len(res.json()["hits"]) == 4
    assert token[:8] not in res.text
    assert _rows(client, "SELECT title FROM memory_texts WHERE title LIKE '%a1a1%'") == []


def test_restart_during_the_first_fill(memory_pg, monkeypatch):
    monkeypatch.setattr(memory_index, "BATCH", 2)
    app = create_app(gateway=FakeGateway())
    count = "SELECT source_type, count(*) FROM memory_texts GROUP BY 1 ORDER BY 1"
    with TestClient(app) as c:
        # seed in one transaction while the scheduler may already be indexing
        with Session(app.state.engine) as db:
            db.add_all([Story(id=f"s{n}", title=f"Story {n}") for n in range(20)])
            db.flush()
            db.add_all([StoryNote(story_id=f"s{n}", body="note") for n in range(20)])
            db.commit()
        c.patch("/api/v1/settings", json={"story_poll_interval": 0.05})
        app.state.story_runner._memory_due["memory"] = 0.0
        _wait(lambda: _rows(c, count))
    other = create_app(gateway=FakeGateway())
    with TestClient(other) as c:
        _wait(lambda: _rows(c, count) == [("note", 20), ("story", 20)])


def _wait(done):
    deadline = time.monotonic() + 60
    while not done():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def test_health_answers_while_a_batch_is_blocked(client, monkeypatch):
    entered = threading.Event()
    real = memory_index.index_batch

    def batch(engine):
        entered.set()
        return real(engine)

    monkeypatch.setattr(memory_index, "index_batch", batch)
    client.patch("/api/v1/settings", json={"story_poll_interval": 0.05})
    engine = client.app.state.engine
    with engine.connect() as conn:
        conn.execute(text("LOCK TABLE memory_texts IN ACCESS EXCLUSIVE MODE"))
        client.app.state.story_runner._memory_due["memory"] = 0.0
        assert entered.wait(30)
        started = time.monotonic()
        assert client.get("/api/v1/health").status_code == 200
        assert time.monotonic() - started < 5
        assert not client.app.state.story_runner._sweeps_inflight["memory"][0].done()
        conn.rollback()


def _candidate(client, event_key, fact_text, kind="fact", story_id="elsewhere"):
    fact = {
        "scope": "general",
        "project_id": None,
        "epic_id": None,
        "kind": kind,
        "doc": {"text": fact_text, "why": None, "source": {"type": "story", "id": story_id}},
    }
    with client.app.state.engine.begin() as conn:
        assert memory.capture(conn, event_key, "test", fact=fact)


FOUR_WORDS = "walrus pelican giraffe ocelot"


@pytest.mark.parametrize(
    "phrasings",
    [[f"{FOUR_WORDS} device"], [f"apparaat start {FOUR_WORDS}", "why does the device not start"]],
    ids=["one", "dutch and english"],
)
def test_more_words_beat_candidates_with_one_common_word(client, phrasings):
    _add(client, _story("s1", "Zoo", description=FOUR_WORDS))
    recent = _background(client, "device apparaat start")
    for n in range(6):
        _candidate(client, f"e{n}", f"device start {n}")
    hits = _search(client, *phrasings, **recent)["hits"]
    assert [h["type"] for h in hits] == ["story"] + ["fact"] * 6
    assert {h["label"] for h in hits[1:]} == {"not yet checked"}


def test_body_coverage_beats_one_title_word(client):
    _add(client, _story("s1", "Walrus"), _story("s2", "Zoo", description=FOUR_WORDS))
    _index(client)
    assert _found(client, FOUR_WORDS) == [("story", "s2"), ("story", "s1")]


def test_relevance_leads_and_replaced_and_retired_facts_are_last(client):
    _add(client, _story("s1", "Zoo", description=FOUR_WORDS))
    recent = _background(client, "walrus pelican giraffe")
    _candidate(client, "e1", "walrus pelican giraffe")

    def post(fact_text, **fields):
        res = _post(client, fact_text, **{"relation": "addition", **fields})
        assert res.status_code == 201, res.text
        return res.json()["id"]

    old = post(f"{FOUR_WORDS} before")
    new = post("walrus after", relation=f"replaces:{old}")
    retired = post(f"{FOUR_WORDS} gone")
    doubtful = post("walrus unsure")
    assert _state(client, retired, "retire").status_code == 200
    assert _state(client, doubtful, "doubt").status_code == 200
    found = [key for _, key in _found(client, FOUR_WORDS, **recent)]
    candidate = found[1]
    assert (found[0], found[2:4]) == ("s1", [new, doubtful])
    assert candidate not in (old, retired)
    assert set(found[4:]) == {old, retired}
    # they only fill places left over
    assert [key for _, key in _found(client, FOUR_WORDS, limit=4, **recent)] == found[:4]


def _accepted(client, fact_text):
    res = _post(client, fact_text, relation="addition")
    assert res.status_code == 201, res.text
    return res.json()["id"]


def test_accepted_facts_with_one_common_word_do_not_lead(client):
    _add(client, _story("s1", "Zoo", description=FOUR_WORDS))
    _index(client)
    _candidate(client, "e1", f"{FOUR_WORDS} enclosure")
    for n in range(60):
        _accepted(client, f"walrus remark {n}")
    for limit in (10, 40):
        first, second = _search(client, FOUR_WORDS, limit=limit)["hits"][:2]
        assert {first["type"], second["type"]} == {"story", "fact"}
        (candidate,) = [hit for hit in (first, second) if hit["type"] == "fact"]
        assert candidate["label"] == "not yet checked"


def test_accepted_comes_first_between_equal_matched_words(client):
    _add(client, _story("s1", "Walrus pelican"))
    _index(client)
    _candidate(client, "e1", "a note that mentions the walrus and the pelican")
    ((first, key), (second, fact_id)) = _found(client, "walrus pelican")
    assert (first, key, second) == ("story", "s1", "fact")
    assert _state(client, fact_id, "accept").status_code == 200
    assert _found(client, "walrus pelican") == [("fact", fact_id), ("story", "s1")]


def test_accepting_unrelated_facts_keeps_the_right_answer_in_place(client):
    _add(client, _story("s1", "Zoo", description="walrus pelican"))
    recent = _background(client, "walrus")
    for n in range(3):
        _accepted(client, f"walrus remark {n}")

    def place():
        found = _found(client, "walrus pelican giraffe", limit=40, **recent)
        return found.index(("story", "s1"))

    before = place()
    for n in range(3, 23):
        _accepted(client, f"walrus remark {n}")
    assert place() == before == 0


def test_checked_facts_take_at_most_half_when_texts_match(client):
    _add(client, *[_story(f"s{n}", f"Walrus {n}") for n in range(6)])
    _index(client)
    for n in range(8):
        _accepted(client, f"walrus pelican remark {n}")
    for limit, facts in ((10, 5), (9, 5)):
        found = [kind for kind, _ in _found(client, "walrus pelican", limit=limit)]
        assert found == ["fact"] * facts + ["story"] * (limit - facts)


RANKING = Path(__file__).resolve().parent / "fixtures" / "memory_ranking.json"
OLD_FIRST = 9


def test_synthetic_ranking_set(client, monkeypatch):
    # equal ts_rank falls back to the id: number the facts in the order of creation
    numbers = itertools.count()
    ids = SimpleNamespace(token_hex=lambda _: f"{next(numbers):012x}")
    monkeypatch.setattr(memory, "secrets", ids)
    data = json.loads(RANKING.read_text(encoding="utf-8"))
    questions = data["questions"]
    assert len(questions) >= 12 and len(data["facts"]) >= 30
    # the unrelated facts come first, so they win every full tie between facts
    for fact_text in data["facts"]:
        _accepted(client, fact_text)
    right = []
    for n, question in enumerate(questions):
        if question["as"] == "story":
            _add(client, _story(f"s{n}", question["title"], description=question["text"]))
            right.append(f"s{n}")
        elif question["as"] == "candidate":
            _candidate(client, f"q{n}", question["text"])
            right.append(f"m-{next(numbers) - 1:012x}")
        else:
            right.append(_accepted(client, question["text"]))
    # long texts that quote many question words, and stories with several notes
    _add(client, ProjectBriefVersion(project_id="pa", version=1, body="\n".join(data["brief"])))
    for n, review in enumerate(data["reviews"]):
        _add(client, _story(f"r{n}", review["title"], spec="\n".join(review["text"])))
    for notes in data["notes"]:
        story_id = f"s{notes['question']}"
        _add(client, *[StoryNote(story_id=story_id, body=body) for body in notes["bodies"]])
    _index(client)
    places = []
    for question, key in zip(questions, right, strict=True):
        hits = _search(client, question["nl"], question["en"], limit=40)["hits"]
        # a note or spec of the right story is the right answer too
        found = [hit.get("story_id") or hit["id"] for hit in hits]
        places.append(found.index(key) + 1 if key in found else None)
    first = sum(place == 1 for place in places)
    first_five = sum(place is not None and place <= 5 for place in places)
    print(f"memory ranking: first {first}, first five {first_five}, places {places}")
    # OLD_FIRST: what "most matched words first" reaches on this set
    assert first >= OLD_FIRST and first_five == len(questions), places


def test_landed_candidate_gives_way_to_its_story(client):
    _add(
        client,
        _story("s1", "Export the invoices"),
        _story("s2", "Other", spec="export the invoices"),
        _story("s3", "Third"),
    )
    _add(client, StoryNote(story_id="s3", body="export the invoices"))
    _index(client)
    for story_id in ("s1", "s2", "s3"):
        _candidate(client, story_id, "Landed: Export the invoices", story_id=story_id)
    _candidate(client, "d", "Export declined", kind="decision", story_id="s1")
    ((kind, key), *others) = _found(client, "export invoices")
    assert (kind, key) == ("story", "s1")
    assert sorted(kind for kind, _ in others) == ["note", "spec"]
    # the story keeps its own place, below a better text
    _add(client, _story("s4", "Export the invoices ledger"))
    _index(client)
    assert _found(client, "export invoices ledger")[:2] == [("story", "s4"), ("story", "s1")]


@pytest.mark.parametrize("kind", ["lesson", "owner_rule"])
def test_lesson_and_owner_rule_candidates_stay(client, kind):
    _add(client, _story("s1", "Export the invoices"), _story("s2", "Other"))
    _add(client, StoryNote(story_id="s2", body="export the invoices"))
    _index(client)
    _candidate(client, "e1", "Export the invoices in batches", kind=kind, story_id="s1")
    found = _search(client, "export invoices")["hits"]
    assert sorted(h["type"] for h in found) == ["fact", "note", "story"]
    assert [h["label"] for h in found if h["type"] == "fact"] == ["not yet checked"]


def test_freed_places_are_filled_within_the_limit(client):
    # the words are in the title of s1, so its text scores above its landing
    _add(client, _story("s1", FOUR_WORDS), _story("s2", "Walrus"))
    _index(client)
    _candidate(client, "a", f"Landed: {FOUR_WORDS}", story_id="s1")
    _candidate(client, "b", "walrus pelican giraffe", story_id="s2")
    # s2 is outside the answer, so its candidate stays
    ((first, key), (second, _)) = _found(client, FOUR_WORDS, limit=2)
    assert (first, key, second) == ("story", "s1", "fact")
    # the freed place brings in s2, which then replaces its candidate too
    assert _found(client, FOUR_WORDS, limit=3) == [("story", "s1"), ("story", "s2")]


def test_search_stays_fast_over_a_large_memory(client, monkeypatch):
    """27,000 texts, two phrasings of eight words: the minimum of 5 runs is at
    most 1.5 s. This is the limit of the lead."""
    # the scheduler would delete the synthetic notes, which have no source row
    monkeypatch.setattr(memory_index, "index_batch", lambda engine: 0)
    monkeypatch.setattr(memory_index, "tidy", lambda engine: None)
    _add(client, *[_story(f"s{n}", f"Story {n}") for n in range(300)])
    with client.app.state.engine.begin() as conn:
        # 300 words per row out of 5000; "device" in two of three rows
        conn.execute(
            text("""
INSERT INTO memory_texts (source_type, source_id, story_id, project_id, title, source_at, tsv)
SELECT 'note', CAST(n AS text), 's' || (n % 300), 'pa',
       'Story w' || (n % 5000) || ' about w' || (n * 3 % 5000)
           || CASE WHEN n % 17 = 0 THEN ' device limit apparaat' ELSE '' END, now(),
       to_tsvector('english', body) || to_tsvector('dutch', body)
FROM (SELECT n, (SELECT string_agg('w' || ((n * 7 + i * 13) % 5000), ' ')
                 FROM generate_series(1, 300) i)
             || CASE WHEN n % 3 > 0 THEN ' device' ELSE '' END
             || CASE WHEN n % 11 = 0 THEN ' limit value sensor' ELSE '' END
             || CASE WHEN n % 13 = 0 THEN ' apparaat grenswaarde meting' ELSE '' END AS body
      FROM generate_series(1, 27000) n) rows
""")
        )
        conn.execute(
            text("""
INSERT INTO memory_facts (id, scope, kind, state, doc, created_at, updated_at)
SELECT 'm-' || n, 'general', 'fact',
       CASE WHEN n % 100 = 0 THEN 'current' ELSE 'candidate' END,
       jsonb_build_object(
           'text', 'device w' || (n % 5000) || ' limit w' || (n * 3 % 5000),
           'why', NULL, 'trust', 'pipeline', 'confirmed_at', '2026-01-01T00:00:00+00:00',
           'source', jsonb_build_object('type', 'story', 'id', 's' || (n % 300))),
       now(), now()
FROM generate_series(1, 1500) n
""")
        )
        conn.execute(text("ANALYZE memory_texts"))
        conn.execute(text("ANALYZE memory_facts"))
    assert _rows(client, "SELECT min(pg_column_size(tsv)) > 2048 FROM memory_texts") == [(True,)]
    phrasings = (
        "waarom start het apparaat niet bij deze grenswaarde",
        "why does the device not start at limit",
    )
    times = []
    for _ in range(5):
        started = time.monotonic()
        hits = _search(client, *phrasings)["hits"]
        times.append(time.monotonic() - started)
    print(f"memory search times: {times}")
    assert len(hits) == 10
    assert min(times) <= 1.5, times
    assert memory.STATEMENT_TIMEOUT_MS == 2000


def test_a_landed_story_appears_once_with_the_higher_hit(client):
    _add(client, _story("s1", "Zoo", description="walrus"), _story("s2", "Other"))
    _add(client, StoryNote(story_id="s1", body="walrus"))
    _index(client)
    # the fact matches more words than the story's texts
    _landing(client, "Landed: walrus pelican", story_id="s1", day=1, state="doubtful")
    newest = _landing(client, "Landed: walrus", story_id="s1", day=2)
    assert _found(client, "walrus pelican", limit=5) == [("fact", newest)]
    # the story matches more words than the fact: the text is kept, with the state
    _add(client, _story("s3", "Ferry", description="ferry harbour tide"))
    _index(client)
    fact_id = _landing(client, "Landed: ferry", story_id="s3")
    assert _state(client, fact_id, "doubt").status_code == 200
    (hit,) = _search(client, "ferry harbour tide", limit=5)["hits"]
    assert (hit["type"], hit["id"], hit["fact_id"]) == ("story", "s3", fact_id)
    assert (hit["fact_state"], hit["doubt_reason"]) == ("doubtful", "because")
    out = _tool(client.app, "search_memory", {"phrasings": ["ferry harbour tide"]})
    assert f"(fact {fact_id} [doubtful])" in out and "doubtful: because" in out


def test_a_retired_landing_comes_after_a_live_fact(client):
    res = _post(client, "walrus decision")
    assert res.status_code == 201, res.text
    retired = _landing(client, "Landed: walrus pelican", story_id="gone", state="retired")
    found = _found(client, "walrus pelican", sources="facts")
    assert found == [("fact", res.json()["id"]), ("fact", retired)]


def test_a_retired_landing_marks_its_storys_text_and_gives_way_to_a_current_one(client):
    _add(client, _story("s1", "Ferry", description="ferry harbour tide"))
    _index(client)
    retired = _landing(client, "Landed: ferry", story_id="s1", day=2, state="retired")
    (hit,) = _search(client, "ferry harbour tide")["hits"]
    assert (hit["type"], hit["id"], hit["fact_id"]) == ("story", "s1", retired)
    assert hit["fact_state"] == "retired"
    # older than the retired one: the state decides, not the date
    current = _landing(client, "Landed: ferry", story_id="s1", day=1)
    (hit,) = _search(client, "ferry harbour tide")["hits"]
    assert (hit["type"], hit["fact_id"], hit["fact_state"]) == ("story", current, "current")


@pytest.mark.parametrize("higher", ["fact", "text"])
def test_checked_facts_do_not_push_a_landed_story_out(client, higher):
    for topic in ("harbour", "invoice", "kettle", "lantern", "meadow", "quartz"):
        res = _post(client, f"walrus pelican {topic} {topic}s only")
        assert res.status_code == 201, res.text
    weak, strong = "walrus", "walrus pelican " * 5
    # a text beats a fact that is its own title only with the words in its title
    title = "Zoo" if higher == "fact" else "walrus pelican"
    _add(client, _story("s1", title, description=weak if higher == "fact" else strong))
    _index(client)
    fact_id = _landing(client, f"Landed: {strong if higher == 'fact' else weak}", story_id="s1")
    found = _found(client, "walrus pelican", limit=5)
    story = ("fact", fact_id) if higher == "fact" else ("story", "s1")
    assert len(found) == 5 and story in found
    assert len({("fact", fact_id), ("story", "s1")} & set(found)) == 1


def test_a_landing_does_not_take_a_checked_facts_place(client):
    res = _post(client, "walrus pelican decision")
    assert res.status_code == 201, res.text
    for n in range(3):
        _landing(client, "Landed: walrus pelican", story_id=f"gone{n}")
    found = _found(client, "walrus pelican", limit=2, sources="facts")
    assert found[0] == ("fact", res.json()["id"])


def test_a_landing_with_more_matched_words_leads_a_decision(client):
    res = _post(client, "walrus decision")
    assert res.status_code == 201, res.text
    landing = _landing(client, "Landed: walrus pelican", story_id="gone")
    found = _found(client, "walrus pelican", sources="facts")
    assert found == [("fact", landing), ("fact", res.json()["id"])]


def test_long_text_with_common_words_ranks_below_a_rare_title_word(client):
    filler = " ".join(f"filler{n}" for n in range(1500))
    _add(client, _story("long", "Design", description=f"ems battery car charging {filler}"))
    _add(client, *[_story(f"c{n}", "Other", description="ems battery car") for n in range(8)])
    _add(client, _story("short", "Wallbox stalls", description="It stops"))
    _index(client)
    found = [key for _, key in _found(client, "ems battery car charging wallbox", limit=20)]
    assert found.index("short") < found.index("long")


def test_one_story_takes_one_place_with_its_best_row(client):
    _add(client, _story("s1", "Zoo", description="walrus", spec="walrus pelican"))
    for body in ("walrus", "walrus pelican giraffe", "pelican"):
        _add(client, StoryNote(story_id="s1", body=body))
    _index(client)
    (hit,) = _search(client, "walrus pelican giraffe")["hits"]
    best_row = ("note", "s1", "walrus pelican giraffe")
    assert (hit["type"], hit["story_id"], hit["snippet"]) == best_row


def test_many_notes_of_one_story_push_no_other_story_out(client):
    _add(client, _story("s1", "Zoo"), _story("s2", "Other", description="walrus"))
    _add(client, *[StoryNote(story_id="s1", body="walrus pelican") for _ in range(210)])
    _index(client)
    assert [h["story_id"] for h in _search(client, "walrus pelican")["hits"]] == ["s1", "s2"]


@pytest.mark.parametrize("state", ["current", "doubtful", "landing"])
def test_only_a_checked_current_fact_gets_a_factor(client, state):
    # the short story scores a few percent above the longer fact: 1.1 turns that around
    _add(client, _story("s1", "Walrus pelican"))
    _index(client)
    fact_text = "walrus pelican seen near the old pond early this cold morning"
    if state == "landing":
        fact_id = _landing(client, fact_text, story_id="gone")
    else:
        fact_id = _accepted(client, fact_text)
        if state == "doubtful":
            assert _state(client, fact_id, "doubt").status_code == 200
    found = [key for _, key in _found(client, "walrus pelican")]
    assert found == ([fact_id, "s1"] if state == "current" else ["s1", fact_id])


def test_a_fact_of_at_most_40_words_has_its_text_as_title(client):
    def fact(words, by):
        filler = " ".join(f"{by}{n}" for n in range(words - 1))
        res = _post(client, f"walrus {filler}", by=by, relation="addition")
        assert res.status_code == 201, res.text
        return res.json()["id"]

    # current, so it would lead if both or neither had a title
    long = fact(41, "Kim")
    short = fact(40, "agent")
    assert [key for _, key in _found(client, "walrus")] == [short, long]
