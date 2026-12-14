"""Structured children block of a headless prep spec.

A Claude Max spec session has read-only tools and cannot call create_story, so
it ends its spec with one fenced block (info string `fubala-children`) holding
a JSON array. The runner parses it and creates the children itself.
"""

import json
import re

from sqlmodel import Session

from .maintenance_epic import get_or_create_maintenance_epic
from .models import Project, Story, StoryKind

MAX_CHILDREN = 20
ALLOWED_KEYS = ("title", "description", "acceptance", "kind", "depends_on")
KINDS = ("code", "info", "prep")
FENCE = "fubala-children"

_BLOCK = re.compile(
    r"^[ \t]*```" + FENCE + r"[ \t]*\n(.*?)^[ \t]*```[ \t]*$\n?",
    re.MULTILINE | re.DOTALL,
)


def parse_children_block(text: str) -> tuple[list[tuple[int, dict]], list[str], str]:
    """(entries, errors, stripped_text). Entries are (position, entry) pairs,
    position being the 1-based place in the original block. Only the first block is read; every
    block is removed from the text. A refused entry is skipped and named in
    the errors; malformed JSON yields no entries at all."""
    text = text or ""
    match = _BLOCK.search(text)
    stripped = _BLOCK.sub("", text).rstrip() + "\n" if match else text
    if match is None:
        return [], [], stripped
    try:
        data = json.loads(match.group(1))
    except ValueError as e:
        return [], [f"children block is not valid JSON: {e}"], stripped
    if not isinstance(data, list):
        return [], ["children block must be a JSON array"], stripped
    errors: list[str] = []
    if len(data) > MAX_CHILDREN:
        errors.append(f"too many children ({len(data)}); only the first {MAX_CHILDREN} are read")
        data = data[:MAX_CHILDREN]
    entries: list[tuple[int, dict]] = []
    for i, entry in enumerate(data, 1):
        if not isinstance(entry, dict):
            errors.append(f"child {i}: must be a JSON object")
            continue
        bad = sorted(k for k in entry if k not in ALLOWED_KEYS)
        if bad:
            errors.append(
                f"child {i}: key not allowed: {', '.join(bad)} "
                f"(allowed: {', '.join(ALLOWED_KEYS)})"
            )
            continue
        if "kind" in entry and entry["kind"] not in KINDS:
            errors.append(f"child {i}: kind must be one of {'|'.join(KINDS)}")
            continue
        if "depends_on" in entry and not isinstance(entry["depends_on"], list):
            errors.append(f"child {i}: depends_on must be a list")
            continue
        entries.append((i, entry))
    return entries, errors, stripped


def create_child(engine, parent_id: str, entry: dict) -> tuple[str | None, str | None]:
    """Create one child of the prep story `parent_id`: (id, None) or
    (None, error). The parent's project and epic are forced, and the child
    must list the parent in depends_on."""
    from .events import bus
    from .registry import ProviderRegistry
    from .runner import story_payload
    from .settings_store import load_settings

    title = (entry.get("title") or "").strip()[:200]
    description = (entry.get("description") or "").strip()
    if not title or not description:
        return None, "title and description are required"
    kind = entry.get("kind")
    if kind not in StoryKind.ALL or kind == StoryKind.TASK:
        kind = StoryKind.CODE
    deps = [str(d).strip() for d in (entry.get("depends_on") or []) if str(d).strip()]
    epic_id = (str(entry.get("epic_id")).strip() or None) if entry.get("epic_id") else None
    model = ProviderRegistry(engine).story_default_model(load_settings(engine))
    if parent_id not in deps:
        return None, (
            "children of a prep story must list its id in depends_on: "
            f"depends_on=[{parent_id!r}]"
        )
    with Session(engine) as db:
        parent = db.get(Story, parent_id)
        if parent is None:
            return None, f"no such prep story: {parent_id}"
        if parent.epic_id:
            if epic_id is None:
                epic_id = parent.epic_id
            elif epic_id != parent.epic_id:
                return None, f"epic_id must be the prep story's epic ({parent.epic_id})"
        project = db.get(Project, parent.project_id) if parent.project_id else None
        if epic_id is None and project is not None:
            epic_id, _ = get_or_create_maintenance_epic(db.connection(), project.id)
        for dep in deps:
            if dep != parent_id and db.get(Story, dep) is None:
                return None, f"no such story in depends_on: {dep}"
        story = Story(
            title=title,
            description=description,
            acceptance=(entry.get("acceptance") or "").strip(),
            model=model,
            created_by="agent",
            kind=kind,
            depends_on=json.dumps(deps),
            refs=json.dumps([f"story:{parent_id}"]),
            epic_id=epic_id,
            project_id=parent.project_id,
            tier=parent.tier or 1,
            tier_reason=f"inherited from prep {parent_id}",
        )
        db.add(story)
        db.commit()
        db.refresh(story)
        payload = story_payload(story)
    bus.publish("story", {"story": payload})
    return story.id, None
