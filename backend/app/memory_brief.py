"""The current project brief as memory candidates, and the owner's one check of
the rules among them (Postgres only). Brief versions are only read."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlmodel import Session

from . import memory, memory_batch
from .brief import _FENCE, _SECTION_HEADING, current_brief
from .guardrails import SECRET_PATTERNS, redact_secrets, secret_pattern_name
from .memory_models import memory_budgets, memory_facts
from .models import ProjectBriefVersion

UNPLACED_CHARS = 120
REPLACE_OVERLAP = 0.3  # Jaccard word overlap for "seems to replace"

_SUBHEADING = re.compile(r"^\s{0,3}#{3,6}(\s|$)")
_RULER = re.compile(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$")
_DEEP_FENCE = re.compile(r"^\s*(?:`{3,}[^`]*$|~~~)")  # a fence at any indent
_MARKER = re.compile(r"^(?:[-*+]|\d{1,9}[.)])(?:\s+|$)")
_PREFIX = re.compile(r"^(rule|non-goal|status|next):\s*", re.IGNORECASE)

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_DATE = re.compile(
    r"(?<![\d-])(?P<iso>\d{4}-\d{2}-\d{2})(?!\d)"
    r"|\b(?P<day>\d{1,2})\s+(?P<month>Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May"
    r"|June?|July?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\b"
    r"(?:\.?,?\s+(?P<year>20\d\d)(?!\d))?"
)
_QUOTED = re.compile(r'"([^"]*)"|“([^“”]*)”')


# -- splitter (pure) ---------------------------------------------------------


@dataclass
class Item:
    section: str
    kind: str
    tags: list[str]
    indent: int
    prefix: str = ""
    lines: list[int] = field(default_factory=list)  # 1-based
    parts: list[str] = field(default_factory=list)
    text: str = ""


def _kind(title: str) -> tuple[str, list[str]] | None:
    title = title.lower()
    if title == "owner rules":
        return "owner_rule", []
    if title == "non-goals":
        return "owner_rule", ["non-goal"]
    if title == "live state":
        return "fact", []
    if title.startswith("open threads"):
        return "open_point", []
    return None


def split(body: str) -> tuple[list[Item], list[tuple[int, str, str]]]:
    """(items, other lines). Every non-blank line is in exactly one item or is
    one (line, section, "hand" | "unplaced") entry."""
    items: list[Item] = []
    other: list[tuple[int, str, str]] = []
    section, found = "", None
    current: Item | None = None
    closers: tuple[re.Pattern, ...] = ()  # what closes the open fence
    blank = False

    def close() -> None:
        nonlocal current
        if current is not None:
            current.text = " ".join(" ".join(current.parts).split())
            if re.search(r"\w", current.text):
                items.append(current)
            else:
                other.extend((n, current.section, "unplaced") for n in current.lines)
        current = None

    def put(number: int) -> None:
        close()
        other.append((number, section, "unplaced" if found else "hand"))

    for number, line in enumerate((body or "").splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            blank = True
            continue
        after_blank, blank = blank, False
        if closers:
            if any(pattern.match(line) for pattern in closers):
                closers = ()
            put(number)
            continue
        if _FENCE.match(line):
            closers = (_FENCE,)
            put(number)
            continue
        if _DEEP_FENCE.match(line):
            closers = (_FENCE, _DEEP_FENCE)
            put(number)
            continue
        heading = _SECTION_HEADING.match(line)
        if heading or _SUBHEADING.match(line):
            close()
            if heading:
                title = (heading.group(2) or "").strip()
                found = _kind(title) if len(heading.group(1)) == 2 else None
                section = title
            other.append((number, section, "hand"))
            continue
        if not found or stripped.startswith("|") or _RULER.match(line):
            put(number)
            continue
        indent = len(line.expandtabs(4)) - len(line.expandtabs(4).lstrip())
        nested = current is not None and indent >= current.indent + 2
        marker = _MARKER.match(stripped)
        rest = stripped[marker.end() :] if marker else stripped
        prefix = _PREFIX.match(rest)
        if nested:
            current.parts.append(stripped)
        elif current is None or after_blank or marker or _PREFIX.match(stripped):
            close()
            current = Item(section, found[0], found[1], indent)
            if prefix:
                current.prefix = prefix[1].lower()
                rest = rest[prefix.end() :]
            current.parts.append(rest)
        else:
            current.parts.append(stripped)
        current.lines.append(number)
    close()
    return items, other


def secret_lines(body: str) -> set[int]:
    """The line numbers any SECRET_PATTERNS match in the whole body overlaps."""
    starts, offset = [], 0
    for line in body.splitlines(keepends=True):
        starts.append(offset)
        offset += len(line)
    found: set[int] = set()
    for pattern, _ in SECRET_PATTERNS:
        for match in pattern.finditer(body):
            found.update(
                number
                for number, start in enumerate(starts, start=1)
                if start < match.end()
                and (number == len(starts) or starts[number] > match.start())
            )
    return found


def first_date(value: str, latest: date) -> date | None:
    """The first date in `value` that is not after `latest`. Without a year it
    is the latest such day that is not after `latest`."""
    for match in _DATE.finditer(value):
        if match["iso"]:
            try:
                found = date.fromisoformat(match["iso"])
            except ValueError:
                continue
        else:
            month = _MONTHS.index(match["month"][:3].lower()) + 1
            if match["year"]:
                years = [int(match["year"])]
            else:
                years = range(latest.year, latest.year - 9, -1)  # 29 Feb
            found = None
            for year in years:
                try:
                    day = date(year, month, int(match["day"]))
                except ValueError:
                    continue
                if day <= latest:
                    found = day
                    break
        if found and found <= latest:
            return found
    return None


def quotes(value: str, owner_name: str) -> str | None:
    """The owner's quoted words: a guess, which the owner check settles."""
    names = "|".join(re.escape(n) for n in ("owner", owner_name.strip()) if n)
    named = re.search(rf"(?<!\w)(?:{names})(?!\w)", value, re.IGNORECASE)
    if not named:
        return None
    found = []
    for match in _QUOTED.finditer(value):
        words = (match[1] if match[1] is not None else match[2]).strip()
        if (
            named.end() <= match.start()
            and len(words.split()) >= 2
            and not value[: match.start()].rstrip().endswith("=")
        ):
            found.append(words)
    return " | ".join(found) or None


