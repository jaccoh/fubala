"""my_work: everything waiting on a coordinator or on the owner, ordered and
aged. Pure builder over a Session; the route and the MCP tool wrap it.

Events are read in bulk (one query per need over the set of story ids), never
one query per story."""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timedelta

from sqlmodel import Session, col, select

from . import refs as story_refs
from .coordinator_lines import coordinator_lines
from .live import newest_build, project_repos
from .models import (
    Epic,
    EpicEvent,
    EpicProject,
    Project,
    ReviewCycle,
    Story,
    StoryEvent,
    StoryKind,
    StoryStatus,
    TrainBatch,
    TrainBatchState,
    effective_active_limit,
    epic_counts_ready_to_close,
    planned_epic_blocks_queue,
)
from .review_guard import cycle_members
from .schemas import as_utc_iso
from .settings_store import load_settings
from .target_branch import epic_targets
from .wait_queue import as_utc

STALE_HOURS = 72
COORDINATOR_HINT = "this spec names coordinator work; file it as tasks with create_task"
_CHUNK = 500

# parent spec order; unknown kinds sort last
KIND_RANK = {
    "gate": 0,
    "deliberate_fail": 1,
    "review_cycle_stuck": 2,
    "train": 3,
    "intake": 4,
    "owner_wait": 5,
    "coordinator_task": 6,
    "returning": 7,
    "ready_to_queue": 8,
    "epic_ready_to_close": 9,
    "epic_ready_to_activate": 10,
    "stale_ask": 11,
    "ref_wait": 12,
    "consumer_waiting": 13,
    "not_live": 14,
}


class UnknownNameError(LookupError):
    def __init__(self, name: str, known: list[str]):
        super().__init__(name)
        self.name = name
        self.known = known


def _chunks(ids: list[str]):
    for i in range(0, len(ids), _CHUNK):
        yield ids[i : i + _CHUNK]


def _status_events(db: Session, ids: list[str]) -> dict[str, dict[str, datetime]]:
    """story id -> {target status: latest created_at} from status events."""
    out: dict[str, dict[str, datetime]] = {}
    for part in _chunks(ids):
        rows = db.exec(
            select(StoryEvent)
            .where(col(StoryEvent.story_id).in_(part), StoryEvent.kind == "status")
            .order_by(col(StoryEvent.id))
        ).all()
        for row in rows:
            try:
                to = json.loads(row.data or "{}").get("to")
            except ValueError:
                continue
            if to:
                out.setdefault(row.story_id, {})[to] = row.created_at
    return out


def _approved_ids(db: Session, ids: list[str]) -> set[str]:
    found: set[str] = set()
    for part in _chunks(ids):
        found.update(
            db.exec(
                select(StoryEvent.story_id).where(
                    col(StoryEvent.story_id).in_(part),
                    StoryEvent.kind == "spec_approved",
                )
            ).all()
        )
    return found


def _detail_of_failure(error: str | None) -> str | None:
    text = error or ""
    for line in text.splitlines():
        if line.strip().lower().startswith("missing:"):
            return line.strip()
    return text[:200] or None


def known_names(db: Session) -> tuple[str, list[Project]]:
    owner = (load_settings(db.get_bind())["owner_name"] or "owner").strip() or "owner"
    return owner, list(db.exec(select(Project)).all())


