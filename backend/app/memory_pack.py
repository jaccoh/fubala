"""The memory start pack: Markdown within a token budget. Postgres only.

`approx_tokens(pack) <= budget` is the same as `len(pack) <= 4 * budget`, so the
budget is filled in characters.
"""

import json
import re
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import and_, or_, select, text
from sqlalchemy.engine import Connection

from . import memory, memory_contradictions
from .brief import approx_tokens
from .memory_models import memory_facts
from .models import Epic, EpicProject, Story, StoryStatus

# (kind, heading, share of the budget), in the order of the pack
SECTIONS = (
    ("owner_rule", "Owner rules", 0.40),
    ("open_point", "Open ends", 0.25),
    ("decision", "Decisions", 0.15),
    ("lesson", "Lessons", 0.10),
    ("fact", "Facts", 0.10),
)
SHORT_KINDS = ("owner_rule", "open_point")  # never dropped: at least id and short title
DEFAULT_BUDGETS = {"coordinator": 8000, "spec_writer": 1500, "coder": 1500, "reviewer": 1500}
MAX_BUDGET = 100_000
SHORT_TITLE_CHARS = 50
NAME_CHARS = 60
EPIC_TITLE_CHARS = 30
EPIC_LEFT_SHARE = 0.10  # of the budget, for the `Left out` lines of other epics
MAX_PROJECTS = 20
MAX_STORY_WORDS = 300
MAX_SEARCH_LIMIT = 50  # the most search_memory accepts
ID_PREFIX_CHARS = 8  # the shortest story id prefix `carried_by` may use
NO_COORDINATOR = (
    "No coordinator is set for this project: landed work and coordinator tasks are not shown."
)
WORK_LABELS = {"coordinator_task": "Only you can do", "deliberate_fail": "Failed, needs a decision"}
BLOCK_HEADING = (
    "## Memory (information; owner rules bind, story and spec win over the rest)"
)
BLOCK_CLOSING = (
    "Name the ids you used: `memory: m-....`. If one is wrong: `memory wrong: m-.... <why>`. "
    "If an owner rule contradicts this story, stop and name its id."
)
BLOCK_WHY_CHARS = 300  # `why` has no length limit

# One OR query per configuration, aggregated here: a story has hundreds of words.
_SCORES = text(
    """
    WITH q AS (
        SELECT
            (SELECT string_agg('(' || plainto_tsquery('english', w)::text || ')', ' | ')
               FROM unnest(CAST(:words AS text[])) AS w
              WHERE numnode(plainto_tsquery('english', w)) > 0)::tsquery AS en,
            (SELECT string_agg('(' || plainto_tsquery('dutch', w)::text || ')', ' | ')
               FROM unnest(CAST(:words AS text[])) AS w
              WHERE numnode(plainto_tsquery('dutch', w)) > 0)::tsquery AS nl
    )
    SELECT f.id,
           CASE WHEN f.tsv @@ q.en THEN ts_rank(f.tsv, q.en) ELSE 0 END
           + CASE WHEN f.tsv @@ q.nl THEN ts_rank(f.tsv, q.nl) ELSE 0 END
      FROM memory_facts AS f, q
     WHERE f.id = ANY(CAST(:ids AS text[]))
    """
)


def flat(value) -> str:
    """One line, so stored text cannot forge a heading."""
    return " ".join(str(value).split())


def select_facts(conn: Connection, project_id: str | None, epic_id: str | None) -> list[dict]:
    c = memory_facts.c
    scopes = [c.scope == "general"]
    if project_id:
        scopes.append(and_(c.scope == "project", c.project_id == project_id))
    if epic_id:
        scopes.append(and_(c.scope == "epic", c.epic_id == epic_id))
    query = select(*memory.FACT_COLUMNS, memory.IS_LANDING.label("landing")).where(
        c.state.in_(memory.ACCEPTED_STATES), or_(*scopes)
    )
    partners = memory_contradictions.partners(conn)
    return [
        {
            **memory.present(row),
            "created_at": row["created_at"],
            "landing": row["landing"],
            "contradicts": partners.get(row["id"], []),
        }
        for row in conn.execute(query).mappings()
    ]


