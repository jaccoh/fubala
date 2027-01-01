"""my_work: everything waiting on a coordinator or on the owner, ordered and
aged. Pure builder over a Session; the route and the MCP tool wrap it.

Events are read in bulk (one query per need over the set of story ids), never
one query per story."""

from __future__ import annotations

import json
import logging
from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta

from sqlalchemy import select as sa_select
from sqlalchemy.orm import load_only
from sqlmodel import Session, col, select

from . import finish, memory, memory_batch, memory_contradictions
from . import refs as story_refs
from .coordinator_lines import coordinator_lines
from .live import newest_build, project_repos
from .memory_models import memory_facts
from .models import (
    Epic,
    EpicEvent,
    EpicProject,
    Project,
    Repo,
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
from .target_branch import epic_targets, story_target_branch
from .wait_queue import as_utc

log = logging.getLogger(__name__)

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
    "memory_question": 5,
    "coordinator_task": 6,
    "returning": 7,
    "ready_to_queue": 8,
    "epic_ready_to_close": 9,
    "epic_ready_to_activate": 10,
    "stale_ask": 11,
    "ref_wait": 12,
    "consumer_waiting": 13,
    "not_live": 14,
    "live_decision": 15,
    "doubtful_facts": 16,
    "memory_candidates": 16,
    "memory_contradiction": 16,
}
DOUBTFUL_DETAIL_MAX = 20
OVERDUE_IDLE_DAYS = 7
FINISHED_MAX = 50
_FINISHED = ("live", "dropped")
# least advanced first
_ASK_RANK = {"building": 0, "merged": 1, "off": 2, "shadow": 3, "live": 4}
_UNCONFIRMED = "delivered, not confirmed in use"
# every short column this module and its helpers read; long texts are loaded
# by id with _load_texts
_COLUMNS = (
    Story.id,
    Story.title,
    Story.status,
    Story.kind,
    Story.project_id,
    Story.epic_id,
    Story.priority,
    Story.depends_on,
    Story.refs,
    Story.created_at,
    Story.updated_at,
    Story.landed_sha,
    Story.merged_sha,
    Story.live_at,
    Story.live_when,
    Story.live_when_state,
    Story.live_when_since,
    Story.live_when_by,
    Story.no_code_reason,
    Story.fail_kind,
    Story.wait_until,
    Story.wait_reason,
    Story.waiting_on,
    Story.waiting_question,
    Story.waiting_since,
    Story.asked_by,
    Story.asked_at,
    Story.asked_words,
    Story.done_when,
    Story.fulfilled_at,
    Story.ask_dropped_at,
    Story.ask_dropped_reason,
    Story.consumer_story_id,
    Story.parent_story_id,
    Story.assignee,
    Story.due,
)


class UnknownNameError(LookupError):
    def __init__(self, name: str, known: list[str]):
        super().__init__(name)
        self.name = name
        self.known = known


def _chunks(ids: list[str]):
    for i in range(0, len(ids), _CHUNK):
        yield ids[i : i + _CHUNK]


def my_work_options():
    """Loader option: reading any other column raises instead of querying."""
    return load_only(*_COLUMNS, raiseload=True)


def _load_texts(db: Session, stories: list[Story], *columns) -> None:
    """Fill the named columns of `stories`, which are already in the session."""
    for part in _chunks([s.id for s in stories]):
        db.exec(
            select(Story)
            .where(col(Story.id).in_(part))
            .options(load_only(Story.id, *columns, raiseload=True))
        ).all()


def _status_rows(db: Session, ids: list[str]) -> list[tuple[str, dict, datetime]]:
    """(story id, data, created_at) of the status events, in event-id order."""
    out: list[tuple[str, dict, datetime]] = []
    for part in _chunks(ids):
        rows = db.exec(
            select(StoryEvent)
            .where(col(StoryEvent.story_id).in_(part), StoryEvent.kind == "status")
            .order_by(col(StoryEvent.id))
        ).all()
        for row in rows:
            try:
                data = json.loads(row.data or "{}")
            except ValueError:
                continue
            out.append((row.story_id, data, row.created_at))
    return out