def _ask_rows(db: Session, stories: list[Story], now: datetime) -> list[dict]:
    """Every unfulfilled, live ask (story or epic) with its status, rank and age."""
    asks = [s for s in stories if s.asked_by and s.fulfilled_at is None]
    asks = [s for s in asks if s.status != StoryStatus.SUPERSEDED]
    all_epics = list(db.exec(select(Epic)).all())
    epics = [
        e for e in all_epics if e.asked_by and e.fulfilled_at is None and e.status != "archived"
    ]
    links: dict[str, dict[str, int | None]] = {}
    for link in db.exec(select(EpicProject)).all():
        links.setdefault(link.epic_id, {})[link.project_id] = link.rank
    epic_titles = {e.id: e.title for e in all_epics}
    changes = _status_events(db, [s.id for s in asks])

    def age_days(day) -> int | None:
        return (now.date() - day).days if day else None

    rows = []
    for s in asks:
        events = changes.get(s.id)
        rows.append(
            {
                "kind": "story",
                "id": s.id,
                "title": s.title,
                "status": s.status,
                "epic_id": s.epic_id,
                "epic_title": epic_titles.get(s.epic_id),
                "epic_rank": links.get(s.epic_id, {}).get(s.project_id),
                "project_id": s.project_id,
                "asked_by": s.asked_by,
                "asked_at": s.asked_at.isoformat() if s.asked_at else None,
                "age_d": age_days(s.asked_at),
                "asked_words": s.asked_words,
                "done_when": s.done_when,
                "last_status_change": as_utc_iso(
                    as_utc(max(events.values(), key=as_utc) if events else s.created_at)
                ),
            }
        )
    for e in epics:
        ranks = [r for r in links.get(e.id, {}).values() if r is not None]
        rows.append(
            {
                "kind": "epic",
                "id": e.id,
                "title": e.title,
                "status": e.status,
                "epic_id": e.id,
                "epic_title": e.title,
                "epic_rank": min(ranks) if ranks else None,
                "project_id": None,
                "project_ids": sorted(links.get(e.id, {})),
                "asked_by": e.asked_by,
                "asked_at": e.asked_at.isoformat() if e.asked_at else None,
                "age_d": age_days(e.asked_at),
                "asked_words": e.asked_words,
                "done_when": e.done_when,
                "last_status_change": as_utc_iso(as_utc(e.updated_at)),
            }
        )
    for row in rows:
        changed = datetime.fromisoformat(row["last_status_change"])
        row["stale"] = (now - changed).total_seconds() / 3600 > STALE_HOURS
    return rows


def _is_owner_ask(row: dict, owner: str) -> bool:
    return (row["asked_by"] or "").strip().casefold() in {owner.casefold(), "owner"}


def _epic_items(db: Session, epics: list[Epic], stories: list[Story], build_item) -> list[dict]:
    """Owner view: open epics ready to close and planned epics ready to activate."""
    open_epics = [e for e in epics if e.status == "open" and not e.is_maintenance]
    by_epic: dict[str, list[Story]] = {}
    for s in stories:
        if s.epic_id:
            by_epic.setdefault(s.epic_id, []).append(s)
    closing = [
        e
        for e in open_epics
        if epic_counts_ready_to_close(Counter(s.status for s in by_epic.get(e.id, [])))
    ]
    changes = _status_events(db, [s.id for e in closing for s in by_epic[e.id]])

    links: dict[str, list[str]] = {}
    for link in db.exec(select(EpicProject)).all():
        links.setdefault(link.epic_id, []).append(link.project_id)
    counts: dict[str, int] = {}
    for e in epics:
        if e.state == "active" and e.status == "open" and not e.is_maintenance:
            for pid in links.get(e.id, []):
                counts[pid] = counts.get(pid, 0) + 1
    project_by_id = {p.id: p for p in db.exec(select(Project)).all()}
    activating = [
        e
        for e in open_epics
        if e.state == "planned"
        and all(
            counts.get(pid, 0) < effective_active_limit(project_by_id.get(pid))
            for pid in links.get(e.id, [])
        )
    ]
    planned_at: dict[str, datetime] = {}
    for part in _chunks([e.id for e in activating]):
        for row in db.exec(
            select(EpicEvent).where(col(EpicEvent.epic_id).in_(part)).order_by(col(EpicEvent.id))
        ).all():
            if row.kind == "updated":
                try:
                    if json.loads(row.data or "{}").get("state") != "planned":
                        continue
                except ValueError:
                    continue
            elif row.kind not in ("planned", "created"):
                continue
            planned_at[row.epic_id] = max(
                row.created_at, planned_at.get(row.epic_id, row.created_at)
            )

    def make(e: Epic, kind: str, since: datetime, action: str) -> dict:
        pids = {s.project_id for s in by_epic.get(e.id, [])}
        return build_item(
            kind,
            since,
            action,
            story_id=None,
            epic_id=e.id,
            project_id=pids.pop() if len(pids) == 1 else None,
            title=e.title,
            link=f"/board?epic={e.id}",
        )

    out = []
    for e in closing:
        times = [changes.get(s.id, {}).get(s.status) or s.updated_at for s in by_epic[e.id]]
        out.append(make(e, "epic_ready_to_close", max(map(as_utc, times)), "Close the epic"))
    for e in activating:
        since = planned_at.get(e.id) or e.created_at
        out.append(make(e, "epic_ready_to_activate", since, "Activate the epic"))
    return out