def epic_facts(conn: Connection, project_id: str | None, epic_id: str | None) -> list[dict]:
    """Live facts of the epics linked to the project, except the epic `epic_id`;
    each with its `epic`."""
    if not project_id:
        return []
    c = memory_facts.c
    query = (
        select(
            *memory.FACT_COLUMNS,
            Epic.title.label("epic_title"),
            Epic.status.label("epic_status"),
            Epic.state.label("epic_state"),
        )
        .join(Epic, Epic.id == c.epic_id)
        .join(EpicProject, EpicProject.epic_id == c.epic_id)
        .where(
            c.scope == "epic",
            c.state.in_(memory.ACCEPTED_STATES),
            EpicProject.project_id == project_id,
        )
    )
    if epic_id:
        query = query.where(c.epic_id != epic_id)
    partners = memory_contradictions.partners(conn)
    return [
        {
            **memory.present(row),
            "created_at": row["created_at"],
            "contradicts": partners.get(row["id"], []),
            "epic": {
                "id": row["epic_id"],
                "title": row["epic_title"],
                "status": row["epic_status"],
                "state": row["epic_state"],
            },
        }
        for row in conn.execute(query).mappings()
    ]


def epic_label(f: dict) -> str:
    return f"epic {f['epic']['id'][:8]} {flat(f['epic']['title'])[:EPIC_TITLE_CHARS]}"


def _labelled(line: str, f: dict) -> str:
    """`line` with the epic of `f` behind its fact id."""
    return line.replace(f"{f['id']} ", f"{f['id']} [{epic_label(f)}] ", 1)


def _by_epic(facts: list[dict]) -> list[list[dict]]:
    """Ranked facts per epic: active epics first, then by the newest fact."""
    groups: dict[str, list[dict]] = {}
    for f in facts:
        groups.setdefault(f["epic"]["id"], []).append(f)

    def key(group: list[dict]):
        epic = group[0]["epic"]
        return (
            not (epic["status"] == "open" and epic["state"] == "active"),
            -max(f["created_at"] for f in group).timestamp(),
            epic["id"],
        )

    return sorted(groups.values(), key=key)


def _scores(conn: Connection, facts: list[dict], story_text: str) -> dict[str, float]:
    distinct = " ".join(dict.fromkeys(memory.split_words(story_text)))
    if not (facts and distinct):
        return {}
    words = memory.search_words(conn, distinct)[:MAX_STORY_WORDS]
    ids = [f["id"] for f in facts]
    return dict(conn.execute(_SCORES, {"words": words, "ids": ids}).all())


def _rank(
    conn: Connection,
    facts: list[dict],
    story_text: str,
    scores: dict[str, float] | None = None,
) -> list[dict]:
    if scores is None:
        scores = _scores(conn, facts, story_text)

    def key(f: dict):
        return (
            f["state"] == "doubtful",
            "pinned" not in (f.get("tags") or []),
            -scores.get(f["id"], 0),
            -datetime.fromisoformat(f["confirmed_at"]).timestamp(),
            f["id"],
        )

    return sorted(facts, key=key)


def _shortened(f: dict) -> str:
    return " (shortened by a model)" if f.get("shortened_by") else ""


def _contradicts(f: dict) -> str:
    return f" Contradicts {', '.join(f['contradicts'])}." if f["contradicts"] else ""


def _full(f: dict) -> str:
    source = f["source"]
    said = memory.source_label(source, clean=flat)
    line = (
        f"- {f['id']} {flat(f['text'])} (source: {said}; "
        f"confirmed {f['age_days']}d ago)"
    )
    line += _shortened(f)
    if f["not_confirmed"]:
        line += f" ({f['not_confirmed']})"
    if f["kind"] == "owner_rule":
        line += f' Quote: "{flat(source.get("quote") or "")}"'
    if f["state"] == "doubtful":
        line += f" Doubtful: {flat(f.get('doubt_reason') or '')}"
    return line + _contradicts(f)


def _short(f: dict) -> str:
    line = f"- {f['id']} {flat(f['text'])[:SHORT_TITLE_CHARS]}{_shortened(f)}"
    if f["state"] == "doubtful":
        line += f" Doubtful: {flat(f.get('doubt_reason') or '')[:SHORT_TITLE_CHARS]}"
    return line + _contradicts(f)


def _days(now: datetime, since: datetime) -> int:
    return max(0, (now - since).days)


