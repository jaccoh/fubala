"""tools/memory_quality.py: against a mock, and against a real memory on Postgres."""

import importlib.util
import json
import re
from pathlib import Path

import httpx
import pytest
from conftest import FakeGateway
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlmodel import Session

from app import memory_index
from app.main import create_app
from app.memory_models import memory_metadata
from app.models import Project, Story

_spec = importlib.util.spec_from_file_location(
    "memory_quality", Path(__file__).resolve().parent.parent / "tools" / "memory_quality.py"
)
memory_quality = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(memory_quality)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "memory_questions.json"
STORY = "0a1b2c3d4e5f"


def _question(**fields):
    return {
        "nl": "vraag",
        "en": "question",
        "project": "demo",
        "stories": [STORY[:8]],
        "facts": [],
        **fields,
    }


def _file(tmp_path, questions):
    path = tmp_path / "questions.json"
    path.write_text(json.dumps(questions), encoding="utf-8")
    return str(path)


def _fact(fact_id, source_id=None):
    return {"type": "fact", "id": fact_id, "source": {"type": "chat", "id": source_id}}


def _text(story_id):
    return {"type": "story", "id": story_id, "story_id": story_id}


def _run(tmp_path, questions, *args, pack="", hits=(), status=(200, 200), seen=None):
    def handler(request):
        if seen is not None:
            seen.append(request)
        if request.url.path.endswith("/pack"):
            return httpx.Response(status[0], json={"pack": pack, "tokens": 77, "budget": 8000})
        return httpx.Response(status[1], json={"hits": list(hits)})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        argv = [_file(tmp_path, questions), "--url", "http://fubala/", *args]
        return memory_quality.main(argv, client=client)


def test_only_full_pack_lines_count(tmp_path, capsys):
    short = "- m-aaa Deploys happen on Tuesday"
    full = "- m-bbb Text (source: x) (source: chat c-1; confirmed 3d ago)"
    by_story = f"- m-ccc Text (source: story {STORY}, 2026-12-01; confirmed 0d ago)"
    rule = '- m-ddd Rule (source: chat, 2026-12-01; confirmed 1d ago) Quote: "yes"'
    pack = "\n".join([short, full, by_story, rule])
    assert memory_quality.full_lines(pack) == [("m-bbb", "c-1"), ("m-ccc", STORY), ("m-ddd", None)]
    questions = [
        _question(stories=[], facts=["m-aaa"]),
        _question(stories=[], facts=["m-bbb"]),
        _question(),
    ]
    assert _run(tmp_path, questions, pack=pack) == 0
    out = capsys.readouterr().out
    assert out.startswith("2 of 3 found\n1: not in pack, search not found, ")
    assert "\n2: in pack, " in out and "\n3: in pack, " in out
    assert "Pack tokens: demo 77" in out
    assert out.endswith("Missed:\n- 1: vraag\n")


@pytest.mark.parametrize(
    "right, found, matches",
    [
        (STORY, STORY, True),
        (STORY[:8], STORY, True),
        (STORY, STORY[:8], True),
        (STORY, STORY[:7], False),
        (STORY[:8], "f" + STORY, False),
    ],
)
def test_story_prefix_matching(tmp_path, capsys, right, found, matches):
    for hit in (_text(found), _fact("m-x", found)):
        assert _run(tmp_path, [_question(stories=[right])], hits=[hit]) == 0
        assert capsys.readouterr().out.startswith(f"{int(matches)} of 1 found")


def test_ranks_and_texts_alone(tmp_path, capsys):
    hits = [_fact(f"m-{n}") for n in range(6)] + [_text("other-story"), _text(STORY)]
    questions = [_question(), _question(stories=[], facts=["m-0"])]
    assert _run(tmp_path, questions, hits=hits) == 0
    out = capsys.readouterr().out
    assert out.startswith("1 of 2 found\n1: not in pack, search rank 8, ")
    assert "Search only: first 1: 1, first 5: 1, first 20: 2\n" in out
    assert "Texts alone: 1 of 2 in the first five; first 1: 0, first 5: 1, first 20: 1\n" in out