def _latest_times(rows: list[tuple[str, dict, datetime]]) -> dict[str, dict[str, datetime]]:
    """story id -> {target status: latest created_at}."""
    out: dict[str, dict[str, datetime]] = {}
    for story_id, data, created_at in rows:
        if to := data.get("to"):
            out.setdefault(story_id, {})[to] = created_at
    return out


def _status_events(db: Session, ids: list[str]) -> dict[str, dict[str, datetime]]:
    """story id -> {target status: latest created_at} from status events."""
    return _latest_times(_status_rows(db, ids))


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
    owner = _owner_name(db)
    return owner, list(db.exec(select(Project)).all())


@dataclass(frozen=True)
class AskState:
    state: str  # building | merged | off | shadow | live | dropped
    since: datetime
    detail: str | None
    moved: datetime  # the last time anything happened


def _least(results: list[AskState]) -> AskState:
    found = min(results, key=lambda r: _ASK_RANK[r.state])
    return replace(found, moved=max(r.moved for r in results))


class AskStates:
    """Where each ask stands, computed from the stories (nothing is stored).

    `stories` are all stories; `asked` the asked stories and epics to judge."""

    def __init__(self, db: Session, stories: list[Story], asked: list[Story | Epic]):
        self.db = db
        self.by_id = {s.id: s for s in stories}
        self.by_epic: dict[str, list[Story]] = {}
        self.dependents: dict[str, list[Story]] = {}
        for s in stories:
            if s.epic_id:
                self.by_epic.setdefault(s.epic_id, []).append(s)
            for dep in json.loads(s.depends_on or "[]"):
                self.dependents.setdefault(dep, []).append(s)
        self.times: dict[str, dict[str, datetime]] = {}
        self.superseded: dict[str, dict] = {}
        self._projects: dict[str, tuple[Project | None, str | None]] = {}
        # load the events of every story a state can depend on, level by level
        frontier: list[Story] = []
        for a in asked:
            frontier += self.by_epic.get(a.id, []) if isinstance(a, Epic) else [a]
        seen: set[str] = set()
        while frontier:
            batch = {s.id: s for s in frontier if s.id not in seen}
            seen.update(batch)
            self._load(list(batch.values()))
            frontier = []
            for s in batch.values():
                if s.status == StoryStatus.SUPERSEDED and (nxt := self._successor(s)):
                    frontier.append(nxt)
                elif s.kind == StoryKind.PREP:
                    frontier += self.dependents.get(s.id, [])

    def _load(self, stories: list[Story]) -> None:
        rows = _status_rows(self.db, [s.id for s in stories])
        self.times.update(_latest_times(rows))
        ids = {s.id for s in stories if s.status == StoryStatus.SUPERSEDED}
        for story_id, data, _ in rows:
            if story_id in ids and data.get("to") == StoryStatus.SUPERSEDED:
                self.superseded[story_id] = data

    def _successor(self, s: Story) -> Story | None:
        data = self.superseded.get(s.id, {})
        ref = str(data.get("superseded_by") or data.get("merged_into") or "").strip()
        if ref in self.by_id:
            return self.by_id[ref]
        found = [x for i, x in self.by_id.items() if len(ref) >= 8 and i.startswith(ref)]
        return found[0] if len(found) == 1 else None

    def _status_at(self, s: Story, status: str | None = None) -> datetime:
        events = self.times.get(s.id, {})
        if status is not None and status in events:
            return as_utc(events[status])
        return max((as_utc(t) for t in events.values()), default=as_utc(s.created_at))

    def _moved(self, s: Story) -> datetime:
        times = [self._status_at(s), s.live_at, s.live_when_since]
        return max(as_utc(t) for t in times if t is not None)

    def _why_not_live(self, s: Story) -> str:
        if s.project_id not in self._projects:
            project = self.db.get(Project, s.project_id) if s.project_id else None
            repo = (
                self.db.get(Repo, project.primary_repo_id)
                if project is not None and project.primary_repo_id
                else None
            )
            self._projects[s.project_id] = (project, repo.name if repo else None)
        project, repo_name = self._projects[s.project_id]
        try:
            namespaces = json.loads((project and project.live_namespaces) or "[]")
            checked = json.loads((project and project.live_check) or "{}")
        except ValueError:
            namespaces, checked = [], {}
        if not any(namespaces):
            return "no live_namespaces"
        entry = (checked.get("repos") or {}).get(repo_name)
        if not entry:
            return "live state not checked yet"
        if entry.get("status") != "ok":
            return entry.get("reason") or "live state unknown"
        if not s.landed_sha and not (s.merged_sha and story_target_branch(self.db, s)):
            return "no landed commit recorded"
        return "not in production yet"

    def story(self, s: Story, seen: frozenset[str] = frozenset()) -> AskState:
        moved = self._moved(s)
        seen = seen | {s.id}

        def at(state: str, since: datetime | None, detail: str | None = None) -> AskState:
            return AskState(state, as_utc(since) if since else moved, detail, moved)

        if s.ask_dropped_at is not None:
            return at("dropped", s.ask_dropped_at, s.ask_dropped_reason)
        if s.status == StoryStatus.SUPERSEDED:
            nxt = self._successor(s)
            if nxt is not None and nxt.id not in seen:
                found = self.story(nxt, seen)
                return replace(found, moved=max(found.moved, moved))
            data = self.superseded.get(s.id, {})
            reason = data.get("reason") or data.get("superseded_by") or "superseded"
            return at("dropped", self._status_at(s, StoryStatus.SUPERSEDED), reason)
        if s.status != StoryStatus.DONE:
            return at("building", self._status_at(s))
        kind = s.kind or StoryKind.CODE
        if kind == StoryKind.PREP:
            found = [
                self.story(d, seen) for d in self.dependents.get(s.id, []) if d.id not in seen
            ]
            if found:
                going = [r for r in found if r.state != "dropped"]
                best = _least(going) if going else found[0]
                return replace(best, moved=max(best.moved, moved))
        done_at = self._status_at(s, StoryStatus.DONE)
        if kind != StoryKind.CODE or s.no_code_reason:
            if s.live_when_state == "live":
                return at("live", s.live_when_since)
            return at("merged", done_at, _UNCONFIRMED)
        if s.live_at is None:
            return at("merged", done_at, self._why_not_live(s))
        if s.live_when_state in ("shadow", "off"):
            since = as_utc(s.live_when_since or s.live_at)
            word = "in shadow" if s.live_when_state == "shadow" else "off"
            detail = f"in production, still {word} since {since.date().isoformat()}"
            return at(s.live_when_state, since, detail)
        return at("live", max(as_utc(t) for t in (s.live_at, s.live_when_since) if t))

    def epic(self, e: Epic) -> AskState:
        stories = self.by_epic.get(e.id, [])
        updated = as_utc(e.updated_at)
        moved = max([updated, *(self._moved(s) for s in stories)])
        if e.ask_dropped_at is not None:
            return AskState("dropped", as_utc(e.ask_dropped_at), e.ask_dropped_reason, moved)
        if e.status not in ("done", "archived"):
            return AskState("building", updated, None, moved)

        def has_code(s: Story) -> bool:
            return (s.kind or StoryKind.CODE) == StoryKind.CODE and not s.no_code_reason

        code_epic = any(has_code(s) for s in stories)
        judged = [
            self.story(s)
            for s in stories
            if not (code_epic and s.status == StoryStatus.DONE and not has_code(s))
        ]
        judged = [r for r in judged if r.state != "dropped"]
        if not judged:
            return AskState("merged", updated, _UNCONFIRMED, moved)
        best = _least(judged)
        return replace(best, moved=max(best.moved, moved))

    def of(self, ask: Story | Epic) -> AskState:
        return self.epic(ask) if isinstance(ask, Epic) else self.story(ask)