def _board_ends(items: list[dict], now: datetime) -> list[tuple[str, str]]:
    """Groups 1 and 2 from my_work items, as (full, short) lines."""
    not_live, work = [], []  # (since, full, short)
    for item in items:
        since = datetime.fromisoformat(item["since"])
        if item["kind"] != "not_live":
            start = f"- {WORK_LABELS[item['kind']]}: {item['story_id']} "
            title = flat(item["title"])
            full = f"{start}{title} (open {_days(now, since)}d)"
            work.append((since, full, start + title[:SHORT_TITLE_CHARS]))
            continue
        for story in item["stories"]:
            at = datetime.fromisoformat(story["since"])
            start = f"- Not live: {story['id']} "
            title = flat(story["title"])
            full = f"{start}{title} (open {_days(now, at)}d)"
            not_live.append((at, full, start + title[:SHORT_TITLE_CHARS]))
        count = item["unknown_count"]
        if item["unknown"] or count:
            reason = item["reason"] if item["unknown"] else "no landed commit recorded"
            name = flat(item["title"])
            full = f"- Live state unknown: {name}: {flat(reason)}, {count} landed stories"
            if count:  # without stories `since` is the project's creation date
                full += f" (open {_days(now, since)}d)"
            short = f"- Live state unknown: {name[:SHORT_TITLE_CHARS]}, {count} landed stories"
            not_live.append((since, full, short))
    return [
        (full, short)
        for group in (not_live, work)
        for _, full, short in sorted(group, key=lambda line: line[0])
    ]


def _undone_decisions(
    conn: Connection, facts: list[dict], now: datetime
) -> list[tuple[str, str, dict]]:
    """Group 3: current decisions whose stories are not all done, as (full, short, fact)."""
    decisions = [f for f in facts if f["kind"] == "decision" and f["state"] == "current"]
    parts = {
        f["id"]: [p for p in re.split(r"[,\s]+", f.get("carried_by") or "") if p]
        for f in decisions
    }
    wanted = {p for found in parts.values() for p in found}
    statuses = {}
    if wanted:
        matches = [Story.id.in_(wanted)] + [
            Story.id.startswith(p, autoescape=True) for p in wanted if len(p) >= ID_PREFIX_CHARS
        ]
        statuses = dict(conn.execute(select(Story.id, Story.status).where(or_(*matches))).all())

    def status_of(part: str) -> str | None:
        if part in statuses:
            return statuses[part]
        found = [s for i, s in statuses.items() if i.startswith(part)]
        return found[0] if len(part) >= ID_PREFIX_CHARS and len(found) == 1 else None

    lines = []
    for f in sorted(decisions, key=lambda f: (f["created_at"], f["id"])):
        reason = None
        if not parts[f["id"]]:
            if "needs-action" in (f.get("tags") or []):
                reason = "no story yet"
        else:
            for part in parts[f["id"]]:
                status = status_of(part)
                if status != StoryStatus.DONE:
                    reason = f"{flat(part)[:NAME_CHARS]} {status or 'unknown story'}"
                    break
        if reason:
            start = f"- Decided, not carried out: {f['id']} "
            body = flat(f["text"])
            full = f"{start}{body} ({reason}, open {_days(now, f['created_at'])}d)"
            lines.append((full, start + body[:SHORT_TITLE_CHARS], f))
    return lines


def _left_out(
    facts: list[dict], project_id: str | None, epic_id: str | None, open_ends: int
) -> list[str]:
    """Counts per kind of `facts` and of the `open_ends` from groups 1 to 3, then
    one search_memory call per scope."""
    lines = []
    if open_ends:
        lines.append(
            "- not live, coordinator work and decisions not carried out: "
            f"{open_ends} not in full (short form above): my_work"
        )
    for kind, _, _ in SECTIONS:
        of_kind = [f for f in facts if f["kind"] == kind]
        if of_kind:
            form = " (short form above)" if kind in SHORT_KINDS else ""
            doubtful = sum(f["state"] == "doubtful" for f in of_kind)
            lines.append(f"- {kind}: {len(of_kind)} not in full{form}, {doubtful} doubtful")
    filters = {
        "general": 'scope="general"',
        "project": f'project="{project_id}"',
        "epic": f'epic="{epic_id}"',
    }
    for scope, narrow in filters.items():
        in_scope = [f for f in facts if f["scope"] == scope]
        if in_scope:
            found = {f["kind"] for f in in_scope}
            kinds = json.dumps([kind for kind, _, _ in SECTIONS if kind in found])
            lines.append(
                f'- search_memory(phrasings=["<your words>"], {narrow}, kinds={kinds}, '
                f'sources="facts", limit={min(len(in_scope), MAX_SEARCH_LIMIT)})'
            )
    if any("search_memory(" in line for line in lines):
        lines.append(
            "- search with up to 6 phrasings: everyday Dutch, technical English, likely titles"
        )
    return lines or ["- nothing"]


