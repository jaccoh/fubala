"""Facts whose source in Fubala changed. Postgres only.

A sweep compares each current fact with its source. A new cause makes the fact
doubtful; an owner rule stays current and gets a note for the coordinator."""

import hashlib
import json
import logging
import re
import threading

from sqlalchemy import event, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session as OrmSession
from sqlmodel import Session, col

from . import memory
from .event_data import read_event_data
from .guardrails import redact_secrets
from .memory_models import memory_facts
from .models import (
    DiscardRecord,
    Epic,
    EpicEvent,
    Project,
    Story,
    StoryEvent,
    StoryStatus,
)
from .review_cadence import primary_checkout, run_git
from .settings_store import DEFAULTS, DEPRECATED_ALIASES, load_settings

log = logging.getLogger(__name__)

# an allowlist, so a credential (stored outside DEFAULTS) can never be a source
SETTING_KEYS = frozenset(DEFAULTS) | frozenset(DEPRECATED_ALIASES)
_ID = re.compile(r"[0-9a-f]{8,32}")
_ID_IN_TEXT = re.compile(rf"\b{_ID.pattern}\b")
_REVERTS = re.compile(r"This reverts commit ([0-9a-f]{40})")
_SHOWN_CHARS = 60
_CHUNK = 500


def fubala_source(source: dict) -> tuple[str, str] | None:
    """(type, id) when the source is something Fubala can check, else None."""
    kind, ref = source.get("type"), source.get("id") or ""
    if kind in ("story", "epic") and _ID.fullmatch(ref):
        return kind, ref
    if kind == "setting" and ref in SETTING_KEYS and source.get("value") is not None:
        return kind, ref
    return None


# ---- the flag that asks for a sweep -----------------------------------------

_changed = threading.Event()
_FLAG = "memory_sources_changed"


def pending() -> bool:
    return _changed.is_set()


def _status_became(obj, status: str) -> bool:
    return obj.status == status and sa_inspect(obj).attrs.status.history.has_changes()


def _taken_from_done(obj) -> bool:
    """A story left `done`, or its landing was disproved."""
    state = sa_inspect(obj)

    def may_have_been(name: str, value) -> bool:
        history = state.attrs[name].history
        if history.added and not history.deleted:
            # a stored row overwritten while expired: the old value is unknown
            return state.persistent
        return value in (history.deleted or ())

    if may_have_been("status", StoryStatus.DONE) and obj.status != StoryStatus.DONE:
        return True
    return may_have_been("merged", True) and obj.merged is False


def _discards(obj) -> bool:
    if not isinstance(obj, StoryEvent) or obj.kind != "status":
        return False
    return bool(read_event_data(obj.data).get("discarded"))


@event.listens_for(OrmSession, "after_flush")
def _note_change(session, context) -> None:
    changed = any(isinstance(o, (Story, Epic)) for o in session.deleted) or any(
        (isinstance(o, Story) and _status_became(o, StoryStatus.SUPERSEDED))
        or (isinstance(o, Story) and _taken_from_done(o))
        or (isinstance(o, Epic) and _status_became(o, "archived"))
        or _discards(o)
        for o in (*session.new, *session.dirty)
    )
    if changed:
        session.info[_FLAG] = True


@event.listens_for(OrmSession, "after_commit")
def _raise_flag(session) -> None:
    if session.info.pop(_FLAG, False):
        _changed.set()


@event.listens_for(OrmSession, "after_rollback")
def _drop_flag(session) -> None:
    session.info.pop(_FLAG, None)


# ---- causes -----------------------------------------------------------------


def _shown(value) -> str:
    """Redacted before the cut, so a cut cannot hide a secret from the patterns."""
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    text = " ".join(redact_secrets(text).split())
    return text if len(text) <= _SHOWN_CHARS else text[:_SHOWN_CHARS] + "..."