def is_incident(item: Item, quote: str | None) -> bool:
    if item.kind != "owner_rule" or item.tags or quote or item.prefix == "rule":
        return False
    start = item.text.lstrip("*_[( ")
    return bool(_DATE.match(start) or re.match(r"(INCIDENT|CORRECTION)\b", start))


def _normalised_hash(value: str) -> str:
    return hashlib.sha256(" ".join(value.split()).encode()).hexdigest()


# -- migration ---------------------------------------------------------------


def _utc_day(at: datetime) -> date:
    return (at.astimezone(UTC) if at.tzinfo else at).date()


def _first_versions(conn: Connection, project_id: str, texts: set[str]) -> dict[str, tuple]:
    """{item text: (version, day)} of the first version that holds it. One body
    in memory at a time."""
    c = ProjectBriefVersion
    versions = conn.execute(
        select(c.id, c.version, c.created_at)
        .where(c.project_id == project_id)
        .order_by(c.version)
    )
    found: dict[str, tuple] = {}
    missing = set(texts)
    for row_id, version, created_at in versions.all():
        if not missing:
            break
        body = conn.scalar(select(c.body).where(c.id == row_id))
        for text in missing & {item.text for item in split(body)[0]}:
            found[text] = (version, _utc_day(created_at))
            missing.discard(text)
    return found