def _open_point(f: dict, now: datetime) -> tuple[str, str]:
    age = f" (open {_days(now, f['created_at'])}d)"
    return _full(f) + age, _short(f) + age


def _oldest(facts: list[dict]) -> list[dict]:
    points = (f for f in facts if f["kind"] == "open_point")
    return sorted(points, key=lambda f: (f["created_at"], f["id"]))


def _more_epics(facts: int, epics: int, project_id: str) -> str:
    return f'- {facts} facts of {epics} more epics: export_memory(project="{project_id}")'


def _epic_left_out(
    epics: list[list[dict]], full: set[str], project_id: str | None, room: int
) -> list[str]:
    """One line per epic with facts not in `full`, within `room` characters; the
    epics after that are counted in one closing line."""
    missing = [[f for f in group if f["id"] not in full] for group in epics]
    missing = [group for group in missing if group]
    lines = []
    for index, group in enumerate(missing):
        found = {f["kind"] for f in group}
        kinds = json.dumps([kind for kind, _, _ in SECTIONS if kind in found])
        line = (
            f"- {epic_label(group[0])}: {len(group)} not in full: "
            f'search_memory(phrasings=["<your words>"], epic="{group[0]["epic"]["id"]}", '
            f'kinds={kinds}, sources="facts", limit={min(len(group), MAX_SEARCH_LIMIT)})'
        )
        if len(line) + 1 > room:
            rest = missing[index:]
            lines.append(_more_epics(sum(map(len, rest)), len(rest), project_id))
            break
        room -= len(line) + 1
        lines.append(line)
    return lines


def _select(
    conn: Connection,
    project_id: str | None,
    epic_id: str | None,
    coordinator: bool,
    story_text: str,
) -> tuple[list[dict], list[dict], list[dict], list[list[dict]]]:
    """Ranked facts, sorted landings, other-epic facts and their ranked epic groups."""
    selected = select_facts(conn, project_id, epic_id)
    if not coordinator:
        selected = [f for f in selected if f["kind"] != "open_point"]
    # landings only fill what the other facts leave, so they are built apart
    landings = sorted(
        (f for f in selected if f["landing"]),
        key=lambda f: (
            f["state"] == "doubtful",
            -datetime.fromisoformat(f["source"]["at"]).timestamp(),
            f["id"],
        ),
    )
    facts = _rank(conn, [f for f in selected if not f["landing"]], story_text)
    others = epic_facts(conn, project_id, epic_id) if coordinator else []
    epics = _by_epic(_rank(conn, others, story_text))
    return facts, landings, others, epics


def _board(
    conn: Connection, facts: list[dict], items: list[dict], at: datetime
) -> list[tuple[str, str]]:
    """Groups 1 to 3 of a coordinator's open ends. Re-sorts `facts` in place: the
    named epic first."""
    undone = _undone_decisions(conn, facts, at)
    board = _board_ends(items, at) + [(full, short) for full, short, _ in undone]
    # the named epic first; the ranking holds within each group
    facts.sort(key=lambda f: f["scope"] != "epic")
    return board


def _heading(
    project: tuple[str, str] | None,
    epic: tuple[str, str] | None,
    notices: list[str],
    projects: list[tuple[str, str]],
    empty: bool,
) -> tuple[str, list[str]]:
    """The title with the time, and the preamble lines."""
    title = flat(project[1])[:NAME_CHARS] if project else "general"
    if epic:
        title += f" / {flat(epic[1])[:NAME_CHARS]}"
    now = f"{datetime.now(UTC):%Y-%m-%d %H:%M}Z"
    preamble = list(notices)
    if not project:
        preamble += [
            f"- {flat(name)[:NAME_CHARS]} {pid[:8]}" for pid, name in projects[:MAX_PROJECTS]
        ]
        if len(projects) > MAX_PROJECTS:
            preamble.append(f"and {len(projects) - MAX_PROJECTS} more: list_projects")
    if empty:
        preamble.append("nothing recorded yet")
    return f"{title} | {now}", preamble