def _train_items(
    db: Session, projects: list[Project], my_projects: set[str], build_item, now: datetime
) -> list[dict]:
    """Coordinator view: stale forming/open train batches and red batches with a bounced member."""
    batches = list(
        db.exec(
            select(TrainBatch).where(
                col(TrainBatch.project_id).in_(my_projects),
                TrainBatch.state != TrainBatchState.MERGED,
            )
        ).all()
    )
    out: list[dict] = []
    parents: set[str] = set()
    if batches:
        parents.update(
            db.exec(
                select(TrainBatch.parent_batch_id).where(
                    col(TrainBatch.parent_batch_id).in_([b.id for b in batches])
                )
            ).all()
        )
    red = [b for b in batches if b.state == TrainBatchState.RED and b.id not in parents]
    member_ids = {b.id: json.loads(b.story_ids or "[]") for b in red}
    all_members = sorted({m for ids in member_ids.values() for m in ids})
    member_status = {
        s.id: s.status
        for part in _chunks(all_members)
        for s in db.exec(select(Story).where(col(Story.id).in_(part))).all()
    }
    latest: dict[str, StoryEvent] = {}
    for part in _chunks(all_members):
        for row in db.exec(
            select(StoryEvent)
            .where(col(StoryEvent.story_id).in_(part), StoryEvent.kind == "status")
            .order_by(col(StoryEvent.id))
        ).all():
            latest[row.story_id] = row

    def train_item(b: TrainBatch, since: datetime, action: str, detail=None) -> dict:
        return build_item(
            "train",
            since,
            action,
            story_id=None,
            epic_id=None,
            project_id=b.project_id,
            title=f"Train batch {b.id[:8]}",
            link=b.pr_url or f"/board?project={b.project_id}",
            detail=detail,
            target_branch=b.target_branch,
            batch_id=b.id,
        )

    paused = {p.id: p.train_paused for p in projects}
    for b in batches:
        if b.state not in (TrainBatchState.FORMING, TrainBatchState.OPEN):
            continue
        since = b.state_changed_at or b.created_at
        hours = (now - as_utc(since)).total_seconds() / 3600
        if hours >= 2:
            action = f"Train batch {b.state} for {int(hours)} h"
            if paused.get(b.project_id):
                action += "; train paused"
            out.append(train_item(b, since, action))
    for b in red:
        bounced = []
        for m in member_ids[b.id]:
            ev = latest.get(m)
            if ev is None or member_status.get(m) != StoryStatus.HUMAN_REVIEW:
                continue
            try:
                data = json.loads(ev.data or "{}")
            except ValueError:
                continue
            if data.get("merge_train") and data.get("train_batch_id") == b.id:
                bounced.append((as_utc(ev.created_at), data))
        if not bounced:
            continue
        bounced.sort(key=lambda x: x[0])
        try:
            tests = json.loads(b.failed_tests or "[]")
        except ValueError:
            tests = []
        detail = (", ".join(map(str, tests)) or bounced[0][1].get("error") or "")[:200] or None
        out.append(
            train_item(b, bounced[0][0], "Red train batch: member bounced to the gate", detail)
        )
    return out


def _review_cycle_stuck_items(
    db: Session, mine: list[Story], by_id: dict[str, Story], my_projects, build_item
) -> list[dict]:
    out: list[dict] = []
    open_cycles = db.exec(
        select(ReviewCycle).where(
            col(ReviewCycle.project_id).in_(my_projects),
            ReviewCycle.status == "open",
            col(ReviewCycle.postponed_at).is_(None),
        )
    ).all()
    for cycle in open_cycles:
        root = by_id.get(cycle.review_story_id or "")
        if root is None or root.status == StoryStatus.FAILED:
            continue
        project_stories = [s for s in mine if s.project_id == cycle.project_id]
        tree = cycle_members(project_stories, root.id)
        for s in project_stories:
            if s.id == root.id or s.id not in tree:
                continue
            land_failed = s.status == StoryStatus.HUMAN_REVIEW and (s.error or "").startswith(
                "land failed:"
            )
            if s.status != StoryStatus.FAILED and not land_failed:
                continue
            detail = _detail_of_failure(s.error)
            out.append(
                build_item(
                    "review_cycle_stuck",
                    s.updated_at,
                    f"Review cycle {cycle.id} stuck: child {s.id} {s.status}: {detail or '-'}",
                    story_id=s.id,
                    epic_id=s.epic_id,
                    project_id=s.project_id,
                    title=f"Review cycle {cycle.id}: child {s.id} {s.title}",
                    link=f"/board?story={s.id}",
                    detail=detail,
                )
            )
    return out


