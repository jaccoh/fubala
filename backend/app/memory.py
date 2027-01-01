"""Memory rules and search. Postgres only; the router refuses other engines."""

import math
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

from fastapi import HTTPException
from psycopg.errors import QueryCanceled
from sqlalchemy import (
    Float,
    and_,
    case,
    cast,
    exists,
    func,
    insert,
    literal,
    or_,
    select,
    text,
    tuple_,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import REGCONFIG
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError

from . import memory_contradictions, memory_sources
from .guardrails import redact_secrets
from .memory_index import source_body
from .memory_models import (
    memory_captures,
    memory_facts,
    memory_log,
    memory_texts,
    memory_uses,
)
from .models import EpicProject, Project, Story

STATEMENT_TIMEOUT_MS = 2000
SIMILAR_OVERLAP = 0.5  # Jaccard word overlap
MAX_SIMILAR = 5
CURRENT_FACTOR = 1.1  # a checked current fact that is not a landing
TITLE_WORDS = 40  # a fact this short counts as its own title
UNCONFIRMED_DAYS = 180  # for facts whose source Fubala cannot check
TEXT_RANKED = 200  # stories and briefs kept per query: common words match thousands
SNIPPET_CHARS = 240
# a story may have moved since it was indexed, so its own row decides
TEXT_PROJECT = case(
    (memory_texts.c.source_type == "brief", memory_texts.c.project_id),
    else_=Story.project_id,
)
# a landing is what the capture ledger says it is, never what the text says
IS_LANDING = exists().where(
    memory_captures.c.fact_id == memory_facts.c.id, memory_captures.c.moment == "landed"
)
# something other than a capture or a repeat happened to the fact
PROCESSED = exists().where(
    memory_log.c.fact_id == memory_facts.c.id,
    memory_log.c.action.not_in(("create", "renew")),
)
LIVE_STATES = ("current", "doubtful", "candidate")
STATE_ORDER = {"current": 0, "doubtful": 1, "candidate": 2, "replaced": 3, "retired": 3}
FACT_COLUMNS = tuple(col for col in memory_facts.c if col.name != "tsv")
ACCEPTED_STATES = ("current", "doubtful")  # LIVE_STATES without the candidates
UNSTORABLE = re.compile("[\x00\ud800-\udfff]")  # NUL and surrogates: Postgres refuses them
TEXT_LIMIT = 400  # characters of a fact's text
# action -> (states it applies to, resulting state; None = read from the log)
TRANSITIONS = {
    "accept": (("candidate",), "current"),
    "confirm": (ACCEPTED_STATES, "current"),
    "doubt": (("current",), "doubtful"),
    "retire": (LIVE_STATES, "retired"),
    # a live fact only when a model shortened it
    "restore": (("retired", "replaced", *LIVE_STATES), None),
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


def split_words(value: str) -> list[str]:
    return re.findall(r"\w+", value.casefold())


def word_overlap(a: set[str], b: set[str]) -> float:
    """Shared words divided by all words. Two empty sets are not guarded
    against (ZeroDivisionError): each caller keeps its own handling."""
    return len(a & b) / len(a | b)


def source_label(source: dict, *, clean=str, dated: bool = True) -> str:
    """`type id, date` of a source; `clean` is applied to each part."""
    said = " ".join(clean(source[k]) for k in ("type", "id") if source.get(k))
    if dated and source.get("date"):
        said += f", {clean(source['date'])}"
    return said


def is_privileged(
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


def log_change(conn, action, before, after, by, role, reason=None, owner=None) -> None:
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


def save_fact(
    conn, action, fact, by, role, *, state=None, kind=None, doc=None, reason=None, owner=None
) -> dict:
    """Update one fact and log it."""
    changed = {
        **fact,
        "kind": kind or fact["kind"],
        "state": state or fact["state"],
        "doc": {**fact["doc"], **(doc or {})},
        "updated_at": datetime.now(UTC),
    }
    conn.execute(
        update(memory_facts)
        .where(memory_facts.c.id == fact["id"])
        .values({k: changed[k] for k in ("kind", "state", "doc", "updated_at")})
    )
    log_change(conn, action, fact, changed, by, role, reason, owner)
    if changed["state"] in ("replaced", "retired") and changed["state"] != fact["state"]:
        memory_contradictions.on_gone(conn, changed, by, role, reason)
    return changed


def lock_scope(conn: Connection, scope: str, owner_id: str | None) -> None:
    """One writer per scope at a time, until the transaction ends."""
    conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"memory:{scope}:{owner_id or ''}"},
    )


def present(fact) -> dict:
    doc = fact["doc"]
    confirmed = datetime.fromisoformat(doc["confirmed_at"])
    state = fact["state"]
    if state == "replaced":
        state = f"replaced by {doc['replaced_by']}"
    age_days = (datetime.now(UTC) - confirmed).days
    unconfirmed = None
    checked = memory_sources.fubala_source(doc.get("source") or {})
    if not checked and age_days > UNCONFIRMED_DAYS:
        unconfirmed = f"not confirmed since {confirmed.date().isoformat()}"
    return {
        **doc,
        "id": fact["id"],
        "kind": fact["kind"],
        "scope": fact["scope"],
        "project_id": fact["project_id"],
        "epic_id": fact["epic_id"],
        "state": state,
        "age_days": age_days,
        "not_confirmed": unconfirmed,
        **({"label": "not yet checked"} if state == "candidate" else {}),
    }


def capture(
    conn: Connection,
    event_key: str,
    moment: str,
    *,
    fact: dict | None = None,
    skipped: str | None = None,
    tags: list[str] | None = None,
    by: str = "memory-capture",
    role: str = "agent",
) -> bool:
    """Ledger one event and store its fact, current for a landing, else a
    candidate; False when already ledgered.
    No similarity check: repeats stay separate, to be counted later."""
    now = datetime.now(UTC)
    fact_id = f"m-{secrets.token_hex(6)}" if fact else None
    inserted = conn.execute(
        pg_insert(memory_captures)
        .values(event_key=event_key, moment=moment, fact_id=fact_id, skipped=skipped, at=now)
        .on_conflict_do_nothing()
        .returning(memory_captures.c.event_key)
    ).first()
    if inserted is None:
        return False
    if fact:
        stored = {
            **fact,
            "id": fact_id,
            "state": "current" if moment == "landed" else "candidate",
            "doc": {
                **fact["doc"],
                "trust": "pipeline",
                "carried_by": None,
                "tags": tags or [],
                "confirmed_at": now.isoformat(),
                "replaced_by": None,
                "doubt_reason": None,
            },
            "created_at": now,
            "updated_at": now,
        }
        conn.execute(insert(memory_facts).values(stored))
        log_change(conn, "create", None, stored, by, role)
    return True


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
    privileged = is_privileged(conn, role, by, scope, project_id, epic_id)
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

    # so parallel writes cannot add a fact twice
    lock_scope(conn, scope, project_id or epic_id)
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
        renewed = save_fact(conn, "renew", fact, by, role, doc={"confirmed_at": now.isoformat()})
        return "renewed", present(renewed)

    contradicted = None
    if relation and relation.startswith("contradicts:"):
        contradicted = lock_fact(conn, relation.removeprefix("contradicts:"))
        if (
            contradicted is None
            or contradicted["state"] not in LIVE_STATES
            or (
                "general" not in (scope, contradicted["scope"])
                and (scope, project_id, epic_id)
                != tuple(contradicted[k] for k in ("scope", "project_id", "epic_id"))
            )
        ):
            raise HTTPException(
                422, "contradicts needs a live fact in the same scope, or one side general"
            )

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
        new_words = split_words(doc["text"])
        equal, similar = [], []
        for fact in live:
            old_words = split_words(fact["doc"]["text"])
            overlap = word_overlap(set(new_words), set(old_words))
            if old_words == new_words:
                if fact["kind"] == kind:
                    equal.append(fact)
                similar.append((1.0, fact))
            elif overlap >= SIMILAR_OVERLAP:
                similar.append((overlap, fact))
        similar.sort(key=lambda pair: -pair[0])
        if equal and contradicted:
            if equal[0]["id"] == contradicted["id"]:
                raise HTTPException(422, "a fact cannot contradict itself")
            doc = {"confirmed_at": now.isoformat()}
            renewed = save_fact(conn, "renew", equal[0], by, role, doc=doc)
            memory_contradictions.report(conn, renewed, contradicted, by, role)
            return "renewed", present(renewed)
        if equal:
            return renew(equal[0])
        if relation == "same":
            if not similar:
                raise HTTPException(422, "relation same: there is no similar fact to renew")
            fact = similar[0][1]
            if fact["kind"] == "owner_rule" and not privileged:
                raise HTTPException(403, "renewing an owner_rule needs a human or a coordinator")
            return renew(fact)
        if similar and relation != "addition" and not contradicted:
            raise HTTPException(
                409,
                {
                    "message": "similar facts exist: repeat with relation same, addition, "
                    "replaces:<id> or contradicts:<id>",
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
    log_change(conn, "create", None, fact, by, role)
    if replaced:
        save_fact(
            conn,
            "replace",
            replaced,
            by,
            role,
            state="replaced",
            doc={"replaced_by": fact["id"]},
        )
    if contradicted:
        memory_contradictions.report(conn, fact, contradicted, by, role)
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
    fact = lock_fact(conn, fact_id)
    if fact is None:
        raise HTTPException(404, "fact not found")
    any_agent = action == "retire" and fact["state"] == "candidate"
    if not any_agent and not is_privileged(
        conn, role, by, fact["scope"], fact["project_id"], fact["epic_id"]
    ):
        raise HTTPException(403, f"{action} needs a human or a coordinator")
    sources, target = TRANSITIONS[action]
    unshorten = action == "restore" and fact["state"] in LIVE_STATES
    if fact["state"] not in sources or (unshorten and not fact["doc"].get("shortened_by")):
        raise HTTPException(409, f"cannot {action} a {fact['state']} fact")
    if action in ("accept", "confirm"):
        memory_contradictions.guard(conn, fact)
    owner = None
    if fact["kind"] == "owner_rule" and action in ("retire", "restore"):
        if not (quote or "").strip() or not date:
            raise HTTPException(422, f"{action} of an owner_rule needs the owner's quote and date")
        owner = {"quote": quote, "date": date}
    doc = {}
    if action == "confirm":
        settled = [*(fact["doc"].get("settled_causes") or [])]
        settled += fact["doc"].get("doubt_causes") or []
        doc = {
            "confirmed_at": datetime.now(UTC).isoformat(),
            "doubt_reason": None,
            "source_note": None,
            "doubt_causes": [],
            "settled_causes": list(dict.fromkeys(settled)),
        }
    elif action == "doubt":
        doc = {"doubt_reason": reason}
    elif unshorten:
        return present(_unshorten(conn, fact, by, role, reason))
    elif action == "restore":
        replaced = fact["state"] == "replaced"
        actions = ("replace", "merge") if replaced else ("retire",)
        target = _before(conn, fact_id, *actions)["state"]
        if replaced:
            doc = {"replaced_by": None}
            _unmerge(conn, fact, by, role, reason)
    changed = save_fact(
        conn, action, fact, by, role, state=target, doc=doc, reason=reason, owner=owner
    )
    if action == "accept" and changed["kind"] == "owner_rule":
        memory_contradictions.reapply(conn, changed, by, role)
    return present(changed)


def _before(conn: Connection, fact_id: str, *actions: str) -> dict:
    """The fact as it was before its last change of one of these `actions`."""
    return conn.scalar(
        select(memory_log.c.before)
        .where(memory_log.c.fact_id == fact_id, memory_log.c.action.in_(actions))
        .order_by(memory_log.c.id.desc())
        .limit(1)
    )


def lock_fact(conn: Connection, fact_id: str) -> dict | None:
    query = select(memory_facts).where(memory_facts.c.id == fact_id).with_for_update()
    row = conn.execute(query).mappings().first()
    return dict(row) if row else None


def _unmerge(conn: Connection, fact: dict, by: str, role: str, reason: str) -> None:
    """Take a merged fact's source off the fact it went into."""
    target = lock_fact(conn, fact["doc"]["replaced_by"])
    if target is None:
        return
    sources = target["doc"].get("sources") or []
    kept = [s for s in sources if s.get("candidate") != fact["id"]]
    if len(kept) != len(sources):
        save_fact(conn, "unmerge", target, by, role, doc={"sources": kept}, reason=reason)


def _unshorten(conn: Connection, fact: dict, by: str, role: str, reason: str) -> dict:
    """A shortened fact back to the candidate it was, and what it replaced back
    too, so one of the two is always current."""
    old = _before(conn, fact["id"], "shorten")
    doc = {key: old["doc"].get(key, "") for key in ("text", "why", "words")}
    changed = save_fact(
        conn,
        "restore",
        fact,
        by,
        role,
        state="candidate",
        kind=old["kind"],
        doc={**doc, "shortened_by": None, "doubt_reason": None},
        reason=reason,
    )
    # only what it replaced since it was last shortened
    shortened = select(func.max(memory_log.c.id)).where(
        memory_log.c.fact_id == fact["id"], memory_log.c.action == "shorten"
    )
    replaced = conn.scalars(
        select(memory_log.c.fact_id).where(
            memory_log.c.id > shortened.scalar_subquery(),
            memory_log.c.action == "replace",
            memory_log.c.after["doc"]["replaced_by"].astext == fact["id"],
        )
    ).all()
    for fact_id in replaced:
        target = lock_fact(conn, fact_id)
        if target["state"] == "replaced" and target["doc"]["replaced_by"] == fact["id"]:
            save_fact(
                conn,
                "restore",
                target,
                by,
                role,
                state=_before(conn, fact_id, "replace")["state"],
                doc={"replaced_by": None},
                reason=reason,
            )
    return changed


def facts_in_scope(
    conn: Connection, ids: list[str], project_id: str | None, epic_id: str | None
) -> dict[str, dict]:
    """The rows of `ids` that are in the story's scope, locked for this transaction."""
    c = memory_facts.c
    scopes = [c.scope == "general"]
    if project_id:
        scopes.append((c.scope == "project") & (c.project_id == project_id))
    if epic_id:
        scopes.append((c.scope == "epic") & (c.epic_id == epic_id))
    query = select(memory_facts).where(c.id.in_(ids), or_(*scopes)).order_by(c.id)
    return {row["id"]: dict(row) for row in conn.execute(query.with_for_update()).mappings()}


def record_use(conn: Connection, event: str, fact_id: str, story_id: str, role: str) -> bool:
    """False when this stage already recorded it."""
    query = pg_insert(memory_uses).values(
        event=event, fact_id=fact_id, story_id=story_id, role=role, at=datetime.now(UTC)
    )
    query = query.on_conflict_do_nothing().returning(memory_uses.c.id)
    return conn.execute(query).first() is not None


def mark_wrong(conn: Connection, fact: dict, reason: str, role: str) -> None:
    """A stage called a current fact wrong: doubtful until someone confirms it.
    Not `set_state`, which only lets a human or coordinator doubt."""
    save_fact(
        conn,
        "doubt",
        fact,
        "fubala",
        role,
        state="doubtful",
        doc={"doubt_reason": reason},
        reason=reason,
    )


def get_with_history(conn: Connection, fact_id: str) -> dict:
    query = select(memory_facts).where(memory_facts.c.id == fact_id)
    row = conn.execute(query).mappings().first()
    if row is None:
        raise HTTPException(404, "fact not found")
    log = conn.execute(
        select(memory_log).where(memory_log.c.fact_id == fact_id).order_by(memory_log.c.id)
    ).mappings()
    history = [dict(entry) for entry in log]
    fact = {**present(row), "history": history}
    if fact.get("shortened_by"):
        shortened = [entry for entry in history if entry["action"] == "shorten"]
        fact["original"] = shortened[-1]["before"]["doc"]["text"]
    return fact


def search_words(conn: Connection, phrasing: str) -> list[str]:
    """The phrasing's words without the stop words of either language (the shared
    tsv keeps Dutch stop words as English terms); all of them if none remain."""
    words = split_words(phrasing)
    kept = conn.scalars(
        text(
            "SELECT w FROM unnest(CAST(:words AS text[])) AS w "
            "WHERE numnode(plainto_tsquery('english', w)) > 0 "
            "AND numnode(plainto_tsquery('dutch', w)) > 0"
        ),
        {"words": words},
    ).all()
    return list(kept) or words


def _query(config: str, word: str):
    return func.plainto_tsquery(cast(literal(config), REGCONFIG), word)


def _rarity(conn: Connection, words: list[str], config: str) -> dict[str, float]:
    """Each word's weight, counted over all of memory_texts whatever the search
    filters, so a word weighs the same in every search."""
    count = select(func.count()).select_from(memory_texts)
    matching = (
        count.where(memory_texts.c.tsv.op("@@")(_query(config, word))).scalar_subquery()
        for word in words
    )
    total, *found = conn.execute(select(count.scalar_subquery(), *matching)).one()
    return {
        word: math.log(1 + (total - n + 0.5) / (n + 0.5))
        for word, n in zip(words, found, strict=True)
    }


def _scored(
    conn: Connection,
    rarity: dict[str, float],
    words: list[str],
    config: str,
    keys: tuple,
    rows,
    title,
    top: int | None = None,
) -> list:
    """(*key, further columns, score) of `rows` that match any word: the sum over
    the matched words of rarity * (length_norm + 1 if the word is in `title`).
    With `top`, the best row of each of the `top` best stories or briefs, best
    first. One index match per word: testing every word on each row would
    decompress a large tsv once per word."""
    table = keys[0].table
    words = list(dict.fromkeys(words))
    numbers = range(len(words))
    queries = [_query(config, word) for word in words]
    matched = union_all(
        *(
            select(*keys, literal(n).label("word")).where(table.c.tsv.op("@@")(query))
            for n, query in enumerate(queries)
        )
    ).subquery()
    by_key = [matched.c[key.name] for key in keys]
    flags = (func.bool_or(matched.c.word == n).label(f"w{n}") for n in numbers)
    hit = select(*by_key, *flags).group_by(*by_key).subquery()
    # OFFSET 0 keeps Postgres from repeating the title's tsvector for every word
    titled = (
        rows.add_columns(
            func.to_tsvector(cast(literal(config), REGCONFIG), title).label("title_tsv"),
            *(hit.c[f"w{n}"] for n in numbers),
        )
        .join(hit, and_(*(key == hit.c[key.name] for key in keys)))
        .offset(0)
        .subquery()
    )
    found = select(
        *(column for column in titled.c if column.name != "title_tsv"),
        *(titled.c.title_tsv.op("@@")(query).label(f"t{n}") for n, query in enumerate(queries)),
    ).cte("found")
    further = [c for c in found.c if c.name not in {f"{x}{n}" for x in "wt" for n in numbers}]

    def total(source, length_norm):
        terms = [
            case(
                (
                    source.c[f"w{n}"],
                    literal(rarity[word]) * (length_norm + case((source.c[f"t{n}"], 1), else_=0)),
                ),
                else_=0.0,
            )
            for n, word in enumerate(words)
        ]
        return cast(sum(terms[1:], terms[0]), Float)

    def scored(source):
        """`source`, rows of `found`, with their score; only here is a tsv read."""
        length_norm = 1 / (1 + func.ln(1 + func.length(table.c.tsv) / 200.0))
        measured = (
            select(*source.c, length_norm.label("length_norm"))
            .join_from(source, table, and_(*(key == source.c[key.name] for key in keys)))
            .offset(0)
            .subquery()
        )
        score = total(measured, measured.c.length_norm).label("score")
        return select(*(measured.c[c.name] for c in further), score).subquery()

    if top is None:
        all_rows = scored(found)
        return conn.execute(select(all_rows)).all()

    def best(source, column: str):
        """The `top` stories and briefs of `source`, each with its row highest in
        `column`."""
        story = func.coalesce(source.c.story_id, source.c.source_type + ":" + source.c.source_id)
        order = (source.c[column].desc(), *(source.c[key.name] for key in keys))
        place = func.row_number().over(partition_by=story, order_by=order)
        placed = select(*source.c, place.label("place")).subquery()
        return (
            select(*(c for c in placed.c if c.name != "place"))
            .where(placed.c.place == 1)
            .order_by(placed.c[column].desc(), *(placed.c[key.name] for key in keys))
            .limit(top)
        )

    # A score is at most its bound, the score at length_norm 1. So once `top`
    # stories reach a score, a row with a lower bound cannot be among them.
    bounded = select(*found.c, total(found, 1.0).label("bound")).cte("bounded")
    probe = scored(best(bounded, "bound").subquery())
    cut = select(case((func.count() == top, func.min(probe.c.score)), else_=0.0)).scalar_subquery()
    in_reach = select(*bounded.c).where(bounded.c.bound >= cut).subquery()
    return conn.execute(best(scored(in_reach), "score")).all()


def _relevance(
    conn: Connection,
    word_lists: list[list[str]],
    fact_filters: list | None,
    text_filters: list | None,
) -> tuple[dict[tuple, float], dict[tuple, str | None]]:
    """The score of every matching row, its highest over all phrasings and
    configurations, and each text's story_id. Keys are ("fact", id) or
    (source_type, source_id). Per query only the best text of a story is kept."""
    scores: dict[tuple, float] = {}
    story_ids: dict[tuple, str | None] = {}
    all_words = list(dict.fromkeys(word for words in word_lists for word in words))
    if not all_words:
        return scores, story_ids
    fact_text = memory_facts.c.doc["text"].astext
    word_count = func.cardinality(func.regexp_split_to_array(func.btrim(fact_text), r"\s+"))
    fact_title = case((word_count <= TITLE_WORDS, fact_text))
    for config in ("english", "dutch"):
        rarity = _rarity(conn, all_words, config)
        for words in word_lists:
            if fact_filters is not None:
                keys = (memory_facts.c.id,)
                query = select(*keys).where(*fact_filters)
                for fact_id, score in _scored(
                    conn, rarity, words, config, keys, query, fact_title
                ):
                    key = ("fact", fact_id)
                    scores[key] = max(scores.get(key, 0.0), score)
            if text_filters is not None:
                c = memory_texts.c
                keys = (c.source_type, c.source_id)
                query = _text_rows(*keys, c.story_id).where(*text_filters)
                for *key, story_id, score in _scored(
                    conn, rarity, words, config, keys, query, c.title, TEXT_RANKED
                ):
                    key = tuple(key)
                    scores[key] = max(scores.get(key, 0.0), score)
                    story_ids[key] = story_id
    return scores, story_ids


def _facts(conn: Connection, ids: list[str]) -> dict[tuple, dict]:
    if not ids:
        return {}
    query = select(memory_facts, IS_LANDING.label("landing")).where(memory_facts.c.id.in_(ids))
    return {("fact", row["id"]): dict(row) for row in conn.execute(query).mappings()}


def _fact_hit(row: dict) -> dict:
    keys = ("id", "kind", "scope", "text", "why", "source", "trust", "state")
    keys += ("confirmed_at", "age_days")
    optional = ("doubt_reason", "source_note", "not_confirmed")
    keys += ("shortened_by",)  # shortened facts only
    keys += ("label",)  # candidates only
    fact = present(row)
    return {
        "type": "fact",
        **{k: fact[k] for k in keys if k in fact},
        **{k: fact.get(k) for k in optional},
    }


def _text_rows(*columns):
    """Index rows joined to their live story and project; orphans drop out."""
    return (
        select(*columns)
        .select_from(memory_texts)
        .outerjoin(Story, Story.id == memory_texts.c.story_id)
        .outerjoin(Project, Project.id == TEXT_PROJECT)
        .where(
            or_(
                Story.id.is_not(None),
                (memory_texts.c.source_type == "brief") & Project.id.is_not(None),
            )
        )
    )


def _snippet(body: str, words: list[str]) -> str:
    """About SNIPPET_CHARS around the first matching word. Redacts the whole body
    before the cut, so an edge cannot leave half a secret unrecognised."""
    body = " ".join(redact_secrets(body).split())
    found = re.search(rf"\b(?:{'|'.join(map(re.escape, words))})", body, re.IGNORECASE)
    start = max(0, found.start() - SNIPPET_CHARS // 3) if found else 0
    return body[start : start + SNIPPET_CHARS]


def _text_hits(conn: Connection, keys: list[tuple[str, str]], words: list[str]) -> list[dict]:
    if not keys:
        return []
    c = memory_texts.c
    query = _text_rows(
        c.source_type,
        c.source_id,
        c.story_id,
        c.title,
        c.source_at,
        Project.name,
        Story.status,
    ).where(tuple_(c.source_type, c.source_id).in_(keys))
    rows = {(row.source_type, row.source_id): row for row in conn.execute(query)}
    return [
        {
            "type": row.source_type,
            "id": row.source_id,
            "story_id": row.story_id,
            "title": redact_secrets(row.title),
            "date": row.source_at.astimezone(UTC).isoformat(),
            "project": row.name,
            "snippet": _snippet(source_body(conn, *key), words),
            "status": row.status,
        }
        for key in keys
        if (row := rows.get(key))
    ]


def _repeats_story(fact: dict, story_ids: set[str]) -> bool:
    """A fact or decision candidate whose source story is in `story_ids`. A lesson
    or owner_rule says more than its story and always stays."""
    source = fact["doc"].get("source") or {}
    return (
        not fact["landing"]
        and fact["state"] == "candidate"
        and fact["kind"] in ("fact", "decision")
        and source.get("type") == "story"
        and source.get("id") in story_ids
    )


def _one_per_story(
    keys: list[tuple], facts: dict[tuple, dict], story_ids: dict[tuple, str | None]
) -> tuple[list[tuple], dict[tuple, dict], set[tuple]]:
    """A story appears once among its landings and texts, at the place of its best
    hit. Returns the keys, for each text kept the landing whose state it carries,
    and the landings that stand in for a text."""

    def story_of(key: tuple) -> str | None:
        if key[0] != "fact":
            return story_ids.get(key)
        return facts[key]["doc"]["source"]["id"] if facts[key]["landing"] else None

    landings = [key for key in keys if key[0] == "fact" and facts[key]["landing"]]
    landings.sort(key=lambda key: facts[key]["doc"]["source"]["at"], reverse=True)
    best: dict[str, tuple] = {}  # best state, then newest
    for key in sorted(landings, key=lambda key: STATE_ORDER[facts[key]["state"]]):
        best.setdefault(story_of(key), key)
    with_text = {story_of(key) for key in keys if key[0] != "fact"}
    kept, marks, stand_ins, seen = [], {}, set(), set()
    for key in keys:
        story = story_of(key)
        if story is None:  # a brief, or a fact that is not a landing
            kept.append(key)
        elif story not in seen:
            seen.add(story)
            if key[0] == "fact":
                kept.append(best[story])
                if story in with_text:
                    stand_ins.add(best[story])
            else:
                kept.append(key)
                if story in best:
                    marks[key] = facts[best[story]]
    return kept, marks, stand_ins


def search(
    conn: Connection,
    phrasings: list[str],
    fact_filters: list | None,
    text_filters: list | None,
    limit: int,
) -> list[dict]:
    """Facts and texts in one order: highest score first (see `_scored`; a current
    fact that is not a landing gets CURRENT_FACTOR); at equal scores current, then
    doubtful, then candidates, landings and texts. Replaced and retired facts are
    last; a None filter list leaves that kind out. Checked facts take at most
    half of `limit` unless texts leave places unused. A candidate that repeats a
    story in the answer is left out, and a story appears once among its texts and
    landing."""
    word_lists = [words for p in phrasings if (words := search_words(conn, p))]
    relevance, story_ids = _relevance(conn, word_lists, fact_filters, text_filters)
    facts = _facts(conn, [key[1] for key in relevance if key[0] == "fact"])

    def order(key):
        state = facts[key]["state"] if key in facts else "candidate"  # texts too
        old = state in ("replaced", "retired")
        # a landing competes by relevance, or it would take a decision's place
        if not old and key in facts and facts[key]["landing"]:
            state = "candidate"
        score = relevance[key]
        if key in facts and state == "current":  # a landing is no longer "current"
            score *= CURRENT_FACTOR
        return old, -score, STATE_ORDER[state], key

    ranked = sorted((key for key in relevance if key[0] != "fact" or key in facts), key=order)
    ranked, marks, stand_ins = _one_per_story(ranked, facts, story_ids)
    checked = [
        key
        for key in ranked
        if key in facts
        and not facts[key]["landing"]
        and facts[key]["state"] in ACCEPTED_STATES
    ]
    # a landing that stands in for its story's text keeps that text's place
    texts_left = sum(key[0] != "fact" or key in stand_ins for key in ranked)
    dropped = set(checked[max((limit + 1) // 2, limit - texts_left) :])
    ranked = [key for key in ranked if key not in dropped]
    # a freed place can bring in a text that repeats another candidate
    while True:
        keys = ranked[:limit]
        stories = {story_ids[key] for key in keys if story_ids.get(key)}
        repeats = {key for key in keys if key in facts and _repeats_story(facts[key], stories)}
        if not repeats:
            break
        ranked = [key for key in ranked if key not in repeats]
    words = [word for words in word_lists for word in words]
    texts = _text_hits(conn, [key for key in keys if key[0] != "fact"], words)
    hits = {(hit["type"], hit["id"]): hit for hit in texts}
    for key, fact in marks.items():
        if key in hits:
            hits[key] |= {"fact_id": fact["id"], "fact_state": fact["state"]}
            if reason := fact["doc"].get("doubt_reason"):
                hits[key]["doubt_reason"] = reason
    hits |= {key: _fact_hit(facts[key]) for key in keys if key in facts}
    return [hits[key] for key in keys if key in hits]