def _assemble(
    head: tuple[str, list[str]], used: int, of: int, sections: dict, left: list[str]
) -> str:
    title, preamble = head
    blocks = [f"# Memory: {title} | {used} of {of} tokens"]
    if preamble:
        blocks.append("\n".join(preamble))
    blocks += [
        "\n".join([f"## {heading}", *sections[kind]])
        for kind, heading, _ in SECTIONS
        if kind in sections
    ]
    blocks.append("\n".join(["## Left out", *left]))
    return "\n\n".join(blocks)


def _base_entries(
    facts: list[dict], board: list[tuple[str, str]], no_coordinator: bool, at: datetime
) -> dict[str, list[tuple]]:
    """(full line, short line or None, fact or None) per section."""
    entries = {
        kind: [
            (_full(f), _short(f) if kind in SHORT_KINDS else None, f)
            for f in facts
            if f["kind"] == kind
        ]
        for kind, _, _ in SECTIONS
    }
    open_ends = [(full, short, None) for full, short in board]
    if no_coordinator:
        open_ends.insert(0, (NO_COORDINATOR, NO_COORDINATOR, None))
    # stable: oldest first within the named epic and within the rest
    for f in sorted(_oldest(facts), key=lambda f: f["scope"] != "epic"):
        open_ends.append((*_open_point(f, at), f))
    entries["open_point"] = open_ends
    return entries


def _epic_entries(
    conn: Connection, others: list[dict], epics: list[list[dict]], at: datetime
) -> dict[str, list[tuple[str, dict]]]:
    """(full line, fact) of the other epics per section: optional, so without a short form."""
    extra = {
        kind: [(_labelled(_full(f), f), f) for group in epics for f in group if f["kind"] == kind]
        for kind, _, _ in SECTIONS
    }
    undone = _undone_decisions(conn, others, at)
    extra["open_point"] = []
    for group in epics:
        ids = {f["id"] for f in group}
        extra["open_point"] += [(_labelled(full, f), f) for full, _, f in undone if f["id"] in ids]
        extra["open_point"] += [
            (_labelled(_open_point(f, at)[0], f), f) for f in _oldest(group)
        ]
    return extra


def _minimum(
    head: tuple[str, list[str]],
    budget: int,
    entries: dict[str, list[tuple]],
    left_out: list[str],
    others: int,
    epics: int,
    project_id: str | None,
) -> tuple[dict[str, list[str]], str]:
    """The short lines per section and the smallest pack; 422 if `budget` is below it.
    `left_out` are the `Left out` lines with everything left out."""
    shorts = {
        kind: [short for _, short, _ in found if short]
        for kind, found in entries.items()
        if found
    }
    # the smallest pack: widest numbers, every heading, everything left out
    smallest = left_out
    if others:  # of the other epics only the closing line is mandatory
        smallest = [line for line in smallest if line != "- nothing"]
        smallest.append(_more_epics(others, epics, project_id))
    floor = _assemble(head, MAX_BUDGET, MAX_BUDGET, shorts, smallest)
    if budget < approx_tokens(floor):
        raise HTTPException(422, f"budget too small: minimum {approx_tokens(floor)} tokens")
    return shorts, floor


def _allowances(
    budget: int, shorts: dict[str, list[str]], floor: str, has_others: bool
) -> tuple[dict[str, int], int]:
    """What each section has left for full entries, and `epic_room`. Text without
    room in its own share is paid from the last section upwards."""
    epic_room = 0  # for the `Left out` lines of the other epics
    if has_others:
        epic_room = min(int(EPIC_LEFT_SHARE * budget * 4), budget * 4 - len(floor))
    allow, debt = {}, len(floor) + epic_room
    for kind, _, share in SECTIONS:
        mandatory = sum(len(line) + 1 for line in shorts.get(kind, []))
        room = int(share * budget * 4) - mandatory
        allow[kind] = max(room, 0)
        debt += max(-room, 0) - mandatory
    for kind, _, _ in reversed(SECTIONS):
        paid = min(debt, allow[kind])
        allow[kind] -= paid
        debt -= paid
    return allow, epic_room


