"""The search index over stories, specs, notes and current briefs (Postgres only).

The index is its own stored position: a source row is work while its index row
is missing or has another time, so a late commit or a restart loses nothing.
"""

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from .guardrails import redact_secrets

BATCH = 100
BODY_CAP = 100_000  # characters; a tsvector is limited in size

_STORY = """
SELECT s.id AS source_id, s.id AS story_id, s.project_id, s.epic_id, s.title,
       {body} AS body, timezone('UTC', s.updated_at) AS source_at
FROM stories s
"""

# source type -> its rows; the times are stored without zone and hold UTC
SOURCES = {
    "story": _STORY.format(
        body="concat_ws(chr(10) || chr(10), "
        "nullif(s.description, ''), nullif(s.coder_note, ''))"
    ),
    "spec": _STORY.format(body="s.spec") + r"WHERE s.spec ~ '\S'",
    "note": """
SELECT CAST(n.id AS text) AS source_id, s.id AS story_id, s.project_id, s.epic_id,
       s.title, n.body, timezone('UTC', n.created_at) AS source_at
FROM story_notes n JOIN stories s ON s.id = n.story_id
""",
    "brief": """
SELECT p.id AS source_id, NULL AS story_id, p.id AS project_id, NULL AS epic_id,
       'Brief v' || b.version || ': ' || p.name AS title, b.body,
       timezone('UTC', b.created_at) AS source_at
FROM (SELECT DISTINCT ON (project_id) * FROM project_brief_versions
      ORDER BY project_id, version DESC) b
JOIN projects p ON p.id = b.project_id
""",
}


def _tsv(part: str, weight: str) -> str:
    return " || ".join(
        f"setweight(to_tsvector('{config}', {part}), '{weight}')"
        for config in ("english", "dutch")
    )


def _upsert(source_type: str) -> str:
    # a note is found by its body only, else a title match returns every note
    tsv = _tsv("CAST(:body AS text)", "D")
    if source_type != "note":
        tsv = f"{_tsv('CAST(:title AS text)', 'A')} || {tsv}"
    return f"""
INSERT INTO memory_texts (source_type, source_id, story_id, project_id, epic_id,
                          title, source_at, tsv)
VALUES ('{source_type}', :source_id, :story_id, :project_id, :epic_id,
        CAST(:title AS text), :source_at, {tsv})
ON CONFLICT (source_type, source_id) DO UPDATE SET
    story_id = excluded.story_id, project_id = excluded.project_id,
    epic_id = excluded.epic_id, title = excluded.title,
    source_at = excluded.source_at, tsv = excluded.tsv
"""


def source_body(conn: Connection, source_type: str, source_id: str) -> str:
    query = f"SELECT src.body FROM ({SOURCES[source_type]}) src WHERE src.source_id = :id"
    return conn.scalar(text(query), {"id": source_id}) or ""


def index_batch(engine: Engine) -> int:
    """Index at most BATCH changed source rows in one transaction; how many."""
    with engine.begin() as conn:
        # an emptied spec loses its row
        done = conn.execute(
            text(r"""
DELETE FROM memory_texts WHERE source_type = 'spec' AND source_id IN (
    SELECT s.id FROM stories s
    JOIN memory_texts m ON m.source_type = 'spec' AND m.source_id = s.id
    WHERE coalesce(s.spec, '') !~ '\S' LIMIT :limit)
"""),
            {"limit": BATCH},
        ).rowcount
        for source_type, source in SOURCES.items():
            if done >= BATCH:
                break
            query = f"""
SELECT src.* FROM ({source}) src
LEFT JOIN memory_texts m
    ON m.source_type = '{source_type}' AND m.source_id = src.source_id
WHERE m.source_at IS DISTINCT FROM src.source_at
ORDER BY src.source_id LIMIT :limit
"""
            rows = [
                {
                    **row,
                    "title": redact_secrets(row["title"]),
                    "body": redact_secrets(row["body"] or "")[:BODY_CAP],
                }
                for row in conn.execute(text(query), {"limit": BATCH - done}).mappings()
            ]
            if rows:
                conn.execute(text(_upsert(source_type)), rows)
                done += len(rows)
    return done


def tidy(engine: Engine) -> None:
    """Drop rows whose source is gone and follow stories that moved: deleting a
    project or epic does not touch the stories' updated_at."""
    with engine.begin() as conn:
        conn.execute(
            text("""
DELETE FROM memory_texts m WHERE
    (m.story_id IS NOT NULL
     AND NOT EXISTS (SELECT 1 FROM stories s WHERE s.id = m.story_id))
    OR (m.source_type = 'note' AND NOT EXISTS (
        SELECT 1 FROM story_notes n WHERE CAST(n.id AS text) = m.source_id))
    OR (m.source_type = 'brief' AND NOT EXISTS (
        SELECT 1 FROM project_brief_versions b WHERE b.project_id = m.source_id))
""")
        )
        moved = conn.execute(
            text("""
SELECT m.source_type, m.source_id, s.project_id, s.epic_id, s.title,
       m.project_id AS old_project_id, m.epic_id AS old_epic_id, m.title AS old_title
FROM memory_texts m JOIN stories s ON s.id = m.story_id
WHERE m.project_id IS DISTINCT FROM s.project_id
   OR m.epic_id IS DISTINCT FROM s.epic_id
   OR m.title <> s.title
""")
        ).mappings()
        # redacted here: a secret-shaped title differs from its stored form forever
        changed = [
            {**row, "title": redact_secrets(row["title"])}
            for row in moved
            if (row["project_id"], row["epic_id"], redact_secrets(row["title"]))
            != (row["old_project_id"], row["old_epic_id"], row["old_title"])
        ]
        if changed:
            conn.execute(
                text("""
UPDATE memory_texts SET project_id = :project_id, epic_id = :epic_id, title = :title
WHERE source_type = :source_type AND source_id = :source_id
"""),
                changed,
            )