def _owner_name(db: Session) -> str:
    return (load_settings(db.get_bind())["owner_name"] or "owner").strip() or "owner"


def unfinished_owner_ask(db: Session, ask: Story | Epic) -> str | None:
    """The state of an owner ask that is not live (so cannot be fulfilled), else None."""
    if not _is_owner_ask({"asked_by": ask.asked_by}, _owner_name(db)):
        return None
    stories = list(db.exec(select(Story).options(my_work_options())).all())
    state = AskStates(db, stories, [ask]).of(ask).state
    return None if state == "live" else state


def may_drop_ask(db: Session, by: str, project_ids: list[str | None]) -> bool:
    """True for the owner and for the coordinator of one of the projects."""
    names = {_owner_name(db), "owner"}
    for pid in project_ids:
        project = db.get(Project, pid) if pid else None
        if project is not None and (project.coordinator or "").strip():
            names.add(project.coordinator.strip())
    return by.strip().casefold() in {n.casefold() for n in names}


def _ask_rows(db: Session, stories: list[Story], now: datetime, owner: str) -> list[dict]:
    """Every ask (story or epic) with its state, status, rank and age.

    An owner ask is always listed (`finished` once live or dropped); an ask of
    anyone else until it is fulfilled, superseded or archived."""

    def mine(a) -> bool:
        return _is_owner_ask({"asked_by": a.asked_by}, owner)

    asks = [
        s
        for s in stories
        if s.asked_by
        and (mine(s) or (s.fulfilled_at is None and s.status != StoryStatus.SUPERSEDED))
    ]
    all_epics = list(db.exec(select(Epic)).all())
    epics = [
        e
        for e in all_epics
        if e.asked_by and (mine(e) or (e.fulfilled_at is None and e.status != "archived"))
    ]
    links: dict[str, dict[str, int | None]] = {}
    for link in db.exec(select(EpicProject)).all():
        links.setdefault(link.epic_id, {})[link.project_id] = link.rank
    epic_titles = {e.id: e.title for e in all_epics}
    states = AskStates(db, stories, [*asks, *epics])
    changes = states.times

    def age_days(day) -> int | None:
        return (now.date() - day).days if day else None

    def state_fields(a: Story | Epic) -> dict:
        found = states.of(a)
        return {
            "state": found.state,
            "state_since": as_utc_iso(found.since),
            "state_detail": found.detail,
            "idle_days": max(0, (now - found.moved).days),
            "finished": mine(a) and found.state in _FINISHED,
        }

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
                **state_fields(s),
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
                **state_fields(e),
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
        story_id: status
        for part in _chunks(all_members)
        for story_id, status in db.exec(
            select(Story.id, Story.status).where(col(Story.id).in_(part))
        ).all()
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


