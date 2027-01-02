"""Pins the full output of `memory_pack.build`, without a database."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app import memory_pack
from app.brief import approx_tokens

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
PROJECT = ("p1a2b3c4d5e6", "Fubala")
EPIC = ("e0000000aaaa", "Memory pack")


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


def _ago(days: int) -> datetime:
    return NOW - timedelta(days=days)


def _fact(number: int, kind: str, text: str, *, scope: str = "project", days: int, **extra) -> dict:
    return {
        "id": f"m-{number:012d}",
        "kind": kind,
        "text": text,
        "scope": scope,
        "state": "current",
        "tags": [],
        "trust": "inside",
        "source": {"type": "story", "id": f"s{number:04d}", "date": f"{_ago(days):%Y-%m-%d}"},
        "created_at": _ago(days),
        "confirmed_at": _ago(days).isoformat(),
        "age_days": days,
        "not_confirmed": None,
        "contradicts": [],
        "landing": False,
        **extra,
    }


def _many(first: int, count: int, kind: str, topic: str, **extra) -> list[dict]:
    return [
        _fact(
            first + i,
            kind,
            f"{topic} {i + 1}: " + "the pipeline keeps this across every later run " * 3,
            days=10 + i,
            **extra,
        )
        for i in range(count)
    ]


def _landings(first: int, count: int, detail: str) -> list[dict]:
    return [
        _fact(
            first + i,
            "fact",
            f"Landed {i + 1}{detail}",
            days=2 + i,
            landing=True,
            source={"type": "story", "id": f"l{i}", "at": _ago(2 + i).isoformat()},
        )
        for i in range(count)
    ]


def _other_epic(epic_id: str, title: str, facts: list[dict]) -> list[dict]:
    epic = {"id": epic_id, "title": title, "status": "open", "state": "active"}
    return [{**f, "scope": "epic", "epic": epic} for f in facts]


def _item(kind: str, days: int, **extra) -> dict:
    return {"kind": kind, "since": _ago(days).isoformat(), **extra}


COORDINATOR_FACTS = [
    *_many(100, 22, "owner_rule", "Rule"),
    _fact(
        130,
        "owner_rule",
        "A pinned rule that is also in doubt",
        days=400,
        state="doubtful",
        doubt_reason="a newer story says otherwise",
        tags=["pinned"],
        contradicts=["m-000000000100"],
    ),
    _fact(200, "open_point", "The named epic still has an open question", scope="epic", days=30),
    *_many(210, 6, "open_point", "Open point"),
    _fact(300, "decision", "Move the sweeps to their own thread", days=12, tags=["needs-action"]),
    _fact(301, "decision", "Keep one job in CI", scope="general", days=50, tags=["pinned"]),
    *_many(310, 6, "decision", "Decision"),
    *_many(400, 7, "lesson", "Lesson"),
    _fact(
        500,
        "fact",
        "This fact is in doubt",
        days=90,
        state="doubtful",
        doubt_reason="seen only once",
        shortened_by="model",
    ),
    _fact(501, "fact", "This fact is pinned", scope="epic", days=200, tags=["pinned"]),
    *_many(510, 12, "fact", "Fact"),
    *_landings(900, 3, ": the change is merged and built" * 4),
]

OTHER_FACTS = [
    *_other_epic(
        "e1111111bbbb",
        "Worker pods",
        [
            _fact(600, "decision", "Pods get no token", days=3, tags=["needs-action"]),
            _fact(601, "fact", "Pods reach Gitea", days=4),
            *_many(610, 5, "fact", "Pod fact"),
        ],
    ),
    *_other_epic(
        "e2222222cccc",
        "Landing train",
        [
            _fact(700, "lesson", "A train needs a batch base", days=20),
            _fact(701, "open_point", "Trains of two are untested", days=21),
            *_many(710, 4, "lesson", "Train lesson"),
        ],
    ),
]

ITEMS = [
    _item(
        "not_live",
        8,
        title="Fubala",
        stories=[
            {"id": "a1", "title": "Show the drain note on the board", "since": _ago(8).isoformat()},
            {"id": "a2", "title": "A much longer title " * 5, "since": _ago(3).isoformat()},
        ],
        unknown=True,
        unknown_count=2,
        reason="the image reports no commit",
    ),
    _item("coordinator_task", 5, story_id="c1", title="Apply the homelab2 change"),
    _item("deliberate_fail", 2, story_id="d1", title="Choose between two lock designs"),
]

CODER_FACTS = [
    *_many(100, 14, "owner_rule", "Rule"),
    *_many(200, 3, "open_point", "Open point"),
    *_many(300, 5, "decision", "Decision"),
    *_many(400, 4, "lesson", "Lesson"),
    # too long to fit: a fact shown here would leave the landings no room
    _fact(500, "fact", "This fact is too long " * 60, days=200),
    *_landings(900, 5, ""),
]


@pytest.fixture
def pack(monkeypatch):
    def build(role, budget, facts, others, items, epic, notices):
        monkeypatch.setattr(memory_pack, "datetime", FixedDatetime)
        monkeypatch.setattr(memory_pack, "select_facts", lambda *args: list(facts))
        monkeypatch.setattr(memory_pack, "epic_facts", lambda *args: list(others))
        monkeypatch.setattr(
            memory_pack,
            "_scores",
            lambda conn, found, story_text: {f["id"]: int(f["id"][-2:]) % 5 for f in found},
        )
        return memory_pack.build(
            None,
            budget=budget,
            project=PROJECT,
            epic=epic,
            story_text="split the memory pack",
            notices=notices,
            projects=[],
            role=role,
            items=items,
            coordinator_set=True,
        )

    return build


CASES = {
    "coordinator": (
        "coordinator",
        2500,
        COORDINATOR_FACTS,
        OTHER_FACTS,
        ITEMS,
        EPIC,
        ["A notice above the pack."],
    ),
    "coder": ("coder", 1500, CODER_FACTS, [], [], None, []),
}


@pytest.mark.parametrize("name", CASES)
def test_pack_is_unchanged(pack, name):
    text, tokens = pack(*CASES[name])

    assert text == (FIXTURES / f"memory_pack_{name}.md").read_text()
    assert tokens == approx_tokens(text) <= CASES[name][1]
    assert "not in full" in text.split("## Left out\n")[1]


def test_later_sections_cap_what_other_epics_take(pack):
    # the facts use up what the owner rules section carries down to them
    base = _many(500, 60, "fact", "Fact")
    # together longer than the 10% reserve, so they cannot hide in it
    rules = _other_epic("e1111111bbbb", "Worker pods", _many(600, 12, "owner_rule", "Rule"))
    budget = 2000

    text, tokens = pack("coordinator", budget, base, rules, [], EPIC, [])

    assert tokens == approx_tokens(text) <= budget


def test_no_open_end_of_another_epic_after_a_base_short_form(pack):
    def build(base_text):
        base = _fact(100, "open_point", base_text, days=30)
        other = _fact(700, "open_point", "A small open end elsewhere", days=20)
        others = _other_epic("e2222222cccc", "Landing train", [other])
        return pack("coordinator", 2000, [base], others, [], EPIC, [])[0]

    # longer than the whole budget, so no carry can hold it
    long_text = "An open question that never fits " * 300
    text = build(long_text)

    assert f"- m-000000000100 {long_text[:memory_pack.SHORT_TITLE_CHARS]} (open 30d)\n" in text
    assert "m-000000000700" not in text
    assert "Landing train" in text.split("## Left out\n")[1]
    assert ': 1 not in full: search_memory(phrasings=["<your words>"], epic="e2222222cccc"' in text
    # the control: after a full base line the same open end is shown, so it fits
    assert "m-000000000700" in build("A short open question")