def migrate(
    conn: Connection,
    *,
    project_id: str,
    by: str,
    role: str,
    apply: bool,
    extra_tokens: int | None,
    owner_name: str,
) -> dict:
    """Preview (only reads) or apply the current brief."""
    if apply:
        memory.lock_scope(conn, "project", project_id)
    with Session(bind=conn) as db:
        row = current_brief(db, project_id)
        if row is None:
            raise HTTPException(404, "this project has no brief")
        version, body = row.version, row.body
    items, other = split(body)
    secret = secret_lines(body)
    safe, skipped = [], {}

    def named(section: str) -> str:
        return "" if secret_pattern_name(section) else section

    for item in items:
        if secret.intersection(item.lines) or secret_pattern_name(item.text):
            skipped.update(dict.fromkeys(item.lines, named(item.section)))
        else:
            safe.append(item)
    hand, unplaced = 0, []
    source_lines = body.splitlines()
    for number, section, what in sorted(other):
        if number in secret:
            skipped[number] = named(section)
        elif what == "hand":
            hand += 1
        else:
            text = redact_secrets(source_lines[number - 1].strip())[:UNPLACED_CHARS]
            unplaced.append({"section": named(section), "line": number, "text": text})
    unique: dict[tuple[str, str], Item] = {}
    for item in safe:
        unique.setdefault((item.kind, _normalised_hash(item.text)), item)
    fact_lines = sum(len(item.lines) for item in safe)
    result = {
        "version": version,
        "lines": {
            "total": sum(1 for line in source_lines if line.strip()),
            "fact": fact_lines,
            "hand_written": hand,
            "skipped": len(skipped),
            "not_placed": len(unplaced),
        },
        "facts": {
            "owner_rule": 0,
            "fact": 0,
            "open_point": 0,
            **Counter(kind for kind, _ in unique),
        },
        "duplicates": len(safe) - len(unique),
        "skipped": [{"section": s, "line": n} for n, s in sorted(skipped.items())],
        "not_placed": unplaced,
    }
    if not apply:
        return result
    first = _first_versions(conn, project_id, {item.text for item in unique.values()})

    added = 0
    for (kind, digest), item in unique.items():
        _, seen = first[item.text]
        day = (first_date(item.text, seen) or seen).isoformat()
        quote = quotes(item.text, owner_name)
        section = named(item.section)
        doc = {
            "text": item.text[: memory.TEXT_LIMIT],
            "why": "",
            "words": "",
            "source": {
                "type": "brief",
                "id": project_id,
                "version": version,
                "section": section,
                "line": item.lines[0],
                "quote": quote,
                "date": day,
            },
            "valid_from": day,
        }
        if len(item.text) > memory.TEXT_LIMIT:
            doc["full_text"] = item.text
        added += memory.capture(
            conn,
            f"brief:{project_id}:{kind}:{digest}",
            "brief",
            fact={
                "scope": "project",
                "project_id": project_id,
                "epic_id": None,
                "kind": kind,
                "doc": doc,
            },
            tags=item.tags + ["incident"] * is_incident(item, quote),
            by=by,
            role=role,
        )
    budget = _grant(conn, project_id, version, extra_tokens, by, role)
    return {**result, "added": added, "existing": len(unique) - added, "budget": budget}


def _grant(
    conn: Connection, project_id: str, version: int, tokens: int | None, by: str, role: str
) -> dict | None:
    """At most one extra batch budget per brief version; a repeat returns it."""
    if tokens:
        conn.execute(
            pg_insert(memory_budgets)
            .values(
                project_id=project_id,
                version=version,
                tokens=tokens,
                by=by,
                role=role,
                at=memory_batch.now(),  # the clock that reads the grant's week
            )
            .on_conflict_do_nothing()
        )
    c = memory_budgets.c
    query = select(memory_budgets).where(c.project_id == project_id, c.version == version)
    row = conn.execute(query).mappings().first()
    return {**row, "at": row["at"].astimezone(UTC).isoformat()} if row else None


# -- the owner's check -------------------------------------------------------


def _full_text(fact: dict) -> str:
    return fact["doc"].get("full_text") or fact["doc"]["text"]