def _meaning(value):
    """A setting value by what it says: "5" is 5 and "true" is True, not 1."""
    if isinstance(value, str):
        text = value.strip()
        lowered = text.lower()
        try:
            value = json.loads(lowered if lowered in ("true", "false", "null") else text)
        except ValueError:
            return text
    return ("bool", value) if isinstance(value, bool) else value


def _sentence(what: str, ref: str, title: str | None, verb: str, reason=None) -> str:
    named = f' "{_shown(title)}"' if title else ""
    because = f": {_shown(reason)}" if reason else ""
    return f"{what} {ref[:8]}{named} {verb}{because}."


def _matches(ref: str, rows: dict) -> list[str]:
    """Exact id first, then by prefix; more than one match is ambiguous."""
    return [ref] if ref in rows else [i for i in rows if i.startswith(ref)]


def _story_refs(doc: dict) -> list[tuple[str, bool]]:
    """(id or prefix, is the source) of every story the fact rests on."""
    source = fubala_source(doc.get("source") or {})
    refs = [(source[1], True)] if source and source[0] == "story" else []
    return refs + [(ref, False) for ref in _ID_IN_TEXT.findall(doc.get("carried_by") or "")]


def _rows(db: Session, query, column, ids: list[str]) -> list:
    return [
        row
        for i in range(0, len(ids), _CHUNK)
        for row in db.exec(query.where(col(column).in_(ids[i : i + _CHUNK]))).all()
    ]


