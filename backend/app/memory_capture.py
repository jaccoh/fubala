"""Turn recorded events into facts (Postgres only, no model): a landing is
current at once, everything else a candidate.

It only reads what the pipeline wrote. The `memory_captures` ledger makes each
event count once, so events can be read again: the stored position only passes
events older than SETTLE, which covers ids that commit out of order.
"""

import json
import logging
import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection, Engine

from . import memory, memory_contradictions
from .event_data import parse_event_data, read_event_data
from .guardrails import secret_pattern_name
from .memory_models import memory_captures, memory_facts
from .models import (
    AppSetting,
    DiscardRecord,
    Epic,
    EpicEvent,
    Story,
    StoryEvent,
    StoryStatus,
)
from .settings_store import load_settings

log = logging.getLogger(__name__)

INTERVAL = 30.0  # seconds between sweeps
PAGE = 500
SETTLE = timedelta(minutes=15)
POSITION_KEY = "memory_capture"  # its own AppSetting row
LANDING_PAGE = 100  # landing candidates per transaction of the start step
# the prefixes of the notes runner.py writes when it parks a rejected story
CODE_PARK = re.compile(r"code review rejected \d+ times in a row: ")
SPEC_PARK = re.compile(r"spec rejected \d+ times by AI review: ")
# moment -> (fact kind, why); the kind of an ask depends on the asker
MOMENTS = {
    "spec_reject": ("lesson", "rejected at the spec gate"),
    "code_reject": ("lesson", "rejected at the code gate"),
    "code_review_park": ("lesson", "parked by repeated code review rejections"),
    "ai_review_park": ("lesson", "parked by repeated AI review rejections"),
    "spec_gate_held": ("lesson", "parked by a rejecting AI review at the spec gate"),
    "superseded": ("decision", "story superseded"),
    "vetoed": ("decision", "story vetoed"),
    "discarded": ("decision", "story code discarded"),
    "deliberate_fail": ("lesson", "deliberate fail"),
    "binding_note": ("decision", "binding note"),
    "landed": ("fact", "story landed"),
    "ask": (None, "asked"),
    "story_created": (None, "asked"),
}


def classify(
    source: str, kind: str, data: dict, previous: tuple[str, dict] | None = None
) -> str | None:
    """The moment an event is, or None. `source` is story or epic; `previous` is
    the story's event before this one, as (kind, data)."""
    from .runner import AGENT_AUTHORS

    words = str(data.get("asked_words") or "").strip()
    if source == "epic":
        return "ask" if kind in ("created", "updated") and words else None
    previous_kind, previous_data = previous or (None, {})
    if kind == "created":
        return "story_created"
    if kind == "land_reconciled":
        return "landed"
    if kind == "ai_review":
        held = (
            previous_kind == "gate_auto"
            and previous_data.get("gate") == "spec"
            and previous_data.get("approved") is False
        )
        return "spec_gate_held" if held and data.get("verdict") == "rejected" else None
    if kind == "status":
        to = data.get("to")
        if data.get("vetoed") and data.get("reason"):
            return "vetoed"
        if to == StoryStatus.SUPERSEDED and data.get("reason"):
            return "superseded"
        if data.get("discarded"):
            return "discarded"
        landed = data.get("merged") or data.get("confirmed_landed")
        return "landed" if to == StoryStatus.DONE and landed else None
    if kind != "note":
        return None
    if data.get("deliberate_fail"):  # carries feedback: false, so checked first
        return "deliberate_fail"
    if data.get("feedback") is False:
        return None
    if data.get("ask") == "set":
        return "ask" if words else None
    by = data.get("by")
    reason = str(data.get("reason") or "")
    if by == "code-reviewer" and CODE_PARK.match(reason):
        return "code_review_park"
    if by == "ai-reviewer" and SPEC_PARK.match(reason):
        return "ai_review_park"
    if by in AGENT_AUTHORS or by == "ai-reviewer":
        return None
    if data.get("as_feedback"):
        return "binding_note"
    if set(data) == {"reason", "by"}:
        return "code_reject" if previous_data.get("code_reject") else "spec_reject"
    return None


