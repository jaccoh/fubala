"""The memory download and "what changed since". Postgres only."""

from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import and_, or_, select, text
from sqlalchemy.engine import Connection, Engine

from . import memory, memory_pack
from .memory_models import memory_facts, memory_log
from .models import EpicProject

LINE_CHARS = 4000  # one fact line of the download
FACTS_CHARS = 200_000  # the facts part of one download
CHANGES_CAP = 100  # entries in one answer of changes
FIELD_CHARS = 500  # `by` and `reason` of a change
LIVE = ("current", "doubtful")
SCOPES = ("general", "project", "epic")
LABELS = {
    "create": "new",
    "accept": "new",
    "shorten": "new",
    "replace": "replaced",
    "doubt": "doubtful",
    "retire": "retired",
    "restore": "restored",
    "confirm": "confirmed",
}


def copy_time(engine: Engine) -> datetime:
    """A time with no write in flight: writers lock rows of memory_facts before
    they stamp `at`, so everything stamped earlier is committed."""
    with memory.transaction(engine) as conn:
        conn.execute(text("LOCK TABLE memory_facts IN EXCLUSIVE MODE"))
        return datetime.now(UTC)


def stamp(at: datetime) -> str:
    return f"{at.astimezone(UTC):%Y-%m-%dT%H:%M:%S.%fZ}"


def _cut(value: str, limit: int, fact_id: str) -> str:
    if len(value) <= limit:
        return value
    marker = f" (cut: get_fact {fact_id})"
    return value[: max(limit - len(marker), 0)] + marker


def _source(doc: dict) -> str:
    source = doc["source"]
    said = " ".join(str(source[k]) for k in ("type", "id") if source.get(k))
    if source.get("date"):
        said += f", {source['date']}"
    return said


def _fact_line(f: dict) -> str:
    scope = memory_pack._epic_label(f) if "epic" in f else f["scope"]
    parts = [f"- {f['id']} [{f['state']}] {scope}: {f['text']}"]
    if f.get("why"):
        parts.append(f"why: {f['why']}")
    parts += [f"source: {_source(f)}", f"confirmed {f['confirmed_at'][:10]}"]
    if f["kind"] == "owner_rule":
        parts.append(f'quote: "{f["source"].get("quote") or ""}"')
    if f.get("shortened_by"):
        parts.append("shortened by a model")
    if f["state"] == "doubtful":
        parts.append(f"doubtful: {f.get('doubt_reason') or ''}")
    return _cut(memory_pack._flat(" | ".join(parts)), LINE_CHARS, f["id"])


def _facts_part(facts: list[dict], offset: int, narrow: str) -> str:
    """Facts from `offset` on, by kind, within FACTS_CHARS; at least one, so
    following `offset` always ends."""
    order = [kind for kind, _, _ in memory_pack.SECTIONS]
    headings = {kind: heading for kind, heading, _ in memory_pack.SECTIONS}
    facts = sorted(
        facts, key=lambda f: (order.index(f["kind"]), SCOPES.index(f["scope"]), f["id"])
    )

    def tail(left: int, next_offset: int) -> str:
        return (
            f"Cut: {left} facts left. Next: export_memory({narrow}, offset={next_offset}); "
            "keep the time of the first part."
        )

    lines, kind = ["# All facts"], None
    size = len(lines[0])
    room = FACTS_CHARS - len(tail(len(facts), len(facts))) - 1
    for index in range(offset, len(facts)):
        f = facts[index]
        new = [] if f["kind"] == kind else ["", f"## {headings[f['kind']]}"]
        new.append(_fact_line(f))
        size += sum(len(line) + 1 for line in new)
        last = index == len(facts) - 1
        if index > offset and size > (FACTS_CHARS if last else room):
            lines += ["", tail(len(facts) - index, index)]
            break
        lines += new
        kind = f["kind"]
    return "\n".join(lines)


