"""Memory rules and search. Postgres only; the router refuses other engines."""

import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

from fastapi import HTTPException
from psycopg.errors import QueryCanceled
from sqlalchemy import cast, func, insert, literal, select, text, update
from sqlalchemy.dialects.postgresql import REGCONFIG
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError

from .memory_models import memory_facts, memory_log
from .models import EpicProject, Project

STATEMENT_TIMEOUT_MS = 2000
SIMILAR_OVERLAP = 0.5  # Jaccard word overlap
MAX_SIMILAR = 5
RRF_K = 60
LIVE_STATES = ("current", "doubtful", "candidate")
STATE_ORDER = {"current": 0, "doubtful": 1, "candidate": 2, "replaced": 3, "retired": 3}
# action -> (states it applies to, resulting state; None = read from the log)
TRANSITIONS = {
    "accept": (("candidate",), "current"),
    "confirm": (("current", "doubtful"), "current"),
    "doubt": (("current",), "doubtful"),
    "retire": (LIVE_STATES, "retired"),
    "restore": (("retired",), None),
}


@contextmanager
def transaction(engine: Engine) -> Iterator[Connection]:
    """One transaction with a local statement timeout; a cancelled query is a 503."""
    try:
        with engine.begin() as conn:
            conn.execute(
                text("SELECT set_config('statement_timeout', :ms, true)"),
                {"ms": str(STATEMENT_TIMEOUT_MS)},
            )
            yield conn
    except OperationalError as e:
        if not isinstance(e.orig, QueryCanceled):
            raise
        raise HTTPException(status_code=503, detail="memory query timed out") from None


def _words(value: str) -> list[str]:
    return re.findall(r"\w+", value.casefold())


def _is_privileged(
    conn: Connection,
    role: str,
    by: str,
    scope: str,
    project_id: str | None,
    epic_id: str | None,
) -> bool:
    """A human, or `by` naming a coordinator for the scope. `legacy` is an
    agent here: otherwise any MCP session could write owner rules."""
    if role == "human":
        return True
    query = select(Project.coordinator)
    if scope == "project":
        query = query.where(Project.id == project_id)
    elif scope == "epic":
        linked = select(EpicProject.project_id).where(EpicProject.epic_id == epic_id)
        query = query.where(Project.id.in_(linked))
    else:
        query = query.where(Project.enabled)
    declared = by.strip().casefold()
    return any((c or "").strip().casefold() == declared for c in conn.scalars(query))


def _snapshot(fact: dict) -> dict:
    return {"kind": fact["kind"], "state": fact["state"], "doc": fact["doc"]}


def _log(conn, action, before, after, by, role, reason=None, owner=None) -> None:
    after_doc = _snapshot(after)
    if owner:
        after_doc["owner"] = owner
    conn.execute(
        insert(memory_log).values(
            fact_id=after["id"],
            action=action,
            before=_snapshot(before) if before else None,
            after=after_doc,
            by=by,
            role=role,
            reason=reason,
            at=after["updated_at"],
        )
    )


def _save(conn, action, fact, by, role, *, state=None, doc=None, reason=None, owner=None) -> dict:
    """Update one fact and log it."""
    changed = {
        **fact,
        "state": state or fact["state"],
        "doc": {**fact["doc"], **(doc or {})},
        "updated_at": datetime.now(UTC),
    }
    conn.execute(
        update(memory_facts)
        .where(memory_facts.c.id == fact["id"])
        .values({k: changed[k] for k in ("state", "doc", "updated_at")})
    )
    _log(conn, action, fact, changed, by, role, reason, owner)
    return changed


def present(fact) -> dict:
    doc = fact["doc"]
    confirmed = datetime.fromisoformat(doc["confirmed_at"])
    state = fact["state"]
    if state == "replaced":
        state = f"replaced by {doc['replaced_by']}"
    return {
        **doc,
        "id": fact["id"],
        "kind": fact["kind"],
        "scope": fact["scope"],
        "project_id": fact["project_id"],
        "epic_id": fact["epic_id"],
        "state": state,
        "age_days": (datetime.now(UTC) - confirmed).days,
    }