def test_min_header_and_calls(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("FUBALA_API_TOKEN", "tok-123")
    seen = []
    assert _run(tmp_path, [_question()], "--min", "1", seen=seen) == 1
    assert _run(tmp_path, [_question()], "--min", "1", hits=[_text(STORY)]) == 0
    assert "Missed: none" in capsys.readouterr().out
    pack, search = seen
    assert dict(pack.url.params) == {"project": "demo", "role": "coordinator"}
    assert json.loads(search.content) == {"phrasings": ["vraag", "question"], "limit": 40}
    for request in seen:
        assert request.headers["X-Fubala-Uncounted"] == "1"
        assert request.headers["Authorization"] == "Bearer tok-123"


def test_no_token_sends_no_authorization(tmp_path, monkeypatch):
    monkeypatch.delenv("FUBALA_API_TOKEN", raising=False)
    seen = []
    assert _run(tmp_path, [_question()], seen=seen) == 0
    assert all("Authorization" not in request.headers for request in seen)


def test_search_503_counts_as_not_found(tmp_path, capsys):
    assert _run(tmp_path, [_question()], "--min", "1", status=(200, 503)) == 1
    out = capsys.readouterr().out
    assert out.startswith("0 of 1 found\n1: not in pack, search error 503, ")


@pytest.mark.parametrize(
    "status, pack, message",
    [
        ((500, 200), "", "question 1: pack failed with status 500"),
        ((503, 200), "", "question 1: pack failed with status 503"),
        ((200, 401), "", "question 1: search failed with status 401"),
        ((422, 200), "", "question 1: pack failed with status 422"),
    ],
)
def test_failed_call_and_unknown_project(tmp_path, capsys, status, pack, message):
    assert _run(tmp_path, [_question()], status=status, pack=pack) == 2
    captured = capsys.readouterr()
    assert message in captured.err and captured.out == ""


def test_connection_error_does_not_print_the_token(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("FUBALA_API_TOKEN", "tok-123")

    def handler(request):
        raise httpx.ConnectError(request.headers["Authorization"])

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        argv = [_file(tmp_path, [_question()]), "--url", "http://fubala"]
        assert memory_quality.main(argv, client=client) == 2
    captured = capsys.readouterr()
    assert captured.err == "question 1: pack failed: ConnectError\n"
    assert "tok-123" not in captured.out


@pytest.mark.parametrize(
    "questions",
    [
        [],
        {},
        ["text"],
        [_question(nl=" ")],
        [_question(project="")],
        [_question(en="x" * 201)],
        [_question(facts="m-1")],
        [_question(stories=[1])],
        [_question(stories=[], facts=[])],
        [_question(stories=["1234567"])],
        [_question(), _question(en="")],
    ],
)
def test_bad_file_makes_no_call(tmp_path, capsys, questions):
    seen = []
    assert _run(tmp_path, questions, seen=seen) == 2
    assert seen == [] and capsys.readouterr().err.startswith("bad file")


def test_fixture_has_three_valid_questions():
    assert len(memory_quality.load_questions(str(FIXTURE))) == 3


@pytest.fixture
def client(memory_pg, monkeypatch):
    monkeypatch.delenv("FUBALA_API_TOKEN", raising=False)
    app = create_app(gateway=FakeGateway())
    with TestClient(app) as c:
        with Session(app.state.engine) as db:
            db.add(Project(id="pa", name="webshop", root="/tmp/pa", coordinator="Kim"))
            db.add(Project(id="pb", name="beta", root="/tmp/pb", coordinator="Noor"))
            db.commit()
        yield c


def _remember(client, project, by, text, **source):
    body = {
        "by": by,
        "kind": "fact",
        "scope": "project",
        "project": project,
        "text": text,
        "source": {"type": "chat", **source},
        "relation": "addition",
    }
    res = client.post("/api/v1/memory/facts", json=body)
    assert res.status_code == 201, res.text
    return res.json()["id"]


def _index(client):
    engine = client.app.state.engine
    while memory_index.index_batch(engine):
        pass
    memory_index.tidy(engine)


def _tables(client):
    with client.app.state.engine.connect() as conn:
        return {
            table.name: conn.execute(select(table).order_by(*table.primary_key)).all()
            for table in memory_metadata.sorted_tables
        }


def test_on_postgres_empty_then_seeded(client, tmp_path, capsys):
    def run(path):
        _index(client)
        before = _tables(client)
        code = memory_quality.main([path, "--url", "http://testserver", "--min", "1"], client)
        assert _tables(client) == before
        return code, capsys.readouterr().out, before

    code, out, _ = run(str(FIXTURE))
    assert code == 1
    assert out.startswith("0 of 3 found\n")
    assert out.count("not in pack, search not found") == 3

    fact_id = _remember(client, "webshop", "Kim", "We deploy the webshop on Tuesday", id="c-42")
    for n in range(6):
        _remember(client, "beta", "Noor", f"Checkout button layout number {n}")
    with Session(client.app.state.engine) as db:
        for story_id, title in (
            ("5f3a9c1e2b7d", "Export invoices"),
            ("b81d40c7aa90", "Checkout button colour"),
        ):
            db.add(Story(id=story_id, title=title, status="done", project_id="pa"))
        db.commit()
    questions = json.loads(FIXTURE.read_text(encoding="utf-8"))
    questions[0]["facts"] = [fact_id]

    code, out, tables = run(_file(tmp_path, questions))
    assert code == 0
    assert tables["memory_facts"] and tables["memory_log"] and tables["memory_texts"]
    lines = out.splitlines()
    assert lines[0] == "3 of 3 found"
    assert lines[1].startswith("1: in pack, search rank 1, ")
    assert lines[2].startswith("2: not in pack, search rank 1, ")
    assert lines[3].startswith("3: not in pack, search rank 1, ")
    assert lines[4] == "Search only: first 1: 3, first 5: 3, first 20: 3"
    assert lines[5].startswith("Texts alone: 2 of 3 in the first five; first 1: 2, ")
    assert lines[-1] == "Missed: none"

    pack = client.get("/api/v1/memory/pack", params={"project": "webshop"}).json()["pack"]
    assert memory_quality.full_lines(pack) == [(fact_id, "c-42")]


def test_on_postgres_unknown_project(client, tmp_path, capsys):
    path = _file(tmp_path, [_question(project="zz-unknown")])
    assert memory_quality.main([path, "--url", "http://testserver"], client) == 2
    captured = capsys.readouterr()
    assert captured.err == "question 1: pack failed with status 422\n" and captured.out == ""


def _phrasings_file(tmp_path, content):
    path = tmp_path / "phrasings.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    return str(path)


def _compare(tmp_path, *args, new_status=200, seen=None, more_hits=()):
    """Question 1 is found only by the new phrasings, 2 only by the old ones and
    3 only in the pack."""
    questions = [
        _question(nl="een", stories=[], facts=["m-one"]),
        _question(nl="twee", stories=[], facts=["m-two"]),
        _question(nl="drie", stories=[], facts=["m-three"]),
    ]
    phrasings = [["new one", "extra one"], ["new two"], ["new three"]]
    hits = {"new one": "m-one", "twee": "m-two", **dict(more_hits)}

    def handler(request):
        if seen is not None:
            seen.append(request)
        if request.url.path.endswith("/pack"):
            pack = "- m-three Text (source: chat c-1; confirmed 1d ago)"
            return httpx.Response(200, json={"pack": pack, "tokens": 77})
        sent = json.loads(request.content)["phrasings"]
        status = new_status if sent[0].startswith("new ") else 200
        found = [_fact(hits[p]) for p in sent if p in hits]
        return httpx.Response(status, json={"hits": found})

    argv = [_file(tmp_path, questions), "--url", "http://fubala", *args]
    if "--phrasings" in argv:
        argv.insert(argv.index("--phrasings") + 1, _phrasings_file(tmp_path, phrasings))
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return memory_quality.main(argv, client=client)


def _untimed(text):
    return re.sub(r"\d+ ms", "N ms", text)


def test_phrasings_report_gained_and_lost(tmp_path, capsys):
    old_calls, seen = [], []
    assert _compare(tmp_path, seen=old_calls) == 0
    old = _untimed(capsys.readouterr().out)
    assert _compare(tmp_path, "--phrasings", seen=seen) == 0
    out = _untimed(capsys.readouterr().out)
    assert old.startswith("2 of 3 found\n") and out.startswith(old)
    assert out[len(old) :].splitlines() == [
        "New phrasings: 2 of 3 found",
        "1: new search rank 1, N ms",
        "2: new search not found, N ms",
        "3: new search not found, N ms",
        "Gained: 1",
        "Lost: 2",
    ]
    assert len(seen) == len(old_calls) + 3
    assert [(r.url, r.content) for r in seen[:6]] == [(r.url, r.content) for r in old_calls]
    assert [json.loads(r.content) for r in seen[6:]] == [
        {"phrasings": ["new one", "extra one"], "limit": 40},
        {"phrasings": ["new two"], "limit": 40},
        {"phrasings": ["new three"], "limit": 40},
    ]
    assert all(r.headers["X-Fubala-Uncounted"] == "1" for r in seen)


def test_phrasings_min_uses_the_new_score(tmp_path):
    # old 2 of 3; new 3 of 3 with the second hit, and 1 of 3 when the new searches answer 503
    better = {"new two": "m-two"}
    assert _compare(tmp_path, "--min", "3", more_hits=better) == 1
    assert _compare(tmp_path, "--min", "3", "--phrasings", more_hits=better) == 0
    assert _compare(tmp_path, "--min", "2", new_status=503) == 0
    assert _compare(tmp_path, "--min", "2", "--phrasings", new_status=503) == 1


def test_phrasings_503_counts_as_not_found(tmp_path, capsys):
    assert _compare(tmp_path, "--phrasings", new_status=503) == 0
    out = _untimed(capsys.readouterr().out)
    assert "New phrasings: 1 of 3 found\n1: new search error 503, N ms\n" in out
    assert out.endswith("Gained: none\nLost: 2\n")


def test_phrasings_failed_search_prints_no_report(tmp_path, capsys):
    assert _compare(tmp_path, "--phrasings", new_status=500) == 2
    captured = capsys.readouterr()
    assert captured.err == "question 1: search failed with status 500\n"
    assert captured.out == ""


@pytest.mark.parametrize(
    "content, message",
    [
        ("secret not json", "JSONDecodeError"),
        ({"secret": 1}, "one entry per question"),
        ([["secret"]], "one entry per question"),
        ([["secret"], ["secret"], ["secret"]], "one entry per question"),
        ([["secret"], "secret"], "question 2:"),
        ([[], ["secret"]], "question 1:"),
        ([["secret"] * 7, ["secret"]], "question 1:"),
        ([["secret"], [" "]], "question 2:"),
        ([["secret"], [1]], "question 2:"),
        ([["secret"], ["secret" * 40]], "question 2:"),
    ],
)
def test_bad_phrasings_file_makes_no_call(tmp_path, capsys, content, message):
    seen = []
    path = _phrasings_file(tmp_path, content)
    assert _run(tmp_path, [_question(), _question()], "--phrasings", path, seen=seen) == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("bad phrasings file:") and message in captured.err
    assert "secret" not in captured.err and captured.out == "" and seen == []


def test_missing_phrasings_file_makes_no_call(tmp_path, capsys):
    seen = []
    path = str(tmp_path / "absent.json")
    assert _run(tmp_path, [_question()], "--phrasings", path, seen=seen) == 2
    assert capsys.readouterr().err == "bad phrasings file: FileNotFoundError\n" and seen == []