def _consumer_waiting_items(
    db: Session, stories: list[Story], my_projects, item, now: datetime
) -> list[dict]:
    out: list[dict] = []
    by_story = {s.id: s for s in stories}
    waiting_pairs = []
    for s in stories:
        consumer = by_story.get(s.consumer_story_id) if s.consumer_story_id else None
        if (
            s.status == StoryStatus.DONE
            and consumer is not None
            and consumer.status == StoryStatus.BACKLOG
            and (s.project_id in my_projects or consumer.project_id in my_projects)
        ):
            waiting_pairs.append((s, consumer))
    pair_events = _status_events(db, sorted({x.id for pair in waiting_pairs for x in pair}))
    for s, consumer in waiting_pairs:
        done_at = pair_events.get(s.id, {}).get(StoryStatus.DONE) or s.updated_at
        backlog_at = (
            pair_events.get(consumer.id, {}).get(StoryStatus.BACKLOG) or consumer.created_at
        )
        since = max(as_utc(done_at), as_utc(backlog_at))
        if now - since > timedelta(days=7):
            out.append(
                item(
                    "consumer_waiting",
                    s,
                    since,
                    f"Consumer {consumer.id} has sat in backlog: queue it or drop the link",
                    detail=consumer.id,
                )
            )
    return out


def _not_live_items(
    db: Session, projects: list[Project], stories: list[Story], build_item, now: datetime
) -> list[dict]:
    """One item per repo: past-grace done stories not live yet, or the repo's unknown state."""
    out: list[dict] = []
    for project in projects:
        repos = project_repos(db, project)
        if not repos:
            continue
        try:
            checked = json.loads(project.live_check or "{}")
        except ValueError:
            checked = {}
        repo_state = checked.get("repos") or {}
        candidates = [
            s
            for s in stories
            if s.project_id == project.id and s.status == StoryStatus.DONE and s.live_at is None
        ]
        done_at = _status_events(db, [s.id for s in candidates])
        grace = timedelta(hours=project.live_grace_h)
        late: list[tuple[datetime, Story]] = []
        for s in candidates:
            at = as_utc(done_at.get(s.id, {}).get(StoryStatus.DONE) or s.updated_at)
            if now - at > grace:
                late.append((at, s))
        late.sort(key=lambda x: x[0])
        for repo in repos:
            entry = repo_state.get(repo.name) or {}
            unknown = entry.get("status") != "ok"
            primary = repo.id == project.primary_repo_id
            mine = late if primary else []
            listed = [] if unknown else [x for x in mine if x[1].landed_sha]
            unknown_count = len(mine) if unknown else len(mine) - len(listed)
            if not unknown and not listed and not unknown_count:
                continue
            reason = (entry.get("reason") or "live state unknown") if unknown else None
            if unknown and not entry:
                reason = "live state not checked yet"
            newest = newest_build(db, repo.name)
            since = (
                mine[0][0]
                if mine
                else as_utc(project.created_at)
            )
            names = f"{len(listed)} not live, {unknown_count} unknown"
            it = build_item(
                "not_live",
                since,
                f"{repo.name}: live state unknown ({reason})"
                if unknown
                else f"{repo.name}: landed but not running ({names})",
                story_id=None,
                epic_id=None,
                project_id=project.id,
                title=f"{project.name}/{repo.name}",
                link=f"/board?project={project.id}",
                detail=reason,
            )
            it["repo"] = repo.name
            it["unknown"] = unknown
            it["reason"] = reason
            it["stories"] = [{"id": s.id, "title": s.title} for _, s in listed]
            it["unknown_count"] = unknown_count
            it["newest_build"] = (
                {"tag": newest.tag, "commit_sha": newest.commit_sha} if newest else None
            )
            it["running_image"] = entry.get("running_image")
            out.append(it)
    return out


