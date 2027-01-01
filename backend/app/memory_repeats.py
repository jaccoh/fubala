"""Repeated rejections become one proposed lesson (Postgres only, no model).

Everything is derived from the database, so a sweep can run again at any time.
"""

import logging
import re
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import insert, select
from sqlalchemy.engine import Connection, Engine

from . import memory, memory_contradictions
from .memory_models import memory_captures, memory_facts, memory_log
from .memory_models import memory_contradictions as pair_table
from .models import Story

log = logging.getLogger(__name__)

INTERVAL = 600.0  # seconds between sweeps
REPEAT_STORIES = 3  # different stories that make a proposal
REPEAT_DAYS = 60
MOMENTS = (
    "spec_reject",
    "code_reject",
    "code_review_park",
    "ai_review_park",
    "spec_gate_held",
    "deliberate_fail",
)
BY = "memory-repeats"
_CONTRADICTS = re.compile(r"contradicts (m-[0-9a-f]+)")


def _open_logged(engine: Engine) -> None:
    """Pairs for old `contradict` log rows: only live facts without a recorded pair."""
    entry = memory_log.c
    with memory.transaction(engine) as conn:
        rows = conn.execute(
            select(entry.fact_id, entry.reason).where(entry.action == "contradict")
        ).all()
        query = select(pair_table.c.first_id, pair_table.c.second_id)
        paired = {tuple(row) for row in conn.execute(query)}
        query = select(memory_facts.c.id).where(memory_facts.c.state.in_(memory.LIVE_STATES))
        live = set(conn.scalars(query))
    for fact_id, reason in rows:
        if not (found := _CONTRADICTS.fullmatch(reason or "")):
            continue
        pair = tuple(sorted((fact_id, found[1])))
        if pair in paired or not live.issuperset(pair):
            continue
        with memory.transaction(engine) as conn:
            facts = [memory.lock_fact(conn, i) for i in (fact_id, found[1])]
            if all(f and f["state"] in memory.LIVE_STATES for f in facts):
                memory_contradictions.report(conn, *facts, BY, "system")
        paired.add(pair)


