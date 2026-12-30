"""Who decided at a gate: one `gate_decision` event per decision, and the plain
words for it. Records and shows only; nothing here allows or refuses anything."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from sqlmodel import Session, select

from .models import StoryEvent, StoryStatus
from .schemas import as_utc_iso

KIND = "gate_decision"
# the event kinds `decisions` reads
SOURCE_KINDS = (KIND, "status", "note", "verify")
AUTO = {"actor_role": "auto"}

_VERBS = {
    "approve": "approved",
    "reject": "rejected",
    "discard": "discarded",
    "retry": "sent to human review",
    "force_merge": "force merged",
}


def record(
    db: Session,
    story_id: str,
    decision: str,
    gate: str,
    by: str | None,
    actor: dict[str, str],
    *,
    reason: str | None = None,
    override_verify: bool = False,
    review_skipped: bool = False,
) -> None:
    """Add the event in the caller's transaction."""
    data = {
        "decision": decision,
        "gate": gate,
        "by": by,
        **actor,
        "reason": reason,
        "override_verify": override_verify,
        "review_skipped": review_skipped,
    }
    db.add(StoryEvent(story_id=story_id, kind=KIND, data=json.dumps(data)))


def _data(event: StoryEvent) -> dict[str, Any]:
    try:
        data = json.loads(event.data or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def review_skipped(db: Session, story_id: str) -> bool:
    """No code review verdict since the story last went to executing."""
    events = db.exec(
        select(StoryEvent)
        .where(StoryEvent.story_id == story_id, StoryEvent.kind.in_(["status", "ai_review"]))
        .order_by(StoryEvent.id.desc())
    ).all()
    for event in events:
        data = _data(event)
        if event.kind == "ai_review" and data.get("verdict") in ("approved", "rejected"):
            return False
        if event.kind == "status" and data.get("to") == StoryStatus.EXECUTING:
            break
    return True


def text(data: dict[str, Any]) -> str:
    """One decision in plain words."""
    verb = _VERBS.get(data.get("decision") or "", "decided")
    role = data.get("actor_role")
    by = data.get("by")
    who = f" by {by}" if by else ""
    if role == "human":
        label = data.get("actor_label") or by
        out = f"{verb} by {label} (owner)" if label else f"{verb} (owner)"
    elif role == "agent":
        out = f"{verb}{who} (agent)"
    elif role == "auto":
        out = f"{verb} (automatic)"
    elif role == "legacy":
        out = f"{verb}{who} (shared token, no owner token set)"
    else:
        out = f"{verb}{who} (role not recorded)"
    if data.get("override_verify"):
        out += ", verify overridden"
    if data.get("review_skipped"):
        out += ", review skipped"
    return out


def _old(event: StoryEvent, data: dict[str, Any]) -> dict[str, Any] | None:
    """A decision from before `gate_decision` events, or None."""
    if event.kind == "status" and data.get("approved_by") and not data.get("error"):
        spec = data.get("execute") or data.get("kind")
        return {
            "decision": "approve",
            "gate": "spec" if spec else "code",
            "by": data["approved_by"],
        }
    if event.kind == "note" and data.get("code_reject"):
        return {"decision": "reject", "gate": "code", "by": data.get("by")}
    if event.kind == "verify" and data.get("override"):
        return {
            "decision": "approve",
            "gate": "code",
            "by": data.get("by"),
            "reason": data.get("justification"),
            "override_verify": True,
        }
    return None


def decisions(events: Iterable[StoryEvent]) -> list[dict[str, Any]]:
    """One story's decisions, oldest first, from its events in id order."""
    out: list[dict[str, Any]] = []
    recorded = False
    override: dict[str, Any] | None = None  # an old override awaiting its approval
    for event in events:
        data = _data(event)
        if event.kind == KIND:
            recorded = True
        else:
            if recorded or "actor_role" in data:
                continue
            data = _old(event, data)
            if data is None:
                continue
        row = {
            "event_id": event.id,
            "at": as_utc_iso(event.created_at),
            "decision": data.get("decision") or "",
            "gate": data.get("gate") or "",
            "by": data.get("by"),
            "actor_role": data.get("actor_role"),
            "actor_label": data.get("actor_label"),
            "reason": data.get("reason"),
            "override_verify": bool(data.get("override_verify")),
            "review_skipped": bool(data.get("review_skipped")),
        }
        if event.kind == "status" and override is not None:
            # the override and its landing are one approval
            out.remove(override)
            row.update(override_verify=True, reason=override["reason"])
        override = row if event.kind == "verify" else None
        row["text"] = text(row)
        out.append(row)
    return out