def _utc(value: datetime) -> datetime:
    """Event times are stored without zone and hold UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _clean(value: str) -> str:
    """Storable in Postgres and at most memory.TEXT_LIMIT characters."""
    value = memory.UNSTORABLE.sub("\ufffd", value).strip()
    return value if len(value) <= memory.TEXT_LIMIT else value[: memory.TEXT_LIMIT - 3] + "..."


def _previous(conn: Connection, row) -> tuple[str, dict] | None:
    events = StoryEvent.__table__
    found = conn.execute(
        select(events.c.kind, events.c.data)
        .where(events.c.story_id == row.story_id, events.c.id < row.id)
        .order_by(events.c.id.desc())
        .limit(1)
    ).first()
    if found is None:
        return None
    return found.kind, read_event_data(found.data)


def _spec_reason(history: str | None, at: datetime) -> str:
    """The reason of the last rejected spec_history row at or before `at`."""
    try:
        rows = json.loads(history or "[]")
    except (ValueError, RecursionError):
        rows = []
    for entry in reversed(rows if isinstance(rows, list) else []):
        try:
            if entry["verdict"] == "rejected" and _utc(
                datetime.fromisoformat(entry["timestamp"])
            ) <= at:
                return str(entry["reason"] or "")
        except (KeyError, TypeError, ValueError):
            continue
    return ""


def _discard(conn: Connection, row):
    """The record behind a discard event: after the previous discard, up to this one."""
    events = StoryEvent.__table__
    records = DiscardRecord.__table__
    query = select(records.c.reason, records.c.by).where(
        records.c.story_id == row.story_id,
        records.c.action == "discard",
        records.c.created_at <= row.created_at,
    )
    earlier = conn.execute(
        select(events.c.data, events.c.created_at)
        .where(
            events.c.story_id == row.story_id,
            events.c.kind == "status",
            events.c.id < row.id,
            events.c.data.contains('"discarded"'),
        )
        .order_by(events.c.id.desc())
    )
    for event in earlier:
        if read_event_data(event.data).get("discarded"):
            query = query.where(records.c.created_at > event.created_at)
            break
    return conn.execute(query.order_by(records.c.id.desc()).limit(1)).first()


def _asked_again(conn: Connection, row, words: str) -> bool:
    """A later `ask: set` event carries these words, so that event is the source."""
    events = StoryEvent.__table__
    later = conn.scalars(
        select(events.c.data).where(
            events.c.story_id == row.story_id,
            events.c.kind == "note",
            events.c.id > row.id,
            events.c.data.contains('"asked_words"'),
        )
    )
    return any(
        (data := read_event_data(raw)).get("ask") == "set"
        and data.get("asked_words") == words
        for raw in later
    )


def _build(conn: Connection, source: str, row, data: dict, moment: str, owner: str) -> dict | None:
    """The uncut parts of a candidate; None when there is nothing to say."""
    at = _utc(row.created_at)
    source_id = row.story_id if source == "story" else row.epic_id
    table = Story.__table__ if source == "story" else Epic.__table__
    item = conn.execute(select(table).where(table.c.id == source_id)).mappings().first() or {}
    title = str(item.get("title") or data.get("title") or "")
    epic_id = item.get("epic_id") if source == "story" else source_id
    project_id = None if epic_id else item.get("project_id")
    kind, why = MOMENTS[moment]
    by = str(data.get("by") or "")
    quote, date = None, at.date().isoformat()

    if moment in ("ask", "story_created"):
        def field(name: str):
            return data[name] if name in data else item.get(name)

        if moment == "ask":
            said = str(data["asked_words"])
        else:
            said = str(item.get("asked_words") or "")
            if _asked_again(conn, row, said):
                return None
        asker = str(field("asked_by") or "").strip()
        owns = asker.casefold() in {owner.casefold(), "owner"}
        ends = str(field("done_when") or "").strip()
        kind = "owner_rule" if owns and not ends else "open_point"
        text = quote = said
        by = asker
        date = str(field("asked_at") or date)
    elif moment == "spec_gate_held":
        text = _spec_reason(item.get("spec_history"), at)
        by = "ai-reviewer"
    elif moment in ("superseded", "vetoed"):
        text = str(data["reason"])
        by = by or "owner"
    elif moment == "discarded":
        record = _discard(conn, row)
        if record is None:
            return None
        text = record.reason
        by = by or record.by
    elif moment == "deliberate_fail":
        parts = [("", "reason"), ("Missing: ", "missing"), ("Unblock: ", "unblock")]
        text = "; ".join(f"{label}{data[key]}" for label, key in parts if data.get(key))
        by = by or "fubala"
    elif moment == "landed":
        text = f"Landed: {title}" if title else ""
        by = by or str(data.get("approved_by") or "fubala")
    else:
        text = str(data.get("reason") or "")

    if not text.strip():
        return None
    return {
        "kind": kind,
        "scope": "epic" if epic_id else "project" if project_id else "general",
        "project_id": project_id,
        "epic_id": epic_id,
        "text": text,
        "title": title,
        "quote": quote,
        "why": why,
        "source": {"type": source, "id": source_id, "by": by, "at": at.isoformat()},
        "date": date,
        "valid_from": at.date().isoformat(),
    }


def _asked_before(conn: Connection, source: dict, quote: str) -> bool:
    said = memory_facts.c.doc["source"]
    return (
        conn.scalar(
            select(memory_facts.c.id)
            .join(memory_captures, memory_captures.c.fact_id == memory_facts.c.id)
            .where(
                said["type"].astext == source["type"],
                said["id"].astext == source["id"],
                said["quote"].astext == quote,
            )
            .limit(1)
        )
        is not None
    )


def _capture(conn: Connection, source: str, row, owner: str, secrets: list[str]) -> None:
    """Handle one event not yet in the ledger."""
    data = parse_event_data(row.data)
    if data is None:
        return
    previous = None
    if source == "story" and row.kind in ("note", "ai_review"):
        previous = _previous(conn, row)
    moment = classify(source, row.kind, data, previous)
    if moment is None:
        return
    found = _build(conn, source, row, data, moment, owner)
    if found is None:
        return
    key = f"{source}_event:{row.id}"
    by = found["source"]["by"]
    checked = (found["text"], found["title"], found["quote"] or "", by)
    if name := next(filter(None, map(secret_pattern_name, checked)), None):
        if memory.capture(conn, key, moment, skipped="secret"):
            secrets.append(key)
            log.warning(
                "memory capture skipped %s: secret pattern %s (%d this sweep)",
                key,
                name,
                len(secrets),
            )
        return
    quote = None if found["quote"] is None else _clean(found["quote"])
    if quote is not None and _asked_before(conn, found["source"], quote):
        memory.capture(conn, key, moment, skipped="duplicate")
        return
    memory.capture(
        conn,
        key,
        moment,
        fact={
            **{k: found[k] for k in ("kind", "scope", "project_id", "epic_id")},
            "doc": {
                "text": _clean(found["text"]),
                "words": _clean(found["title"]),
                "why": found["why"],
                "source": {
                    **found["source"],
                    "by": _clean(by),
                    "event_id": row.id,
                    "quote": quote,
                    "date": _clean(found["date"]),
                },
                "valid_from": found["valid_from"],
            },
        },
    )


def _id_before(conn: Connection, events, cutoff: datetime) -> int:
    """The newest id older than `cutoff`, walking the primary key backwards
    (`created_at` has no index)."""
    below = None
    while True:
        query = select(events.c.id, events.c.created_at).order_by(events.c.id.desc()).limit(PAGE)
        if below is not None:
            query = query.where(events.c.id < below)
        rows = conn.execute(query).all()
        if not rows:
            return 0
        for row in rows:
            if _utc(row.created_at) < cutoff:
                return row.id
        below = rows[-1].id


def _save_position(conn: Connection, position: dict) -> None:
    value = json.dumps(position)
    conn.execute(
        insert(AppSetting.__table__)
        .values(key=POSITION_KEY, value=value)
        .on_conflict_do_update(index_elements=["key"], set_={"value": value})
    )


def _start(engine: Engine, tables: dict, days: int) -> dict:
    """The stored position; the first run starts at the newest events, and a
    raised backfill setting moves it back once."""
    settings = AppSetting.__table__
    with memory.transaction(engine) as conn:
        stored = conn.scalar(select(settings.c.value).where(settings.c.key == POSITION_KEY))
        if stored:
            position = json.loads(stored)
        else:
            position = {
                name: conn.scalar(select(func.max(events.c.id))) or 0
                for name, events in tables.values()
            }
            position["backfill_days"] = 0
        if days > position["backfill_days"]:
            cutoff = datetime.now(UTC) - timedelta(days=days)
            for name, events in tables.values():
                position[name] = min(position[name], _id_before(conn, events, cutoff))
            position["backfill_days"] = days
        _save_position(conn, position)
    return position


def sweep(engine: Engine) -> None:
    """Capture every event after the stored position, one transaction per page."""
    settings = load_settings(engine)
    owner = (settings["owner_name"] or "owner").strip() or "owner"
    tables = {
        "story": ("story_events", StoryEvent.__table__),
        "epic": ("epic_events", EpicEvent.__table__),
    }
    position = _start(engine, tables, int(settings["memory_capture_backfill_days"] or 0))
    secrets: list[str] = []
    for source, (name, events) in tables.items():
        after, settled = position[name], True
        while True:
            cutoff = datetime.now(UTC) - SETTLE
            with memory.transaction(engine) as conn:
                rows = conn.execute(
                    select(events).where(events.c.id > after).order_by(events.c.id).limit(PAGE)
                ).all()
                keys = [f"{source}_event:{row.id}" for row in rows]
                done = set(
                    conn.scalars(
                        select(memory_captures.c.event_key).where(
                            memory_captures.c.event_key.in_(keys)
                        )
                    )
                )
                reached = position[name]
                for key, row in zip(keys, rows, strict=True):
                    if key not in done:
                        _capture(conn, source, row, owner, secrets)
                    settled = settled and _utc(row.created_at) < cutoff
                    if settled:
                        reached = row.id
                if reached != position[name]:
                    _save_position(conn, {**position, name: reached})
            position[name] = reached
            if len(rows) < PAGE:
                break
            after = rows[-1].id


def accept_landings(engine: Engine) -> int:
    """Make one page of untouched landing candidates current; returns how many."""
    query = (
        select(*memory.FACT_COLUMNS)
        .where(
            memory_facts.c.state == "candidate",
            memory.IS_LANDING,
            ~memory.PROCESSED,
            # in the query: a page of skipped rows would make the runner repeat forever
            ~memory_contradictions.IN_UNSETTLED_PAIR,
        )
        .order_by(memory_facts.c.id)
        .limit(LANDING_PAGE)
        .with_for_update()
    )
    with memory.transaction(engine) as conn:
        facts = [dict(row) for row in conn.execute(query).mappings()]
        for fact in facts:
            memory.save_fact(
                conn,
                "accept",
                fact,
                "memory-capture",
                "system",
                state="current",
                reason="a landing is a fact at once",
            )
    return len(facts)