def build_my_work(db: Session, as_name: str, now: datetime) -> dict:
    now = as_utc(now)
    owner, projects = known_names(db)
    coordinators = {(p.coordinator or "").strip() for p in projects} - {""}
    known = sorted({owner} | coordinators)
    if as_name not in known:
        raise UnknownNameError(as_name, known)

    is_owner = as_name == owner
    is_coord = as_name in coordinators
    project_names = {p.id: p.name for p in projects}
    my_projects = {p.id for p in projects if (p.coordinator or "").strip() == as_name}

    stories = list(db.exec(select(Story)).all())
    mine = [s for s in stories if s.project_id in my_projects]

    gates = [s for s in mine if s.status == StoryStatus.HUMAN_REVIEW] if is_coord else []
    fails = (
        [s for s in mine if s.status == StoryStatus.FAILED and s.fail_kind == "deliberate"]
        if is_coord
        else []
    )
    intake = [s for s in mine if s.status == StoryStatus.UNREFINED] if is_coord else []
    backlog = (
        [s for s in mine if s.status == StoryStatus.BACKLOG and not s.waiting_on]
        if is_coord
        else []
    )

    # waiting-queue stories of a coordinator's projects that come back within 24 h
    returning = (
        [
            s
            for s in mine
            if s.status == StoryStatus.WAITING
            and s.wait_until is not None
            and as_utc(s.wait_until) <= now + timedelta(hours=24)
        ]
        if is_coord
        else []
    )

    wait_ids: dict[str, Story] = {}
    for s in stories:
        if s.waiting_on is None or s.waiting_on == "":
            continue
        if (
            (is_owner and s.waiting_on in ("owner", owner))
            or (is_coord and s.project_id in my_projects)
            or s.waiting_on == as_name
        ):
            wait_ids[s.id] = s

    epic_by_id = {e.id: e for e in db.exec(select(Epic)).all()}

    by_id = {s.id: s for s in stories}
    dep_ids_of = {s.id: json.loads(s.depends_on or "[]") for s in backlog}
    ready = [
        s
        for s in backlog
        if all(
            (d := by_id.get(dep)) is not None and d.status == StoryStatus.DONE
            for dep in dep_ids_of[s.id]
        )
        and not planned_epic_blocks_queue(s, epic_by_id.get(s.epic_id) if s.epic_id else None)
    ]
    all_deps = sorted({d for s in ready for d in dep_ids_of[s.id]})

    events = _status_events(db, [s.id for s in gates + fails + ready])
    dep_events = _status_events(db, all_deps)
    approved = _approved_ids(db, [s.id for s in gates])

    targets = epic_targets(db)

    def build_item(
        kind: str,
        since: datetime,
        action: str,
        *,
        story_id: str | None,
        epic_id: str | None,
        project_id: str | None,
        title: str,
        link: str,
        stale: bool | None = None,
        detail=None,
        stage=None,
        waiting_on=None,
        target_branch: str | None = None,
        batch_id: str | None = None,
    ) -> dict:
        since = as_utc(since)
        age_h = round((now - since).total_seconds() / 3600, 1)
        return {
            "kind": kind,
            "story_id": story_id,
            "epic_id": epic_id,
            "target_branch": target_branch or targets.get(epic_id),
            "batch_id": batch_id,
            "project_id": project_id,
            "project": project_names.get(project_id),
            "title": title,
            "since": as_utc_iso(since),
            "age_h": age_h,
            "stale": age_h > STALE_HOURS if stale is None else stale,
            "action": action,
            "link": link,
            "detail": detail,
            "stage": stage,
            "waiting_on": waiting_on,
        }

    def item(kind: str, s: Story, since: datetime, action: str, **extra) -> dict:
        return build_item(
            kind,
            since,
            action,
            story_id=s.id,
            epic_id=s.epic_id,
            project_id=s.project_id,
            title=s.title,
            link=f"/board?story={s.id}",
            **extra,
        )

    def entered(s: Story, status: str) -> datetime:
        return events.get(s.id, {}).get(status) or s.created_at

    items: list[dict] = []
    for s in gates:
        stage = "code" if s.id in approved else "spec"
        gate = item(
            "gate", s, entered(s, StoryStatus.HUMAN_REVIEW), f"Review the {stage}", stage=stage
        )
        lines = coordinator_lines(s.spec) if stage == "spec" and s.kind == StoryKind.CODE else []
        gate["coordinator_lines"] = lines
        if lines:
            gate["hint"] = COORDINATOR_HINT
        items.append(gate)
    for s in fails:
        detail = _detail_of_failure(s.error)
        items.append(
            item(
                "deliberate_fail",
                s,
                entered(s, StoryStatus.FAILED),
                f"Supply: {detail or '-'}",
                detail=detail,
            )
        )
    if is_coord and my_projects:
        items.extend(_review_cycle_stuck_items(db, mine, by_id, my_projects, build_item))
    for s in intake:
        items.append(item("intake", s, s.created_at, "Triage intake"))
    for s in ready:
        times = [entered(s, StoryStatus.BACKLOG)] + [
            dep_events[d][StoryStatus.DONE]
            for d in dep_ids_of[s.id]
            if StoryStatus.DONE in dep_events.get(d, {})
        ]
        items.append(item("ready_to_queue", s, max(map(as_utc, times)), "Queue it"))
    for s in wait_ids.values():
        question = s.waiting_question or ""
        items.append(
            item(
                "owner_wait",
                s,
                s.waiting_since or s.created_at,
                f"Waiting on {s.waiting_on}: {question}",
                detail=question,
                waiting_on=s.waiting_on,
            )
        )

    for s in returning:
        until = as_utc_iso(as_utc(s.wait_until))
        items.append(
            item(
                "returning",
                s,
                s.updated_at,
                f"Back from waiting at {until}: {s.wait_reason}",
                detail=s.wait_reason,
            )
        )

    if is_owner:
        items.extend(_epic_items(db, list(epic_by_id.values()), stories, build_item))

    ask_rows = _ask_rows(db, stories, now)
    your_asks: list[dict] = []
    if is_owner:
        your_asks = [r for r in ask_rows if _is_owner_ask(r, owner)]
        your_asks.sort(
            key=lambda r: (
                r["epic_rank"] is None,
                r["epic_rank"] or 0,
                r["asked_at"] or "9999",
            )
        )
    for row in ask_rows if is_coord else []:
        projects_of = [row["project_id"]] if row["kind"] == "story" else row["project_ids"]
        if not row["stale"] or not my_projects.intersection(projects_of):
            continue
        is_story = row["kind"] == "story"
        items.append(
            build_item(
                "stale_ask",
                datetime.fromisoformat(row["last_status_change"]),
                f"Ask by {row['asked_by']} has not moved: {row['done_when'] or '-'}",
                story_id=row["id"] if is_story else None,
                epic_id=row["epic_id"],
                project_id=row["project_id"],
                title=row["title"],
                link=f"/board?story={row['id']}" if is_story else f"/board?epic={row['id']}",
                stale=True,
                detail=row["asked_words"],
            )
        )

    queued = [s for s in mine if s.status == StoryStatus.QUEUED] if is_coord else []
    reasons = story_refs.ref_wait_reasons(db, queued) if queued else {}
    for s in queued:
        reason = reasons.get(s.id)
        if reason:
            items.append(item("ref_wait", s, s.updated_at, f"Fix the ref: {reason}", detail=reason))

    if is_coord and my_projects:
        items.extend(_consumer_waiting_items(db, stories, my_projects, item, now))

    if is_coord and my_projects:
        items.extend(_train_items(db, projects, my_projects, build_item, now))

    if is_coord and my_projects:
        items.extend(
            _not_live_items(
                db, [p for p in projects if p.id in my_projects], stories, build_item, now
            )
        )

    me = as_name.strip().casefold()
    for s in stories:
        if s.kind != StoryKind.TASK or s.status != StoryStatus.BACKLOG:
            continue
        who = (s.assignee or "").strip().casefold()
        if who == me or (is_owner and who == "owner"):
            it = item("coordinator_task", s, s.created_at, "Do the task")
            it["assignee"] = s.assignee
            it["due"] = s.due.isoformat() if s.due else None
            it["parent_story_id"] = s.parent_story_id
            it["overdue"] = s.due is not None and s.due < now.date()
            items.append(it)

    task_ids = {s.id for s in stories if s.kind == StoryKind.TASK}
    items = [i for i in items if i["kind"] == "coordinator_task" or i["story_id"] not in task_ids]

    seen: set[tuple] = set()
    unique = []
    for it in items:
        key = (
            (it["kind"], it["project_id"], it["repo"])
            if it["kind"] == "not_live"
            else (it["kind"], it["story_id"] or it["epic_id"] or it["batch_id"])
        )
        if key not in seen:
            seen.add(key)
            unique.append(it)
    unique.sort(
        key=lambda i: (
            KIND_RANK.get(i["kind"], len(KIND_RANK)),
            datetime.fromisoformat(i["since"]),
        )
    )
    return {
        "as": as_name,
        "view": "owner" if is_owner else "coordinator",
        "generated_at": as_utc_iso(now),
        "items": unique,
        "your_asks": your_asks,
    }