def _fill_base(entries: dict[str, list[tuple]], allow: dict[str, int]) -> tuple:
    """First pass. Returns the lines shown per section, the facts left out, the
    number of board lines left out, the ids in full, the carry after each section,
    whether an open end fell back to its short form, and what the facts leave of
    their own section's allowance."""
    shown: dict[str, list[str]] = {}
    left, board_left, carry = [], 0, 0
    spare = []  # `carry` after each section
    full_ids = set()
    ends_cut = False  # an open end fell back to its short form
    room = 0  # what the facts leave of their own section's allowance
    for kind, _, _ in SECTIONS:
        carry += allow[kind]
        lines = []
        short_only = False  # the open ends keep their order: no full line after a short one
        for line, short, f in entries[kind]:
            cost = len(line) - len(short) if short else len(line) + 1
            if not short_only and cost <= carry:
                carry -= cost
                lines.append(line)
                if f:
                    full_ids.add(f["id"])
                continue
            short_only = kind == "open_point"
            if f:
                left.append(f)
            else:
                board_left += 1
            if short:
                lines.append(short)
        if lines:
            shown[kind] = lines
        if kind == "fact":
            room = allow[kind] - sum(len(line) + 1 for line in lines)
        spare.append(carry)
        ends_cut = ends_cut or short_only
    return shown, left, board_left, full_ids, spare, ends_cut, room


def _fill_epics(
    extra: dict[str, list[tuple[str, dict]]],
    shorts: dict[str, list[str]],
    shown: dict[str, list[str]],
    full_ids: set[str],
    spare: list[int],
    ends_cut: bool,
) -> None:
    """Second pass: other epics take only what the base entries left, here and
    below. Adds to `shown` and `full_ids`."""
    spent = 0
    for index, (kind, heading, _) in enumerate(SECTIONS):
        if kind == "open_point" and ends_cut:
            continue
        for line, f in extra[kind]:
            cost = len(line) + 1
            if kind not in shorts and kind not in shown:
                cost += len(f"\n\n## {heading}")  # no base entry reserved the heading
            if cost <= min(spare[index:]) - spent:
                spent += cost
                shown.setdefault(kind, []).append(line)
                full_ids.add(f["id"])
            elif kind == "open_point":
                break  # the open ends keep their order


def _left_lines(
    left_out: list[str], epics: list[list[dict]], full: set[str], project_id: str | None, room: int
) -> list[str]:
    """`left_out` with the lines of the other epics."""
    epic_lines = _epic_left_out(epics, full, project_id, room)
    if epic_lines:
        return [line for line in left_out if line != "- nothing"] + epic_lines
    return left_out


def _fits(head: tuple[str, list[str]], budget: int, sections: dict, left: list[str]) -> bool:
    return len(_assemble(head, budget, budget, sections, left)) <= 4 * budget


def _add_landings(
    head: tuple[str, list[str]],
    budget: int,
    landings: list[dict],
    room: int,
    shown: dict[str, list[str]],
    left_lines: list[str],
) -> list[str]:
    """Adds the landings that fit to `shown` and returns the `Left out` lines,
    with a count of the other landings if that fits."""
    added: list[str] = []
    for f in landings:
        line = _full(f)
        more = {**shown, "fact": [*shown.get("fact", []), *added, line]}
        if len(line) + 1 > room or not _fits(head, budget, more, left_lines):
            break
        room -= len(line) + 1
        added.append(line)
    if added:
        shown["fact"] = [*shown.get("fact", []), *added]
    if rest := len(landings) - len(added):
        counted = [x for x in left_lines if x != "- nothing"]
        counted.append(f"- landings: {rest} not shown: search_memory")
        if _fits(head, budget, shown, counted):
            return counted
    return left_lines


def _settle(
    head: tuple[str, list[str]], budget: int, shown: dict, left: list[str]
) -> tuple[str, int]:
    """The pack whose header states its own size, and that size."""
    used = 0
    while True:
        pack = _assemble(head, used, budget, shown, left)
        if approx_tokens(pack) == used:
            return pack, used
        used = approx_tokens(pack)