def _at(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _texts(fact: dict, originals: dict[str, str]) -> list[set[str]]:
    texts = (fact["doc"]["text"], originals.get(fact["id"]))
    return [set(memory.split_words(t)) for t in texts if t]


def _overlap(a: list[set[str]], b: list[set[str]]) -> bool:
    return any(
        (x | y) and memory.word_overlap(x, y) >= memory.SIMILAR_OVERLAP for x in a for y in b
    )


def _end(facts: dict[str, dict], fact_id: str) -> str:
    """Where the replaced_by chain of a fact ends."""
    seen = set()
    while fact_id not in seen and fact_id in facts:
        seen.add(fact_id)
        following = facts[fact_id]["doc"].get("replaced_by")
        if not following:
            break
        fact_id = following
    return fact_id


def _load(conn: Connection) -> tuple[list[dict], dict[str, dict], dict[str, str], dict]:
    """(events of the window, every fact, original texts, acceptance times)."""
    facts = {row["id"]: dict(row) for row in conn.execute(select(*memory.FACT_COLUMNS)).mappings()}
    entry = memory_log.c
    originals, accepted, unmerged = {}, {}, set()
    query = select(entry.fact_id, entry.action, entry.before, entry.after, entry.at).order_by(
        entry.id
    )
    for row in conn.execute(query):
        if row.action == "shorten":
            originals.setdefault(row.fact_id, row.before["doc"]["text"])
        if row.action == "restore" and row.before["state"] == "replaced":
            unmerged.add(row.fact_id)  # someone took it out: leave it alone
        if row.after["state"] == "current":
            accepted.setdefault(row.fact_id, row.at)
    since = datetime.now(UTC) - timedelta(days=REPEAT_DAYS)
    captures = memory_captures.c
    query = select(captures.fact_id).where(captures.moment.in_(MOMENTS))
    events = []
    for fact_id in conn.scalars(query):
        if fact_id not in facts or fact_id in unmerged:
            continue
        source = facts[fact_id]["doc"]["source"]
        if source.get("type") != "story" or _at(source["at"]) < since:
            continue
        events.append(
            {
                "fact_id": fact_id,
                "story": source["id"],
                "event_id": source["event_id"],
                "at": _at(source["at"]),
                "end": _end(facts, fact_id),
                "texts": _texts(facts[fact_id], originals),
            }
        )
    events.sort(key=lambda e: (e["at"], e["event_id"]))
    return events, facts, originals, accepted


def _places(conn: Connection, events: list[dict], facts: dict[str, dict]) -> dict:
    """story id -> (project id, epic id)."""
    wanted = {e["story"] for e in events}
    query = select(Story.id, Story.project_id, Story.epic_id).where(Story.id.in_(wanted))
    found = {row.id: (row.project_id, row.epic_id) for row in conn.execute(query)}
    for event in events:
        fact = facts[event["fact_id"]]
        found.setdefault(event["story"], (fact["project_id"], fact["epic_id"]))
    return found


def _covers(fact: dict, place: tuple) -> bool:
    project_id, epic_id = place
    if fact["scope"] == "project":
        return fact["project_id"] == project_id
    if fact["scope"] == "epic":
        return fact["epic_id"] == epic_id
    return True


def _scope(places: list[tuple]) -> dict:
    """The narrowest scope that covers all of them."""
    projects, epics = ({p[i] for p in places} for i in (0, 1))
    if len(epics) == 1 and None not in epics:
        return {"scope": "epic", "project_id": None, "epic_id": epics.pop()}
    if len(projects) == 1 and None not in projects:
        return {"scope": "project", "project_id": projects.pop(), "epic_id": None}
    return {"scope": "general", "project_id": None, "epic_id": None}


def _known(lesson: dict) -> set[int]:
    doc = lesson["doc"]
    sources = [doc.get("source") or {}, *(doc.get("sources") or [])]
    return {s["event_id"] for s in sources if s.get("event_id") is not None}


def _lessons(facts: dict, events: list[dict], originals: dict[str, str]) -> list[dict]:
    """Every lesson with what an event is matched against."""
    found = []
    for fact in sorted(facts.values(), key=lambda f: (f["created_at"], f["id"])):
        if fact["kind"] != "lesson":
            continue
        known = _known(fact)
        ends = {fact["id"]} | {e["end"] for e in events if e["event_id"] in known}
        found.append(
            {**fact, "known": known, "ends": ends, "texts": _texts(fact, originals)}
        )
    return found


def _matches(event: dict, lesson: dict) -> bool:
    return (
        event["event_id"] in lesson["known"]
        or event["end"] in lesson["ends"]
        or _overlap(event["texts"], lesson["texts"])
    )


def _sort(
    events: list[dict], lessons: list[dict], places: dict
) -> tuple[dict[str, list[dict]], list[dict]]:
    """({lesson id: its events}, the events no lesson takes)."""
    accepted = [x for x in lessons if x["state"] in memory.ACCEPTED_STATES]
    declined = [x for x in lessons if x["state"] == "retired" and "proposed_for" in x["doc"]]
    pending = [x for x in lessons if x["state"] == "candidate" and "proposed_for" in x["doc"]]
    taken: dict[str, list[dict]] = {}
    rest = []
    for event in events:
        covering = [
            x
            for x in accepted
            if _covers(x, places[event["story"]]) and _matches(event, x)
        ]
        if covering:
            lesson = next((x for x in covering if event["end"] in x["ends"]), covering[0])
        elif any(
            event["story"] in x["doc"]["proposed_for"] and _matches(event, x) for x in declined
        ):
            continue
        else:
            lesson = next((x for x in pending if _matches(event, x)), None)
        if lesson:
            taken.setdefault(lesson["id"], []).append(event)
        else:
            rest.append(event)
    return taken, rest


def _groups(events: list[dict]) -> list[tuple[dict, list[dict]]]:
    """(central event, its group) for every group of enough different stories."""
    groups = []
    while events:
        near = [
            [
                other
                for other in events
                if other is e or other["end"] == e["end"] or _overlap(e["texts"], other["texts"])
            ]
            for e in events
        ]
        central, group = max(
            zip(events, near, strict=True),
            key=lambda pair: (len({e["story"] for e in pair[1]}), pair[0]["at"]),
        )
        if len({e["story"] for e in group}) < REPEAT_STORIES:
            break
        groups.append((central, group))
        events = [e for e in events if e not in group]
    return groups


def _all_places(conn: Connection, lesson: dict, stories: list[str]) -> list[tuple]:
    """Also of stories that left the window; for a deleted one the lesson's own."""
    query = select(Story.project_id, Story.epic_id).where(Story.id.in_(stories))
    found = [tuple(row) for row in conn.execute(query)]
    if len(found) < len(stories):
        found.append((lesson["project_id"], lesson["epic_id"]))
    return found


def _take(conn: Connection, lesson: dict, events: list[dict], places: dict, accepted_at) -> None:
    """Add `events` to a lesson and merge their candidates into it."""
    doc = lesson["doc"]
    sources = list(doc.get("sources") or [])
    repeats = list(doc.get("repeats") or [])
    proposed_for = list(doc.get("proposed_for") or [])
    pending = lesson["state"] == "candidate"
    merged = []
    for event in events:
        fact = memory.lock_fact(conn, event["fact_id"])
        merge = (
            fact["id"] != lesson["id"]
            and fact["state"] == "candidate"
            and not memory_contradictions.unsettled(conn, fact["id"])
        )
        source = fact["doc"]["source"]
        if merge:
            merged.append(fact)
            sources = [s for s in sources if s.get("event_id") != event["event_id"]]
            sources.append({**source, "candidate": fact["id"]})
        elif pending and event["event_id"] not in {s.get("event_id") for s in sources}:
            sources.append(source)
        if pending:
            if event["story"] not in proposed_for:
                proposed_for.append(event["story"])
        elif event["at"] > accepted_at and event["event_id"] not in {
            r["event_id"] for r in repeats
        }:
            repeats.append(
                {
                    "story": event["story"],
                    "event_id": event["event_id"],
                    "at": event["at"].isoformat(),
                }
            )
    changes = {}
    for key, value in (("sources", sources), ("repeats", repeats), ("proposed_for", proposed_for)):
        if value != (doc.get(key) or []):
            changes[key] = value
    if pending:
        # only ever wider
        if not all(_covers(lesson, places[e["story"]]) for e in events):
            wider = _scope(_all_places(conn, lesson, proposed_for))
            conn.execute(
                memory_facts.update().where(memory_facts.c.id == lesson["id"]).values(**wider)
            )
            lesson = {**lesson, **wider}
    if changes:
        if merged:
            changes["confirmed_at"] = datetime.now(UTC).isoformat()
        memory.save_fact(conn, "renew", lesson, BY, "system", doc=changes)
    for fact in merged:
        replaced_by = {"replaced_by": lesson["id"]}
        memory.save_fact(conn, "merge", fact, BY, "system", state="replaced", doc=replaced_by)


def _propose(conn: Connection, central: dict, group: list[dict], places: dict) -> None:
    now = datetime.now(UTC)
    origin = memory.lock_fact(conn, central["fact_id"])
    stories = list(dict.fromkeys(e["story"] for e in group))
    fact = {
        "id": f"m-{secrets.token_hex(6)}",
        **_scope([places[s] for s in stories]),
        "kind": "lesson",
        "state": "candidate",
        "doc": {
            **{k: origin["doc"].get(k) for k in ("text", "words", "why", "source", "valid_from")},
            "sources": [],
            "proposed_for": stories,
            "trust": "pipeline",
            "carried_by": None,
            "tags": [],
            "confirmed_at": now.isoformat(),
            "replaced_by": None,
            "doubt_reason": None,
        },
        "created_at": now,
        "updated_at": now,
    }
    conn.execute(insert(memory_facts).values(fact))
    # not `create`, so the batch leaves it to the coordinator
    memory.log_change(conn, "propose_lesson", None, fact, BY, "system")
    _take(conn, fact, group, places, None)


def sweep(engine: Engine) -> None:
    """Open logged contradictions, then count repeats, one transaction per group."""
    _open_logged(engine)
    with memory.transaction(engine) as conn:
        events, facts, originals, accepted = _load(conn)
        places = _places(conn, events, facts)
    taken, rest = _sort(events, _lessons(facts, events, originals), places)
    for lesson_id, found in taken.items():
        with memory.transaction(engine) as conn:
            lesson = memory.lock_fact(conn, lesson_id)
            # decided since the read: the next sweep sorts it again
            if lesson["state"] == facts[lesson_id]["state"]:
                _take(conn, lesson, found, places, accepted.get(lesson_id))
    for central, group in _groups(rest):
        with memory.transaction(engine) as conn:
            _propose(conn, central, group, places)