class _World:
    """What the facts' sources look like now, read in bulk."""

    def __init__(self, db: Session, docs: list[dict], git: bool):
        stories = select(
            Story.id,
            Story.title,
            Story.status,
            Story.merged,
            Story.landed_sha,
            Story.project_id,
        )
        self.stories = {row.id: row for row in db.exec(stories)}
        self.epics = {
            row.id: row for row in db.exec(select(Epic.id, Epic.title, Epic.status))
        }
        found: set[str] = set()
        gone: set[str] = set()
        epic_refs: set[str] = set()
        for doc in docs:
            for ref, is_source in _story_refs(doc):
                matches = _matches(ref, self.stories)
                if len(matches) == 1:
                    found.add(matches[0])
                elif not matches and is_source:
                    gone.add(ref)
            source = fubala_source(doc.get("source") or {})
            if source and source[0] == "epic":
                epic_refs.add(source[1])

        self.superseded: dict[str, str | None] = {}  # story id -> reason
        self.discarded: dict[str, tuple[int, str | None]] = {}  # -> (event id, reason)
        query = (
            select(
                StoryEvent.id, StoryEvent.story_id, StoryEvent.data, StoryEvent.created_at
            )
            .where(StoryEvent.kind == "status")
            .order_by(col(StoryEvent.id))
        )
        discards: dict[str, list] = {}  # story id -> times of its discards
        self.newest_status: dict[str, int] = {}  # story id -> event id
        for row in _rows(db, query, StoryEvent.story_id, sorted(found)):
            data = read_event_data(row.data)
            self.newest_status[row.story_id] = row.id
            if data.get("to") == StoryStatus.SUPERSEDED:
                self.superseded[row.story_id] = data.get("reason")
            if data.get("discarded"):
                self.discarded[row.story_id] = (row.id, None)
                discards.setdefault(row.story_id, []).append(row.created_at)
            elif data.get("to") == StoryStatus.DONE:
                self.discarded.pop(row.story_id, None)

        # the discard route keeps its reason in the record, not in the event
        for story_id, (event_id, _) in self.discarded.items():
            record = select(DiscardRecord.reason).where(
                DiscardRecord.story_id == story_id, DiscardRecord.action == "discard"
            )
            if len(times := discards[story_id]) > 1:  # not an earlier discard's reason
                record = record.where(col(DiscardRecord.created_at) > times[-2])
            reason = db.scalar(record.order_by(col(DiscardRecord.id).desc()).limit(1))
            self.discarded[story_id] = (event_id, reason)

        # a deleted row leaves its title only in the records about it
        self.gone: dict[str, tuple[str, str]] = {}  # ref -> (title, reason)
        for ref in gone:
            about = col(DiscardRecord.story_id).startswith(ref)
            newest = col(DiscardRecord.id).desc()
            title = db.scalar(
                select(DiscardRecord.story_title).where(about).order_by(newest).limit(1)
            )
            # an older discard's reason does not say why the story is gone
            reason = db.scalar(
                select(DiscardRecord.reason)
                .where(about, DiscardRecord.action == "delete")
                .order_by(newest)
                .limit(1)
            )
            self.gone[ref] = (title, reason)

        self.abandoned: set[str] = set()
        self.epic_titles: dict[str, str] = {}
        for ref in epic_refs:
            rows = db.exec(
                select(EpicEvent.epic_id, EpicEvent.kind, EpicEvent.data)
                .where(col(EpicEvent.epic_id).startswith(ref))
                .order_by(col(EpicEvent.id))
            ).all()
            for row in rows:
                if row.kind == "abandoned":
                    self.abandoned.add(row.epic_id)
                if title := read_event_data(row.data).get("title"):
                    self.epic_titles[ref] = title

        self.settings: dict = {}
        self.checkouts: dict[str, tuple[str, str]] = {}
        self.landed: dict[str, str] = {}  # story id -> project id
        if git:
            for story_id in found:
                row = self.stories[story_id]
                if row.landed_sha and row.project_id:
                    self.landed[story_id] = row.project_id
            for project_id in set(self.landed.values()):
                try:
                    project = db.get(Project, project_id)
                    checkout = primary_checkout(db, project) if project else None
                except Exception:  # noqa: BLE001 - no checkout, no verdict
                    log.warning("memory sources: no checkout for project %s", project_id)
                    continue
                if checkout:
                    self.checkouts[project_id] = checkout
        self.reverts: dict[str, dict[str, list[str]]] = {}

    def read_git(self) -> None:
        """Per project: reverted sha -> the commits that revert it, newest first."""
        for project_id, (checkout, branch) in self.checkouts.items():
            try:
                code, out = run_git(
                    checkout,
                    "log",
                    f"origin/{branch}",
                    "--grep=This reverts commit ",
                    "--format=%H%x1f%B%x1e",
                    "--",
                )
            except Exception:  # noqa: BLE001 - a git error or timeout is no verdict
                log.warning("memory sources: git log failed for project %s", project_id)
                continue
            if code != 0:
                continue
            reverts = self.reverts.setdefault(project_id, {})
            for record in out.split("\x1e"):
                sha, _, body = record.strip().partition("\x1f")
                for target in _REVERTS.findall(body):
                    reverts.setdefault(target, []).append(sha)

    def _taken_back(self, story_id: str) -> str | None:
        """The newest revert of the landed commit that is not itself reverted."""
        reverts = self.reverts.get(self.landed.get(story_id), {})

        def holds(sha: str) -> bool:
            return not any(holds(later) for later in reverts.get(sha, []))

        landed = self.stories[story_id].landed_sha
        return next((sha for sha in reverts.get(landed, []) if holds(sha)), None)

    def causes(self, doc: dict, landing: bool = False) -> dict[str, str]:
        """Stable cause key -> sentence."""
        out: dict[str, str] = {}
        for ref, is_source in _story_refs(doc):
            matches = _matches(ref, self.stories)
            if not matches and is_source:
                title, reason = self.gone.get(ref, (None, None))
                out[f"story_gone:{ref}"] = _sentence(
                    "Story", ref, title, "no longer exists", reason
                )
            if len(matches) != 1:
                continue
            story = self.stories[matches[0]]

            def say(verb, reason=None, story=story):
                return _sentence("Story", story.id, story.title, verb, reason)

            before = len(out)
            if story.status == StoryStatus.SUPERSEDED:
                out[f"superseded:{story.id}"] = say(
                    "was superseded", self.superseded.get(story.id)
                )
            if story.id in self.discarded:
                event_id, reason = self.discarded[story.id]
                out[f"discarded:{story.id}:{event_id}"] = say("had its work discarded", reason)
            if sha := self._taken_back(story.id):
                out[f"taken_back:{story.id}:{sha}"] = say(
                    f"had its landed work taken back by revert {sha[:8]}"
                )
            # merged None is unknown, so it says nothing
            if (
                landing
                and is_source
                and len(out) == before
                and (story.status != StoryStatus.DONE or story.merged is False)
            ):
                event_id = self.newest_status.get(story.id, 0)
                out[f"not_landed:{story.id}:{event_id}"] = say("is no longer landed")

        source = fubala_source(doc.get("source") or {})
        if source and source[0] == "epic":
            ref = source[1]
            matches = _matches(ref, self.epics)
            if not matches:
                out[f"epic_deleted:{ref}"] = _sentence(
                    "Epic", ref, self.epic_titles.get(ref), "was deleted"
                )
            elif len(matches) == 1:
                epic = self.epics[matches[0]]
                if epic.status == "archived" and epic.id in self.abandoned:
                    out[f"epic_abandoned:{epic.id}"] = _sentence(
                        "Epic", epic.id, epic.title, "was abandoned"
                    )
        elif source and source[0] == "setting":
            key, recorded = source[1], doc["source"]["value"]
            present = self.settings.get(key)
            if _meaning(present) != _meaning(recorded):
                digest = hashlib.sha256(
                    json.dumps(_meaning(present), sort_keys=True, default=str).encode()
                ).hexdigest()[:16]
                out[f"setting:{key}:{digest}"] = (
                    f"Setting {key} is now {_shown(present)}; "
                    f"the fact was recorded with {_shown(recorded)}."
                )
        return out