def _listed(conn: Connection, project_id: str, *, lock: bool = False) -> tuple[list[dict], str]:
    """(the project's brief rule candidates, list id)."""
    c = memory_facts.c
    query = (
        select(memory_facts)
        .where(
            c.scope == "project",
            c.project_id == project_id,
            c.kind == "owner_rule",
            c.state == "candidate",
            c.doc["source"]["type"].astext == "brief",
        )
        .order_by(c.id)
    )
    if lock:
        query = query.with_for_update()
    rows = [dict(row) for row in conn.execute(query).mappings()]
    stamps = [[r["id"], r["updated_at"].astimezone(UTC).isoformat()] for r in rows]
    return rows, hashlib.sha256(json.dumps(stamps).encode()).hexdigest()[:16]


def _replaced_by(rule: dict, older: list[dict]) -> str | None:
    """The older rule with the highest word overlap: a hint, it changes nothing."""
    words = set(memory.split_words(_full_text(rule)))
    best, best_overlap = None, 0.0
    for other in older:
        if other["doc"]["valid_from"] >= rule["doc"]["valid_from"]:
            continue
        theirs = set(memory.split_words(_full_text(other)))
        overlap = memory.word_overlap(words, theirs)
        if overlap >= REPLACE_OVERLAP and overlap > best_overlap:
            best, best_overlap = other["id"], overlap
    return best


def owner_rules(conn: Connection, project_id: str) -> dict:
    rows, list_id = _listed(conn, project_id)
    c = memory_facts.c
    current = conn.execute(
        select(memory_facts).where(
            (c.scope == "general") | (c.project_id == project_id),
            c.kind == "owner_rule",
            c.state == "current",
        )
    ).mappings()
    older = rows + [dict(row) for row in current]
    rows.sort(key=lambda r: (r["doc"]["source"]["line"], r["id"]))
    rows.sort(key=lambda r: r["doc"]["valid_from"], reverse=True)  # stable
    parts: dict[str, list[str]] = {"Rules": [], "Incident reports": []}
    unquoted = 0
    for rule in rows:
        doc = rule["doc"]
        quote = doc["source"]["quote"]
        unquoted += not quote
        replaces = _replaced_by(rule, older)
        line = (
            f"- {rule['id']}"
            + (" [non-goal]" if "non-goal" in doc["tags"] else "")
            + f" {doc['valid_from']}: {_full_text(rule)}"
            + (f' | owner: "{quote}"' if quote else " | no quote found")
            + (f" | seems to replace {replaces}" if replaces else "")
        )
        parts["Incident reports" if "incident" in doc["tags"] else "Rules"].append(line)
    markdown = "\n\n".join(
        f"## {title}\n\n" + ("\n".join(lines) or "none") for title, lines in parts.items()
    )
    return {
        "markdown": markdown,
        "list_id": list_id,
        "counts": {
            "rules": len(parts["Rules"]),
            "incidents": len(parts["Incident reports"]),
            "no_quote": unquoted,
        },
    }


def accept_owner_rules(
    conn: Connection,
    *,
    project_id: str,
    by: str,
    role: str,
    list_id: str,
    quote: str,
    day: str,
    exceptions: list[str],
    also_accept: list[str],
) -> dict:
    memory.lock_scope(conn, "project", project_id)
    rows, listed_id = _listed(conn, project_id, lock=True)
    if list_id != listed_id:
        raise HTTPException(409, "the list changed: read it again and repeat the owner's check")
    if {*exceptions, *also_accept} - {r["id"] for r in rows}:
        raise HTTPException(422, "exceptions and also_accept take only ids on the list")
    accepted, left = [], []
    for rule in rows:
        wanted = "incident" not in rule["doc"]["tags"] or rule["id"] in also_accept
        if not wanted or rule["id"] in exceptions:
            left.append(rule["id"])
            continue
        doc = {"trust": "owner", "confirmed_at": datetime.now(UTC).isoformat()}
        if not rule["doc"]["source"]["quote"]:
            doc["source"] = {**rule["doc"]["source"], "quote": quote, "date": day}
        memory.save_fact(
            conn,
            "accept",
            rule,
            by,
            role,
            state="current",
            doc=doc,
            owner={"quote": quote, "date": day},
        )
        accepted.append(rule["id"])
    return {"accepted": accepted, "left": left}