def export(
    conn: Connection,
    *,
    at: datetime,
    project: tuple[str, str],
    epic: tuple[str, str] | None,
    offset: int,
    items: list[dict],
    coordinator_set: bool,
) -> str:
    """The Markdown file. `project` and `epic` are (id, name); `items` and
    `coordinator_set` are the open-end inputs of the start pack."""
    time = stamp(at)
    flat = memory_pack._flat
    scope = f"general, project {flat(project[1])} ({project[0]}) and its epics"
    narrow = f'project="{project[0]}"'
    if epic:
        scope += f", epic {flat(epic[1])} ({epic[0]})"
        narrow += f', epic="{epic[0]}"'
    blocks = [
        f"Copy of {time}. It gets old. Ask memory_changes(since={time}) for what changed.\n"
        f"Scope: {scope}. Only this scope: memory_changes(since={time}, {narrow})"
    ]
    if not offset:
        try:
            pack, _ = memory_pack.build(
                conn,
                budget=memory_pack.DEFAULT_BUDGETS["coordinator"],
                project=project,
                epic=epic,
                story_text="",
                notices=[],
                projects=[],
                role="coordinator",
                items=items,
                coordinator_set=coordinator_set,
            )
        except HTTPException as e:
            if e.status_code != 422:
                raise
            pack = e.detail
        blocks.append(pack)
    epic_id = epic[0] if epic else None
    facts = memory_pack._select(conn, project[0], epic_id)
    facts += memory_pack._epic_facts(conn, project[0], epic_id)
    blocks.append(_facts_part(facts, offset, narrow))
    return "\n\n".join(blocks) + "\n"


def _entry(row, facts: dict) -> dict:
    fact = facts[row.fact_id]
    change = LABELS[row.action]
    new = facts[row.after["doc"]["replaced_by"]] if change == "replaced" else None
    reason, reason_of = row.reason or "", fact["id"]
    if not reason and change in ("new", "replaced"):
        reason_of = (new or fact)["id"]
        doc = (new or fact)["doc"]
        reason = doc.get("why") or f"source: {_source(doc)}"
    return {
        "id": fact["id"],
        "new_id": new["id"] if new else None,
        "change": change,
        "state": fact["state"],
        "kind": fact["kind"],
        "scope": fact["scope"],
        "text": fact["doc"]["text"],
        "new_text": new["doc"]["text"] if new else None,
        "by": _cut(row.by, FIELD_CHARS, fact["id"]),
        "role": row.role,
        "reason": _cut(reason, FIELD_CHARS, reason_of),
        "at": stamp(row.at),
    }


def changes(
    conn: Connection,
    *,
    since: datetime,
    project_id: str | None,
    epic_id: str | None,
    offset: int,
) -> dict:
    """One entry per fact whose state changed to or from live, newest first.
    Without a project and an epic every scope counts."""
    f, log = memory_facts.c, memory_log.c
    query = (
        select(memory_log)
        .join(memory_facts, f.id == log.fact_id)
        .where(log.at >= since)
        .order_by(log.at.desc(), log.id.desc())
    )
    if project_id or epic_id:
        scopes = [f.scope == "general"]
        if project_id:
            scopes.append(f.project_id == project_id)
            linked = select(EpicProject.epic_id).where(EpicProject.project_id == project_id)
            scopes.append(and_(f.scope == "epic", f.epic_id.in_(linked)))
        if epic_id:
            scopes.append(f.epic_id == epic_id)
        query = query.where(or_(*scopes))
    latest = {}
    for row in conn.execute(query):
        before = (row.before or {}).get("state")
        after = row.after["state"]
        if before != after and (before in LIVE or after in LIVE):
            latest.setdefault(row.fact_id, row)
    new_ids = {
        row.after["doc"]["replaced_by"] for row in latest.values() if row.action == "replace"
    }
    rows = [
        row
        for fact_id, row in latest.items()
        if not (fact_id in new_ids and row.action in ("create", "shorten"))
    ]
    page = rows[offset : offset + CHANGES_CAP]
    ids = {row.fact_id for row in page}
    ids |= {row.after["doc"]["replaced_by"] for row in page if row.action == "replace"}
    found = select(f.id, f.kind, f.scope, f.state, f.doc).where(f.id.in_(ids))
    facts = {fact["id"]: fact for fact in conn.execute(found).mappings()}
    left = max(len(rows) - offset - len(page), 0)
    result = {
        "changes": [_entry(row, facts) for row in page],
        "left": left,
        "next_offset": offset + len(page) if left else None,
    }
    if not rows:
        result["answer"] = "nothing changed"
    return result
