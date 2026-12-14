from __future__ import annotations

import json
import math
from datetime import timedelta

from fastapi import APIRouter, Request
from sqlmodel import or_, select

from .. import pods
from ..db import session_scope
from ..models import Story, StoryEvent, utcnow

router = APIRouter(prefix="/status", tags=["status"])

IDLE_WAITS_DAYS = 7


def _nearest_rank(sorted_values: list[float], pct: int) -> float:
    return sorted_values[max(math.ceil(pct / 100 * len(sorted_values)), 1) - 1]


def _percentiles(values: list[float]) -> dict:
    values = sorted(values)
    return {
        "count": len(values),
        "p50_s": round(_nearest_rank(values, 50), 3),
        "p95_s": round(_nearest_rank(values, 95), 3),
    }


def idle_waits(db) -> dict | None:
    """Worker-pod idle waits per wait_kind and the cold start, from the
    pod_wait_end / pod_synced notes of the last 7 days. None = no such notes."""
    since = utcnow().replace(tzinfo=None) - timedelta(days=IDLE_WAITS_DAYS)
    rows = db.exec(
        select(StoryEvent.data)
        .where(StoryEvent.kind == "note")
        .where(StoryEvent.created_at >= since)
        .where(
            or_(
                StoryEvent.data.contains("pod_wait_end"),
                StoryEvent.data.contains("pod_synced"),
            )
        )
    ).all()
    waits: dict[str, list[float]] = {}
    cold: list[float] = []
    for raw in rows:
        try:
            data = json.loads(raw)
            if data.get("kind") == "pod_wait_end":
                waits.setdefault(str(data["wait_kind"]), []).append(float(data["wait_s"]))
            elif data.get("kind") == "pod_synced":
                cold.append(float(data["cold_start_s"]))
        except ValueError, KeyError, TypeError, AttributeError:
            continue  # not a measurement row
    if not waits and not cold:
        return None
    out: dict = {
        kind: {**_percentiles(vals), "idle_pod_hours": round(sum(vals) / 3600, 4)}
        for kind, vals in sorted(waits.items())
    }
    if cold:
        out["cold_start"] = _percentiles(cold)
    return out


@router.get("/capacity")
def capacity(request: Request) -> dict:
    """Namespace ResourceQuota used/hard and live worker pods per story status.
    Always 200: a failed kube read shows as "unreadable: <status>"."""

    def story_status(ids: list[str]) -> dict[str, str]:
        if not ids:
            return {}
        with session_scope(request.app.state.engine) as db:
            rows = db.exec(select(Story.id, Story.status).where(Story.id.in_(ids))).all()
            return {sid: status for sid, status in rows}

    body = pods.capacity_snapshot(story_status)
    # omitted until a pod has been measured (the key never shows an empty summary)
    try:
        with session_scope(request.app.state.engine) as db:
            waits = idle_waits(db)
        if waits is not None:
            body["idle_waits"] = waits
    except Exception as e:  # noqa: BLE001 - the route always answers
        body["idle_waits"] = f"unreadable: {e}"
    return body