# ---- the sweep ---------------------------------------------------------------


def _mark(engine: Engine, fact_id: str, causes: dict[str, str]) -> None:
    """One fact, one transaction: the locked row decides what is still new."""
    with memory.transaction(engine) as conn:
        fact = memory.lock_fact(conn, fact_id)
        if fact is None or fact["state"] != "current":
            return
        doc = fact["doc"]
        owner_rule = fact["kind"] == "owner_rule"
        known = set(doc.get("settled_causes") or [])
        noted = doc.get("doubt_causes") or []
        if owner_rule:
            known.update(noted)
        new = {key: said for key, said in causes.items() if key not in known}
        if not new:
            return
        said = " ".join(new.values())
        if owner_rule:
            note = " ".join(filter(None, (doc.get("source_note"), said)))
            action, state = "source_note", None
            changes = {"source_note": note, "doubt_causes": [*noted, *new]}
        else:
            action, state = "doubt", "doubtful"
            changes = {"doubt_reason": said, "doubt_causes": list(new)}
        memory.save_fact(
            conn, action, fact, "fubala", "system", state=state, doc=changes, reason=said
        )


def sweep(engine: Engine, git: bool) -> None:
    """Judge every current fact; `git` also looks for reverted landings."""
    _changed.clear()  # first: a change during the sweep asks for another one
    try:
        with engine.connect() as conn:
            query = select(
                memory_facts.c.id, memory_facts.c.doc, memory.IS_LANDING.label("landing")
            ).where(memory_facts.c.state == "current")
            facts = conn.execute(query).all()
        if not facts:
            return
        with Session(engine) as db:
            world = _World(db, [doc for _, doc, _ in facts], git)
        world.settings = load_settings(engine)
    except Exception:
        _changed.set()  # nothing was judged: the next tick tries again
        raise
    world.read_git()
    for fact_id, doc, landing in facts:
        try:
            if causes := world.causes(doc, landing):
                _mark(engine, fact_id, causes)
        except Exception:  # noqa: BLE001 - one fact must not stop the others
            log.exception("memory sources: fact %s not judged", fact_id)