def remember(
    conn: Connection,
    *,
    role: str,
    by: str,
    kind: str,
    scope: str,
    project_id: str | None,
    epic_id: str | None,
    doc: dict,
    relation: str | None,
) -> tuple[str, dict]:
    """Store a fact, or renew the one it repeats. Returns ("created" | "renewed", fact)."""
    privileged = _is_privileged(conn, role, by, scope, project_id, epic_id)
    trust = doc["trust"]
    if kind == "owner_rule":
        source = doc["source"]
        if not (source["quote"] or "").strip() or not source["date"]:
            raise HTTPException(422, "an owner_rule needs the owner's quote and date")
        if trust == "outside":
            raise HTTPException(422, "a fact with trust outside can never be an owner_rule")
        if not privileged:
            raise HTTPException(403, "an owner_rule needs a human or a coordinator as writer")
    if trust is None:
        if kind == "owner_rule" or role == "human":
            trust = "owner"
        else:
            trust = "coordinator" if privileged else "pipeline"
    elif not privileged and trust not in ("pipeline", "outside"):
        raise HTTPException(403, "agents may only write trust pipeline or outside")

    # one writer per scope at a time, so parallel writes cannot add a fact twice
    conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"memory:{scope}:{project_id or epic_id or ''}"},
    )
    query = (
        select(memory_facts)
        .where(
            memory_facts.c.scope == scope,
            memory_facts.c.project_id.is_not_distinct_from(project_id),
            memory_facts.c.epic_id.is_not_distinct_from(epic_id),
            memory_facts.c.state.in_(LIVE_STATES),
        )
        .order_by(memory_facts.c.created_at, memory_facts.c.id)
        .with_for_update()
    )
    live = [dict(row) for row in conn.execute(query).mappings()]
    now = datetime.now(UTC)

    def renew(fact: dict) -> tuple[str, dict]:
        renewed = _save(conn, "renew", fact, by, role, doc={"confirmed_at": now.isoformat()})
        return "renewed", present(renewed)

    replaced = None
    if relation and relation.startswith("replaces:"):
        wanted = relation.removeprefix("replaces:")
        replaced = next((f for f in live if f["id"] == wanted), None)
        if replaced is None:
            raise HTTPException(422, "replaces needs a live fact in the same scope")
        if not privileged and replaced["state"] != "candidate":
            raise HTTPException(403, "agents may replace only candidates")
        if replaced["kind"] == "owner_rule" and kind != "owner_rule":
            raise HTTPException(422, "an owner_rule can be replaced only by an owner_rule")
    else:
        new_words = _words(doc["text"])
        equal, similar = [], []
        for fact in live:
            old_words = _words(fact["doc"]["text"])
            both = set(new_words) | set(old_words)
            overlap = len(set(new_words) & set(old_words)) / len(both)
            if old_words == new_words:
                if fact["kind"] == kind:
                    equal.append(fact)
                similar.append((1.0, fact))
            elif overlap >= SIMILAR_OVERLAP:
                similar.append((overlap, fact))
        similar.sort(key=lambda pair: -pair[0])
        if equal:
            return renew(equal[0])
        if relation == "same":
            if not similar:
                raise HTTPException(422, "relation same: there is no similar fact to renew")
            fact = similar[0][1]
            if fact["kind"] == "owner_rule" and not privileged:
                raise HTTPException(403, "renewing an owner_rule needs a human or a coordinator")
            return renew(fact)
        if similar and relation != "addition":
            raise HTTPException(
                409,
                {
                    "message": "similar facts exist: repeat with relation same, addition "
                    "or replaces:<id>",
                    "facts": [
                        {
                            "id": f["id"],
                            "text": f["doc"]["text"],
                            "kind": f["kind"],
                            "state": f["state"],
                            "overlap": round(overlap, 2),
                        }
                        for overlap, f in similar[:MAX_SIMILAR]
                    ],
                },
            )

    fact = {
        "id": f"m-{secrets.token_hex(6)}",
        "scope": scope,
        "project_id": project_id,
        "epic_id": epic_id,
        "kind": kind,
        "state": "current" if privileged else "candidate",
        "doc": {
            **doc,
            "trust": trust,
            "valid_from": doc["valid_from"] or now.date().isoformat(),
            "confirmed_at": now.isoformat(),
            "replaced_by": None,
            "doubt_reason": None,
        },
        "created_at": now,
        "updated_at": now,
    }
    conn.execute(insert(memory_facts).values(fact))
    _log(conn, "create", None, fact, by, role)
    if replaced:
        _save(
            conn,
            "replace",
            replaced,
            by,
            role,
            state="replaced",
            doc={"replaced_by": fact["id"]},
        )
    return "created", present(fact)