def _newest_pushes(db: Session, story_ids: list[str]) -> dict[str, dict]:
    """The newest branch_push event of each story."""
    if not story_ids:
        return {}
    rows = db.exec(
        select(StoryEvent.story_id, StoryEvent.data)
        .where(col(StoryEvent.story_id).in_(story_ids), StoryEvent.kind == "branch_push")
        .order_by(col(StoryEvent.id))
    ).all()
    return {story_id: json.loads(data or "{}") for story_id, data in rows}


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
        members = [s for s in project_stories if s.id != root.id and s.id in tree]
        stopped = (StoryStatus.FAILED, StoryStatus.HUMAN_REVIEW)
        _load_texts(db, [s for s in members if s.status in stopped], Story.error)
        for s in members:
            land_failed = s.status == StoryStatus.HUMAN_REVIEW and (s.error or "").startswith(
                "land failed:"
            )
            if s.status != StoryStatus.FAILED and not land_failed and not finish.is_parked(s):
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
            it["stories"] = [
                {"id": s.id, "title": s.title, "since": as_utc_iso(at)} for at, s in listed
            ]
            it["unknown_count"] = unknown_count
            it["newest_build"] = (
                {"tag": newest.tag, "commit_sha": newest.commit_sha} if newest else None
            )
            it["running_image"] = entry.get("running_image")
            out.append(it)
    return out