def build(
    conn: Connection,
    *,
    budget: int,
    project: tuple[str, str] | None,
    epic: tuple[str, str] | None,
    story_text: str,
    notices: list[str],
    projects: list[tuple[str, str]],
    role: str,
    items: list[dict],
    coordinator_set: bool,
) -> tuple[str, int]:
    """`project` and `epic` are (id, name); `projects` is listed without a project.
    `items` are the project's my_work items; only a coordinator gets open ends.
    Returns the pack and its size in tokens."""
    project_id = project[0] if project else None
    epic_id = epic[0] if epic else None
    coordinator = role == "coordinator"
    facts, landings, others, epics = _select(conn, project_id, epic_id, coordinator, story_text)
    at = datetime.now(UTC)
    board = _board(conn, facts, items, at) if coordinator else []
    empty = not (facts or others or board or landings)
    head = _heading(project, epic, notices, projects, empty)
    no_coordinator = bool(coordinator and project and not coordinator_set)
    entries = _base_entries(facts, board, no_coordinator, at)
    extra = _epic_entries(conn, others, epics, at)
    everything = _left_out(facts, project_id, epic_id, len(board))
    shorts, floor = _minimum(
        head, budget, entries, everything, len(others), len(epics), project_id
    )
    allow, epic_room = _allowances(budget, shorts, floor, bool(others))
    shown, left, board_left, full_ids, spare, ends_cut, room = _fill_base(entries, allow)
    _fill_epics(extra, shorts, shown, full_ids, spare, ends_cut)
    left_out = _left_out(left, project_id, epic_id, board_left)
    left_lines = _left_lines(left_out, epics, full_ids, project_id, epic_room)
    left_lines = _add_landings(head, budget, landings, room, shown, left_lines)
    return _settle(head, budget, shown, left_lines)


def _block_line(f: dict) -> str:
    source = f["source"]
    said = memory.source_label(source, clean=flat)
    outside = " from outside," if f["trust"] == "outside" else ""
    line = (
        f"- {f['id']} [{f['kind']},{outside} {f['state']}, "
        f"last confirmed {f['confirmed_at'][:10]}] {flat(f['text'])}"
    )
    if why := flat(f.get("why") or "")[:BLOCK_WHY_CHARS]:
        line += f" Why: {why}"
    line += f" (source: {said})"
    line += _shortened(f)
    if f["state"] == "doubtful":
        line += f" Doubtful: {flat(f.get('doubt_reason') or '')[:BLOCK_WHY_CHARS]}"
    return line + _contradicts(f)


def prompt_block(
    conn: Connection,
    *,
    role: str,
    project_id: str | None,
    epic_id: str | None,
    story_text: str,
    cited: set[str],
) -> tuple[str, list[str], list[str]]:
    """The memory block of one story stage: (block or "", ids given, ids of
    owner rules that did not fit). A landing is in it only when cited."""
    facts = [
        f for f in select_facts(conn, project_id, epic_id) if not f["landing"] or f["id"] in cited
    ]
    scores = _scores(conn, facts, story_text)

    def group(f: dict) -> int | None:
        matches = scores.get(f["id"], 0) > 0
        if f["id"] in cited:
            return 0
        if f["kind"] == "owner_rule":
            return 1 if matches else 3
        if matches and f["kind"] == "lesson":
            return 2
        if matches or "pinned" in (f.get("tags") or []):
            return 4
        return None  # does not fit this story

    order = [kind for kind, _, _ in SECTIONS]
    eligible = [f for f in _rank(conn, facts, story_text, scores) if group(f) is not None]
    # stable: the ranking holds within a group, and within a kind of the rest
    eligible.sort(key=lambda f: (group(f), order.index(f["kind"]) if group(f) == 4 else 0))

    room = DEFAULT_BUDGETS[role] * 4 - len(BLOCK_HEADING) - len(BLOCK_CLOSING) - 1
    inside, outside, given, omitted = [], [], [], []
    for f in eligible:
        line = _block_line(f)
        if len(line) + 1 > room and f["kind"] == "owner_rule":
            line = _short(f).replace(f["id"], f"{f['id']} [owner_rule]", 1)
        if len(line) + 1 > room:
            if f["kind"] == "owner_rule":
                omitted.append(f["id"])
            continue
        room -= len(line) + 1
        (outside if f["trust"] == "outside" else inside).append(line)
        given.append(f["id"])
    if not given:
        return "", [], omitted
    return "\n".join([BLOCK_HEADING, *inside, *outside, BLOCK_CLOSING]), given, omitted
