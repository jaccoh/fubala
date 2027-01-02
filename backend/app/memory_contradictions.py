"""Pairs of facts that contradict each other (Postgres only).

A pair is reported once and answered once: the unique pair keeps an answered one
from returning. Nothing here replaces or retires a fact by itself.
"""

import secrets
from datetime import UTC, date, datetime

from fastapi import HTTPException
from sqlalchemy import exists, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection

from . import memory
from .memory_models import memory_contradictions, memory_facts

CAUSE = "contradiction:"
# the memory_facts row is on a side of a pair that still waits for an answer
IN_UNSETTLED_PAIR = exists().where(
    memory_contradictions.c.state != "settled",
    or_(
        memory_contradictions.c.first_id == memory_facts.c.id,
        memory_contradictions.c.second_id == memory_facts.c.id,
    ),
)


def is_rule(fact: dict) -> bool:
    """An owner rule that binds: candidates do not."""
    return fact["kind"] == "owner_rule" and fact["state"] in memory.ACCEPTED_STATES


def quote_date(fact: dict) -> date | None:
    try:
        return datetime.fromisoformat(fact["doc"]["source"]["date"]).date()
    except (KeyError, TypeError, ValueError):
        return None


def unsettled(conn: Connection, fact_id: str | None = None) -> list[dict]:
    c = memory_contradictions.c
    query = select(memory_contradictions).where(c.state != "settled")
    if fact_id:
        query = query.where(or_(c.first_id == fact_id, c.second_id == fact_id))
    return [dict(row) for row in conn.execute(query.order_by(c.created_at, c.id)).mappings()]


def _other(pair: dict, fact_id: str) -> str:
    return pair["second_id"] if pair["first_id"] == fact_id else pair["first_id"]


def partners(conn: Connection) -> dict[str, list[str]]:
    """fact id -> the ids it contradicts in unsettled pairs."""
    found: dict[str, list[str]] = {}
    for pair in unsettled(conn):
        for fact_id in (pair["first_id"], pair["second_id"]):
            found.setdefault(fact_id, []).append(_other(pair, fact_id))
    return found


def _set(conn: Connection, pair_id: str, **values) -> None:
    c = memory_contradictions.c
    conn.execute(update(memory_contradictions).where(c.id == pair_id).values(**values))


def _close(conn: Connection, pair_id: str, outcome: str, reason: str | None, by: str) -> None:
    _set(
        conn,
        pair_id,
        state="settled",
        outcome=outcome,
        reason=reason,
        by=by,
        settled_at=datetime.now(UTC),
    )


def _said(rule_id: str) -> str:
    return f"Contradicts the owner rule {rule_id}."


def _apply_rules(conn: Connection, pair_id: str, a: dict, b: dict, by: str, role: str) -> None:
    """What owner rules in a pair mean. Updates the passed dicts in place."""
    rules = [f for f in (a, b) if is_rule(f)]
    if len(rules) == 2:
        dates = quote_date(a), quote_date(b)
        same_scope = all(a[k] == b[k] for k in ("scope", "project_id", "epic_id"))
        clear = same_scope and None not in dates and dates[0] != dates[1]
        if not clear:
            _set(conn, pair_id, state="owner")
    elif rules:
        rule, other = rules[0], b if rules[0] is a else a
        causes = other["doc"].get("doubt_causes") or []
        # a fact doubtful for another reason must stay so after this pair is settled
        doubted = bool(causes) and all(c.startswith(CAUSE) for c in causes)
        if other["state"] != "current" and not (other["state"] == "doubtful" and doubted):
            return
        if CAUSE + pair_id in causes:
            return
        said = _said(rule["id"])
        earlier = other["doc"].get("doubt_reason") if other["state"] == "doubtful" else None
        doc = {
            "doubt_causes": [*causes, CAUSE + pair_id],
            "doubt_reason": " ".join(filter(None, (earlier, said))),
        }
        other.update(
            memory.save_fact(
                conn, "doubt", other, by, role, state="doubtful", doc=doc, reason=said
            )
        )


def report(conn: Connection, fact: dict, other: dict, by: str, role: str) -> bool:
    """Open the pair of two live facts; False, and nothing done, when it exists."""
    first, second = sorted((fact["id"], other["id"]))
    pair_id = conn.scalar(
        insert(memory_contradictions)
        .values(
            id=f"c-{secrets.token_hex(6)}",
            first_id=first,
            second_id=second,
            state="open",
            reporter=by,
            created_at=datetime.now(UTC),
        )
        .on_conflict_do_nothing()
        .returning(memory_contradictions.c.id)
    )
    if pair_id is None:
        return False
    after = {**fact, "updated_at": datetime.now(UTC)}
    memory.log_change(conn, "contradict", fact, after, by, role, f"contradicts {other['id']}")
    _apply_rules(conn, pair_id, fact, other, by, role)
    return True


def reapply(conn: Connection, fact: dict, by: str, role: str) -> None:
    """A candidate became an owner rule: its pairs mean something new."""
    for pair in unsettled(conn, fact["id"]):
        other = memory.lock_fact(conn, _other(pair, fact["id"]))
        _apply_rules(conn, pair["id"], fact, other, by, role)