def set_state(
    conn: Connection,
    fact_id: str,
    *,
    role: str,
    action: str,
    by: str,
    reason: str,
    quote: str | None,
    date: str | None,
) -> dict:
    query = select(memory_facts).where(memory_facts.c.id == fact_id).with_for_update()
    row = conn.execute(query).mappings().first()
    if row is None:
        raise HTTPException(404, "fact not found")
    fact = dict(row)
    any_agent = action == "retire" and fact["state"] == "candidate"
    if not any_agent and not _is_privileged(
        conn, role, by, fact["scope"], fact["project_id"], fact["epic_id"]
    ):
        raise HTTPException(403, f"{action} needs a human or a coordinator")
    sources, target = TRANSITIONS[action]
    if fact["state"] not in sources:
        raise HTTPException(409, f"cannot {action} a {fact['state']} fact")
    owner = None
    if fact["kind"] == "owner_rule" and action in ("retire", "restore"):
        if not (quote or "").strip() or not date:
            raise HTTPException(422, f"{action} of an owner_rule needs the owner's quote and date")
        owner = {"quote": quote, "date": date}
    doc = {}
    if action == "confirm":
        doc = {"confirmed_at": datetime.now(UTC).isoformat(), "doubt_reason": None}
    elif action == "doubt":
        doc = {"doubt_reason": reason}
    elif action == "restore":
        retired = conn.scalar(
            select(memory_log.c.before)
            .where(memory_log.c.fact_id == fact_id, memory_log.c.action == "retire")
            .order_by(memory_log.c.id.desc())
            .limit(1)
        )
        target = retired["state"]
    changed = _save(
        conn, action, fact, by, role, state=target, doc=doc, reason=reason, owner=owner
    )
    return present(changed)


def get_with_history(conn: Connection, fact_id: str) -> dict:
    query = select(memory_facts).where(memory_facts.c.id == fact_id)
    row = conn.execute(query).mappings().first()
    if row is None:
        raise HTTPException(404, "fact not found")
    log = conn.execute(
        select(memory_log).where(memory_log.c.fact_id == fact_id).order_by(memory_log.c.id)
    ).mappings()
    return {**present(row), "history": [dict(entry) for entry in log]}


def _search_words(conn: Connection, phrasing: str) -> list[str]:
    """The phrasing's words without the stop words of either language (the shared
    tsv keeps Dutch stop words as English terms); all of them if none remain."""
    words = _words(phrasing)
    kept = conn.scalars(
        text(
            "SELECT w FROM unnest(CAST(:words AS text[])) AS w "
            "WHERE numnode(plainto_tsquery('english', w)) > 0 "
            "AND numnode(plainto_tsquery('dutch', w)) > 0"
        ),
        {"words": words},
    ).all()
    return list(kept) or words


def search(conn: Connection, phrasings: list[str], filters: list, limit: int) -> list[dict]:
    """Rank per phrasing and configuration, combine by reciprocal rank, order by
    state group then score, and only then cut to `limit`."""
    scores: dict[str, float] = {}
    for phrasing in phrasings:
        words = _search_words(conn, phrasing)
        if not words:
            continue
        for config in ("english", "dutch"):
            regconfig = cast(literal(config), REGCONFIG)
            tsquery = func.plainto_tsquery(regconfig, words[0])
            for word in words[1:]:
                tsquery = tsquery.op("||")(func.plainto_tsquery(regconfig, word))
            ranked = conn.scalars(
                select(memory_facts.c.id)
                .where(memory_facts.c.tsv.op("@@")(tsquery), *filters)
                .order_by(func.ts_rank(memory_facts.c.tsv, tsquery).desc(), memory_facts.c.id)
            )
            for rank, fact_id in enumerate(ranked, start=1):
                scores[fact_id] = scores.get(fact_id, 0.0) + 1 / (RRF_K + rank)
    if not scores:
        return []
    rows = conn.execute(select(memory_facts).where(memory_facts.c.id.in_(scores))).mappings()
    hits = sorted(rows, key=lambda r: (STATE_ORDER[r["state"]], -scores[r["id"]], r["id"]))
    keys = ("id", "kind", "scope", "text", "why", "source", "trust", "state")
    keys += ("confirmed_at", "age_days")
    return [{k: fact[k] for k in keys} for fact in map(present, hits[:limit])]