def _doubtful_fact_items(
    db: Session, projects: list[Project], my_projects: set[str], build_item
) -> list[dict]:
    """One item per project for the doubtful facts and the owner rules whose
    source changed; general facts (and epic facts without a linked project)
    form one item without a project. A memory error leaves the items out."""
    if db.get_bind().dialect.name != "postgresql":
        return []
    try:
        c = memory_facts.c
        query = (
            sa_select(c.id, c.scope, c.project_id, c.epic_id, c.kind, c.state, c.doc, c.updated_at)
            .where(c.state.in_(memory.ACCEPTED_STATES))
            .order_by(c.updated_at, c.id)
        )
        # a savepoint: a failed query must not spoil the rest of the session
        with db.begin_nested():
            partners = memory_contradictions.partners(db.connection())
            rows = db.connection().execute(query).all()
            epic_links = db.exec(select(EpicProject)).all()

        def only_contradicted(f) -> bool:
            causes = f.doc.get("doubt_causes") or []
            mine = all(c.startswith(memory_contradictions.CAUSE) for c in causes)
            return bool(causes) and mine and f.id in partners

        facts = [
            f
            for f in rows
            if (f.state == "doubtful" and not only_contradicted(f))
            or (f.kind == "owner_rule" and f.doc.get("source_note"))
        ]
        if not facts:
            return []
        links: dict[str, list[str]] = {}
        for link in epic_links:
            links.setdefault(link.epic_id, []).append(link.project_id)
        sees_general = any(p.enabled and p.id in my_projects for p in projects)
        grouped: dict[str | None, list] = {}
        for f in facts:
            if f.scope == "project":
                targets = [f.project_id]
            else:
                targets = links.get(f.epic_id) or [None]
            for pid in targets:
                if pid in my_projects or (pid is None and sees_general):
                    grouped.setdefault(pid, []).append(f)

        out = []
        for pid, found in grouped.items():
            lines = [
                f"{f.id} {f.doc.get('doubt_reason') or f.doc.get('source_note') or ''}"
                for f in found[:DOUBTFUL_DETAIL_MAX]
            ]
            out.append(
                build_item(
                    "doubtful_facts",
                    found[0].updated_at,
                    "Confirm, replace or retire",
                    story_id=None,
                    epic_id=None,
                    project_id=pid,
                    title=f"Memory facts to settle: {len(found)}",
                    link="",
                    detail="\n".join(" ".join(line.split()) for line in lines),
                )
            )
        return out
    except Exception:  # noqa: BLE001 - my_work never breaks on the memory
        log.exception("doubtful facts left out of my_work")
        return []


def _memory_items(
    db: Session, stories: list[Story], my_projects: set[str], build_item
) -> list[dict]:
    """One item per project for the candidates the memory batch will not take;
    general ones form one item without a project. A memory error leaves the
    items out."""
    engine = db.get_bind()
    if engine.dialect.name != "postgresql":
        return []
    try:
        model_set = bool(load_settings(engine)["memory_model"])
        # a savepoint: a failed query must not spoil the rest of the session
        with db.begin_nested():
            facts = memory_batch.for_coordinator(db.connection(), model_set)
            partners = memory_contradictions.partners(db.connection())
            links = db.exec(select(EpicProject)).all()
        facts = [f for f in facts if f["id"] not in partners]
        facts.sort(key=lambda f: "proposed_for" not in f["doc"])  # proposals first
        project_of = {s.id: s.project_id for s in stories}
        groups: dict[str | None, list[dict]] = {}
        for fact in facts:
            source = fact["doc"].get("source") or {}
            story_id = source.get("id") if source.get("type") == "story" else None
            projects = [fact["project_id"]]
            if fact["scope"] == "epic":
                own = project_of.get(story_id)
                linked = [x.project_id for x in links if x.epic_id == fact["epic_id"]]
                projects = [own] if own else linked or [None]
            row = {
                "id": fact["id"],
                "kind": fact["kind"],
                "text": fact["doc"]["text"],
                "story_id": story_id,
                "created_at": fact["created_at"],
            }
            if "proposed_for" in fact["doc"]:
                row["story_ids"] = fact["doc"]["proposed_for"]
            for project_id in projects:
                groups.setdefault(project_id, []).append(row)
        items = []
        for project_id, rows in groups.items():
            if project_id is not None and project_id not in my_projects:
                continue
            item = build_item(
                "memory_candidates",
                min(row["created_at"] for row in rows),
                "Accept or retire (set_fact_state)",
                story_id=None,
                epic_id=None,
                project_id=project_id,
                title=f"Memory candidates waiting for acceptance: {len(rows)}",
                link=None,
            )
            keys = ("id", "kind", "text", "story_id", "story_ids")
            item["facts"] = [{k: row[k] for k in keys if k in row} for row in rows[:20]]
            items.append(item)
        return items
    except Exception:  # noqa: BLE001 - my_work never breaks on the memory
        log.exception("memory candidates left out of my_work")
        return []


