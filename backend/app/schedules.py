"""Scheduled stories: at each cron match of a Schedule one urgent story is filed.

`fire_due` runs on the runner tick. A schedule fires when the first cron match
after its `anchor_at` has passed; the firing moves the anchor to now, so any
number of missed slots gives one catch-up. A firing whose previous story is
still open is recorded as a skip instead.

A schedule with an "open pull requests" input block reads the project's forge
at firing time (read-only calls) and pastes the matching pull requests into
the story; no match is a skip, a forge error is a failed firing.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, date, datetime, timedelta
from typing import NamedTuple
from zoneinfo import ZoneInfo

from sqlalchemy.engine import Engine
from sqlmodel import Session, col, select

from . import forge_errors
from .events import bus
from .forge import Forge, ForgeUnsupported, forge_for
from .guardrails import redact_secrets
from .maintenance_epic import get_or_create_maintenance_epic
from .models import (
    Project,
    Schedule,
    ScheduleFiring,
    Story,
    StoryPriority,
    StoryStatus,
)

log = logging.getLogger(__name__)

FIRE_CHECK_INTERVAL = 30.0
FIRINGS_KEPT = 100
# a schedule fires again only once its newest story is in one of these
CLOSED = (StoryStatus.DONE, StoryStatus.FAILED, StoryStatus.SUPERSEDED)
RUNNING = (StoryStatus.IN_PROGRESS, StoryStatus.AI_REVIEW, StoryStatus.EXECUTING)
# next_match gives up after this many days (4 years)
SEARCH_DAYS = 4 * 366
# caps on the diffs pasted into a story: per file, and over all pull requests
DIFF_PER_FILE_BYTES = 4000
DIFF_TOTAL_BYTES = 40000
# raw diff bytes read per pull request before the caps apply
DIFF_FETCH_BYTES = 10 * DIFF_TOTAL_BYTES

_FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day", 1, 31), ("month", 1, 12), ("weekday", 0, 7))


class Cron(NamedTuple):
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = Sunday
    day_restricted: bool
    weekday_restricted: bool


def _number(text: str, name: str) -> int:
    if not (text.isascii() and text.isdigit()):
        raise ValueError(f"cron {name} field: {text!r} is not a number")
    return int(text)


def _field(spec: str, name: str, lo: int, hi: int) -> frozenset[int]:
    out: set[int] = set()
    for part in spec.split(","):
        rng, slash, step_text = part.partition("/")
        step = _number(step_text, name) if slash else 1
        if step < 1:
            raise ValueError(f"cron {name} field: step must be at least 1")
        if rng == "*":
            first, last = lo, hi
        elif "-" in rng:
            a, _, b = rng.partition("-")
            first, last = _number(a, name), _number(b, name)
        else:
            first = _number(rng, name)
            last = hi if slash else first
        if not lo <= first <= last <= hi:
            raise ValueError(f"cron {name} field: {part!r} is outside {lo}-{hi}")
        out.update(range(first, last + 1, step))
    return frozenset(out)


def parse_cron(expr: str) -> Cron:
    """Parse a 5-field cron expression (`*`, numbers, `a-b`, lists, `/n`;
    weekday 0-7, 0 and 7 both Sunday). Names and @macros raise ValueError."""
    parts = (expr or "").split()
    if len(parts) != 5:
        raise ValueError("cron must have 5 fields: minute hour day month weekday")
    sets = [_field(part, name, lo, hi) for part, (name, lo, hi) in zip(parts, _FIELDS, strict=True)]
    return Cron(
        sets[0],
        sets[1],
        sets[2],
        sets[3],
        frozenset(d % 7 for d in sets[4]),
        not parts[2].startswith("*"),
        not parts[4].startswith("*"),
    )


def _zone(tz: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz)
    except Exception as e:  # noqa: BLE001 - zoneinfo raises several types for a bad key
        raise ValueError(f"unknown timezone {tz!r}") from e


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _day_matches(cron: Cron, day: date) -> bool:
    if day.month not in cron.months:
        return False
    on_day = day.day in cron.days
    on_weekday = (day.weekday() + 1) % 7 in cron.weekdays
    if cron.day_restricted and cron.weekday_restricted:
        return on_day or on_weekday
    return on_day and on_weekday


def next_match(cron: str, tz: str, after: datetime) -> datetime:
    """The first match of `cron` strictly after `after`, as aware UTC. The
    expression is matched against local wall time in `tz`. ValueError for a
    bad expression, an unknown timezone or no match within 4 years."""
    parsed = parse_cron(cron)
    zone = _zone(tz)
    after = _as_utc(after)
    day = after.astimezone(zone).date()
    for _ in range(SEARCH_DAYS):
        if _day_matches(parsed, day):
            matches = [
                at
                for hour in parsed.hours
                for minute in parsed.minutes
                if (
                    at := datetime(
                        day.year, day.month, day.day, hour, minute, tzinfo=zone
                    ).astimezone(UTC)
                )
                > after
            ]
            if matches:
                return min(matches)
        day += timedelta(days=1)
    raise ValueError("cron never matches")


def scheduled_holds(stories: list[Story], waiting: list[Story]) -> set[str]:
    """Ids of the queued scheduled stories in `waiting` (pickup order) that
    must not launch now: at most one scheduled story per project runs at a
    time. `stories` is every candidate, to see which projects have one in a
    running status. Pure."""
    busy = {s.project_id for s in stories if s.schedule_id and s.status in RUNNING}
    held: set[str] = set()
    for story in waiting:
        if not story.schedule_id:
            continue
        if story.project_id in busy:
            held.add(story.id)
        else:
            busy.add(story.project_id)
    return held


def _file_diffs(diff: str) -> list[tuple[str, str]]:
    """(file name, text) per `diff --git` section of a diff."""
    out: list[tuple[str, str]] = []
    for part in re.split(r"(?m)^(?=diff --git )", diff):
        if not part.strip():
            continue
        first = part.split("\n", 1)[0]
        name = first.rpartition(" b/")[2] if first.startswith("diff --git ") else "(diff)"
        out.append((name, part))
    return out


def _age(created_at: object, now: datetime) -> str:
    try:
        created = _as_utc(datetime.fromisoformat(str(created_at)))
    except ValueError:
        return "unknown"
    return f"{max(0, (now - created).days)} days"


def _pull_sections(
    forge: Forge,
    api_base: str | None,
    repo: str | None,
    token_file: str | None,
    prefix: str,
    now: datetime,
) -> list[str]:
    """One Markdown section per open pull request whose head branch starts
    with `prefix`: number, title, head branch, age, files, capped diff and CI
    status. Read-only forge calls; a forge or token error propagates."""
    if not (api_base and repo and token_file):
        raise forge_errors.PullRequestError(
            "project has no pull request settings (pr_api_base, pr_repo, pr_token_file)"
        )
    token = forge_errors.read_token(token_file)
    pulls = [
        p
        for p in forge.list_open_pulls(api_base, repo, token)
        if str(p.get("head_ref") or "").startswith(prefix)
    ]
    sections: list[str] = []
    budget = DIFF_TOTAL_BYTES
    for pull in pulls:
        number, head_sha = pull["number"], pull.get("head_sha")
        files = forge.pull_files(api_base, repo, token, number)
        raw = forge.pull_diff(api_base, repo, token, number, DIFF_FETCH_BYTES)
        status = forge.combined_status(api_base, repo, token, head_sha) if head_sha else None
        if status == "failure":
            detail = forge.status_description(api_base, repo, token, head_sha)
            status += f" ({detail})" if detail else ""
        shown: list[str] = []
        cuts: list[str] = []
        omitted: list[str] = []
        for name, text in _file_diffs(redact_secrets(raw)):
            data = text.encode("utf-8")
            cut = len(data) > DIFF_PER_FILE_BYTES
            if cut:
                data = data[:DIFF_PER_FILE_BYTES]
            if len(data) > budget:
                omitted.append(name)
                continue
            budget -= len(data)
            shown.append(data.decode("utf-8", "ignore").rstrip("\n") + "\n")
            if cut:
                cuts.append(f"diff of {name} truncated at {DIFF_PER_FILE_BYTES} bytes")
        if omitted:
            cuts.append(f"diffs of {', '.join(omitted)} omitted (total cap)")
        if len(raw.encode("utf-8")) >= DIFF_FETCH_BYTES:
            cuts.append(f"diff read stopped at {DIFF_FETCH_BYTES} bytes, later files are missing")
        lines = [
            f"### PR #{number}: {pull.get('title') or ''}",
            f"- head branch: {pull.get('head_ref')}",
            f"- age: {_age(pull.get('created_at'), now)}",
            f"- CI status: {status or 'none'}",
            f"- changed files ({len(files)}): {', '.join(files) or 'none'}",
        ]
        if shown:
            lines += ["", "```diff", "".join(shown).rstrip("\n"), "```"]
        lines += [f"- {cut}" for cut in cuts]
        sections.append("\n".join(lines))
    return sections


def _fire(db: Session, schedule: Schedule, now: datetime) -> dict | None:
    """Record one firing of a due schedule; the filed story's payload, or None."""
    from .runner import record_event, story_payload

    schedule.anchor_at = now
    db.add(schedule)
    firing = ScheduleFiring(schedule_id=schedule.id, fired_at=now, outcome="skipped")
    block = json.loads(schedule.input_block) if schedule.input_block else None
    description = schedule.description
    project = db.get(Project, schedule.project_id)
    previous = db.exec(
        select(Story)
        .where(Story.schedule_id == schedule.id)
        .order_by(col(Story.created_at).desc())
    ).first()
    story = None
    if project is None:
        firing.reason = "skipped: project not found"
    elif previous is not None and previous.status not in CLOSED:
        firing.reason = f"skipped: previous run {previous.id} still open"
    elif block is not None:
        try:
            forge = forge_for(project)
            api_base, repo, token_file = (
                project.pr_api_base,
                project.pr_repo,
                project.pr_token_file,
            )
            # the anchor move is committed before any forge call: a crash
            # cannot leave the schedule due again, and no transaction stays
            # open during the HTTP calls
            db.commit()
            sections = _pull_sections(forge, api_base, repo, token_file, block["head_prefix"], now)
        except (forge_errors.PullRequestError, ForgeUnsupported, OSError) as e:
            firing.outcome = "failed"
            firing.reason = "failed: " + redact_secrets(str(e))
        else:
            if sections:
                description = redact_secrets(
                    "\n\n".join([schedule.description, "## Open pull requests", *sections])
                )
            else:
                firing.reason = "skipped: no matching pull request"
    if project is not None and firing.reason is None:
        suffix = f" {now.astimezone(_zone(schedule.timezone)).date().isoformat()}"
        epic_id, _ = get_or_create_maintenance_epic(db.connection(), project.id)
        story = Story(
            title=schedule.title[: 200 - len(suffix)] + suffix,
            description=description,
            acceptance=schedule.acceptance,
            kind=schedule.kind,
            priority=StoryPriority.URGENT,
            status=StoryStatus.QUEUED,
            queued_at=now,
            schedule_id=schedule.id,
            tier=1,
            tier_reason=f"scheduled: {schedule.name}",
            created_by="agent",
            filed_by=f"schedule:{schedule.name}",
            project_id=project.id,
            epic_id=epic_id,
            gate_spec=schedule.gate_spec,
            gate_code=schedule.gate_code,
        )
        db.add(story)
        db.flush()
        record_event(
            db,
            story.id,
            "created",
            {"title": story.title, "status": story.status, "tier": story.tier},
        )
        firing.outcome = "filed"
        firing.story_id = story.id
        causes = [
            cause
            for cause, on in (
                ("project is disabled", project.enabled is False),
                ("merge train is paused", bool(project.train_paused)),
            )
            if on
        ]
        if causes:
            firing.reason = "filed into a paused project: " + ", ".join(causes)
            record_event(
                db,
                story.id,
                "note",
                {"schedule": schedule.name, "feedback": False, "reason": firing.reason},
            )
    db.add(firing)
    db.flush()
    stale = db.exec(
        select(ScheduleFiring)
        .where(ScheduleFiring.schedule_id == schedule.id)
        .order_by(col(ScheduleFiring.fired_at).desc())
        .offset(FIRINGS_KEPT)
    ).all()
    for old in stale:
        db.delete(old)
    payload = story_payload(story) if story is not None else None
    db.commit()
    return payload


def fire_due(engine: Engine, now: datetime) -> None:
    """Fire every enabled schedule whose next match after its anchor is at or
    before `now`; one failing schedule never stops the rest."""
    now = _as_utc(now)
    with Session(engine) as db:
        ids = list(db.exec(select(Schedule.id).where(col(Schedule.enabled).is_(True))).all())
    for schedule_id in ids:
        try:
            with Session(engine) as db:
                schedule = db.get(Schedule, schedule_id)
                if schedule is None or not schedule.enabled:
                    continue
                if next_match(schedule.cron, schedule.timezone, schedule.anchor_at) > now:
                    continue
                payload = _fire(db, schedule, now)
            if payload is not None:
                bus.publish("story", {"story": payload})
                log.info("schedule %s: filed story %s", schedule_id, payload["id"])
        except Exception:  # noqa: BLE001 - one schedule never sinks the sweep
            log.exception("schedule %s: firing failed", schedule_id)