def guard(conn: Connection, fact: dict) -> None:
    """A fact against an unsettled owner rule may not become or stay current."""
    if is_rule(fact):
        return
    for pair in unsettled(conn, fact["id"]):
        other = memory.lock_fact(conn, _other(pair, fact["id"]))
        if is_rule(other):
            raise HTTPException(
                409,
                f"contradiction {pair['id']} with owner rule {other['id']} is unsettled: "
                "settle_contradiction first",
            )


def _release(conn: Connection, pair: dict, by: str, role: str) -> None:
    """Take this pair's doubt off the facts that survive it."""
    cause = CAUSE + pair["id"]
    for fact_id in (pair["first_id"], pair["second_id"]):
        fact = memory.lock_fact(conn, fact_id)
        if fact is None or fact["state"] != "doubtful":
            continue
        causes = fact["doc"].get("doubt_causes") or []
        if cause not in causes:
            continue
        left = [c for c in causes if c != cause]
        if left:
            said = _said(_other(pair, fact_id))
            reason = " ".join((fact["doc"].get("doubt_reason") or "").replace(said, "").split())
            doc = {"doubt_causes": left, "doubt_reason": reason}
            memory.save_fact(conn, "settle", fact, by, role, doc=doc)
        else:
            doc = {"doubt_causes": [], "doubt_reason": None}
            memory.save_fact(conn, "confirm", fact, by, role, state="current", doc=doc)


def on_gone(conn: Connection, fact: dict, by: str, role: str, reason: str | None) -> None:
    """A replaced or retired fact answers its pairs, whichever tool did it."""
    for pair in unsettled(conn, fact["id"]):
        _close(conn, pair["id"], fact["state"], reason, by)
        _release(conn, pair, by, role)


def settle(
    conn: Connection,
    pair_id: str,
    *,
    role: str,
    action: str,
    loser: str | None,
    by: str,
    reason: str,
    quote: str | None,
    date: str | None,
) -> dict:
    c = memory_contradictions.c
    query = select(memory_contradictions).where(c.id == pair_id)
    pair = conn.execute(query).mappings().first()
    if pair is None:
        raise HTTPException(404, "contradiction not found")
    # facts before the pair, the order every other writer takes them in
    facts = {i: memory.lock_fact(conn, i) for i in (pair["first_id"], pair["second_id"])}
    pair = dict(conn.execute(query.with_for_update()).mappings().one())
    for fact in facts.values():
        if not memory.is_privileged(
            conn, role, by, fact["scope"], fact["project_id"], fact["epic_id"]
        ):
            raise HTTPException(403, "settling needs a human or a coordinator of both scopes")
    if pair["state"] == "settled":
        raise HTTPException(409, "this contradiction is already settled")

    both_rules = all(is_rule(f) for f in facts.values())
    quoted = bool((quote or "").strip() and date)
    owner = {"quote": quote, "date": date} if quoted else None
    if action == "ask_owner":
        if not both_rules:
            raise HTTPException(422, "ask_owner is for two owner rules only")
        if pair["state"] == "owner":
            raise HTTPException(409, "this question is already with the owner")
        _set(conn, pair_id, state="owner")
        return _view(conn, pair_id)
    if pair["state"] == "owner" and not quoted:
        raise HTTPException(422, "answering the owner's question needs the owner's quote and date")

    if action == "keep_both":
        _close(conn, pair_id, action, reason, by)
        for fact in facts.values():
            after = {**fact, "updated_at": datetime.now(UTC)}
            memory.log_change(conn, "keep_both", fact, after, by, role, reason, owner)
        _release(conn, pair, by, role)
        return _view(conn, pair_id)

    if loser not in facts:
        raise HTTPException(422, f"{action} needs loser: one of the two fact ids")
    lost = facts[loser]
    won = facts[_other(pair, loser)]
    if is_rule(lost):
        if not quoted:
            raise HTTPException(422, "an owner_rule loses only with the owner's quote and date")
        if action == "replace" and won["kind"] != "owner_rule":
            raise HTTPException(422, "an owner_rule can be replaced only by an owner_rule")
    if both_rules and pair["state"] == "open":
        older, newer = quote_date(lost), quote_date(won)
        if older is None or newer is None or older >= newer:
            raise HTTPException(409, "only the older owner quote may lose; else use ask_owner")

    accepted = action == "replace" and won["state"] == "candidate"
    _close(conn, pair_id, action, reason, by)
    if accepted:
        guard(conn, won)
    if action == "replace":
        doc = {"replaced_by": won["id"]}
        state = "replaced"
    else:
        doc, state = None, "retired"
    memory.save_fact(
        conn, action, lost, by, role, state=state, doc=doc, reason=reason, owner=owner
    )
    _release(conn, pair, by, role)
    if accepted:
        won = memory.save_fact(
            conn,
            "accept",
            memory.lock_fact(conn, won["id"]),
            by,
            role,
            state="current",
            reason=reason,
        )
        if won["kind"] == "owner_rule":
            reapply(conn, won, by, role)
    return _view(conn, pair_id)


def _view(conn: Connection, pair_id: str) -> dict:
    query = select(memory_contradictions).where(memory_contradictions.c.id == pair_id)
    pair = dict(conn.execute(query).mappings().one())
    facts = [
        memory.present(memory.lock_fact(conn, i)) for i in (pair["first_id"], pair["second_id"])
    ]
    return {**{k: pair[k] for k in ("id", "state", "outcome", "reason", "by")}, "facts": facts}