def _contradiction_fact(fact: dict) -> dict:
    source = fact["doc"].get("source") or {}
    row = {
        "id": fact["id"],
        "kind": fact["kind"],
        "text": fact["doc"]["text"],
        "story_id": source.get("id") if source.get("type") == "story" else None,
        "source": memory.source_label(source, dated=False),
        "date": source.get("date"),
    }
    if fact["kind"] == "owner_rule":
        row["quote"] = source.get("quote")
    return row


def _contradiction_items(
    db: Session,
    projects: list[Project],
    my_projects: set[str],
    is_owner: bool,
    is_coord: bool,
    build_item,
) -> list[dict]:
    """One item per unsettled pair: `open` ones for the coordinator, `owner`
    ones as a question to the owner and the coordinator."""
    engine = db.get_bind()
    if engine.dialect.name != "postgresql":
        return []
    try:
        with db.begin_nested():
            pairs = memory_contradictions.unsettled(db.connection())
            ids = [i for p in pairs for i in (p["first_id"], p["second_id"])]
            c = memory_facts.c
            query = sa_select(c.id, c.scope, c.project_id, c.epic_id, c.kind, c.doc)
            rows = db.connection().execute(query.where(c.id.in_(ids))).mappings()
            facts = {row["id"]: dict(row) for row in rows}
            links = db.exec(select(EpicProject)).all()
        sees_general = any(p.enabled and p.id in my_projects for p in projects)
        items = []
        for pair in pairs:
            found = [facts[pair["first_id"]], facts[pair["second_id"]]]
            of_pair = [f["project_id"] for f in found if f["scope"] == "project"]
            of_pair += [x.project_id for f in found for x in links if x.epic_id == f["epic_id"]]
            mine = [p for p in of_pair if p in my_projects]
            coordinates = is_coord and bool(mine or (not of_pair and sees_general))
            question = pair["state"] == "owner"
            if not (coordinates or (question and is_owner)):
                continue
            cid = pair["id"]
            item = build_item(
                "memory_question" if question else "memory_contradiction",
                pair["created_at"],
                f"Which holds? Answer with your words (settle_contradiction {cid})"
                if question
                else f"Replace, retire, keep both or ask the owner (settle_contradiction {cid})",
                story_id=None,
                epic_id=None,
                project_id=(mine or of_pair or [None])[0],
                title=f"Memory contradiction {cid}",
                link=None,
            )
            item["contradiction_id"] = cid
            item["facts"] = [_contradiction_fact(f) for f in found]
            items.append(item)
        return items
    except Exception:  # noqa: BLE001 - my_work never breaks on the memory
        log.exception("memory contradictions left out of my_work")
        return []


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

    stories = list(db.exec(select(Story).options(my_work_options())).all())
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

    _load_texts(db, gates + fails, Story.error)
    code_specs = [s for s in gates if s.kind == StoryKind.CODE and s.id not in approved]
    _load_texts(db, code_specs, Story.spec)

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

    pushes = _newest_pushes(db, [s.id for s in gates if finish.is_parked(s)])

    items: list[dict] = []
    for s in gates:
        stage = "code" if s.id in approved else "spec"
        gate = item(
            "gate", s, entered(s, StoryStatus.HUMAN_REVIEW), f"Review the {stage}", stage=stage
        )
        lines = coordinator_lines(s.spec) if stage == "spec" and s.kind == StoryKind.CODE else []
        if finish.is_parked(s):
            gate["action"] = s.error
            push = pushes.get(s.id)
            gate["detail"] = s.error + (
                f"; push failed: {push.get('error')}" if push and not push.get("ok") else ""
            )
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

    ask_rows = _ask_rows(db, stories, now, owner)
    your_asks: list[dict] = []
    finished_asks: list[dict] = []
    if is_owner:
        owned = [r for r in ask_rows if _is_owner_ask(r, owner)]
        your_asks = sorted(
            (r for r in owned if not r["finished"]),
            key=lambda r: (r["asked_at"] is None, r["asked_at"] or ""),
        )
        finished_asks = sorted(
            (r for r in owned if r["finished"]),
            key=lambda r: datetime.fromisoformat(r["state_since"]),
            reverse=True,
        )[:FINISHED_MAX]
    for row in ask_rows if is_coord else []:
        projects_of = [row["project_id"]] if row["kind"] == "story" else row["project_ids"]
        overdue = _is_owner_ask(row, owner) and row["idle_days"] > OVERDUE_IDLE_DAYS
        if row["finished"] or not (row["stale"] or overdue):
            continue
        if not my_projects.intersection(projects_of):
            continue
        is_story = row["kind"] == "story"
        idle = f" for {row['idle_days']} days" if overdue else ""
        it = build_item(
            "stale_ask",
            datetime.fromisoformat(row["last_status_change"]),
            f"Ask by {row['asked_by']} has not moved{idle}: {row['done_when'] or '-'}",
            story_id=row["id"] if is_story else None,
            epic_id=row["epic_id"],
            project_id=row["project_id"],
            title=row["title"],
            link=f"/board?story={row['id']}" if is_story else f"/board?epic={row['id']}",
            stale=True,
            detail=row["asked_words"],
        )
        if overdue:
            it["overdue"] = True
        items.append(it)

    for s in mine if is_coord else []:
        if (
            s.live_when_state in ("shadow", "off")
            and s.live_when_by is not None
            and s.live_when_by < now.date()
            and s.status != StoryStatus.SUPERSEDED
            and s.ask_dropped_at is None
        ):
            since = datetime.combine(s.live_when_by, time.min, tzinfo=UTC)
            action = f"Decide: still {s.live_when_state}, due {s.live_when_by}: {s.live_when}"
            it = item("live_decision", s, since, action, detail=s.live_when)
            it["overdue"] = True
            items.append(it)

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

    if is_coord:
        items.extend(_doubtful_fact_items(db, projects, my_projects, build_item))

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

    if is_coord:
        items.extend(_memory_items(db, stories, my_projects, build_item))
    items.extend(
        _contradiction_items(db, projects, my_projects, is_owner, is_coord, build_item)
    )

    task_ids = {s.id for s in stories if s.kind == StoryKind.TASK}
    items = [
        i
        for i in items
        if i["kind"] in ("coordinator_task", "live_decision")
        or i.get("overdue")
        or i["story_id"] not in task_ids
    ]

    seen: set[tuple] = set()
    unique = []
    for it in items:
        key = (
            (it["kind"], it["project_id"], it["repo"])
            if it["kind"] == "not_live"
            else (it["kind"], it["project_id"])
            if it["kind"] in ("doubtful_facts", "memory_candidates")
            else (it["kind"], it["contradiction_id"])
            if "contradiction_id" in it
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
        "finished_asks": finished_asks,
    }
