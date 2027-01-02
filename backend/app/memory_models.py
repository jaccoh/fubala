"""Memory tables (Postgres only).

Core tables on their OWN MetaData, never SQLModel.metadata: JSONB and TSVECTOR
do not exist on SQLite. No foreign keys to projects or epics:
tools/sqlite_to_pg.py truncates with CASCADE and would wipe the memory.
"""

from sqlalchemy import (
    Boolean,
    Column,
    Computed,
    DateTime,
    Identity,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR

memory_metadata = MetaData()

_SEARCHED = " || ' ' || ".join(
    f"coalesce({part}, '')"
    for part in (
        "doc->>'text'",
        "doc->>'words'",
        "doc->>'why'",
        "(doc->'tags')::text",
        "doc->'source'->>'quote'",
    )
)

memory_facts = Table(
    "memory_facts",
    memory_metadata,
    Column("id", String, primary_key=True),
    Column("scope", String, nullable=False),
    Column("project_id", String),
    Column("epic_id", String),
    Column("kind", String, nullable=False),
    Column("state", String, nullable=False),
    Column("doc", JSONB, nullable=False),
    Column(
        "tsv",
        TSVECTOR,
        Computed(
            f"to_tsvector('english', {_SEARCHED}) || to_tsvector('dutch', {_SEARCHED})",
            persisted=True,
        ),
    ),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Index("ix_memory_facts_tsv", "tsv", postgresql_using="gin"),
)

# append-only: no code updates or deletes rows
memory_log = Table(
    "memory_log",
    memory_metadata,
    Column("id", Integer, Identity(), primary_key=True),
    Column("fact_id", String, nullable=False, index=True),
    Column("action", String, nullable=False),
    Column("before", JSONB),
    Column("after", JSONB),
    Column("by", String, nullable=False),
    Column("role", String, nullable=False),
    Column("reason", String),
    Column("at", DateTime(timezone=True), nullable=False),
)

# given, cited and wrong per story stage; the unique index keeps a rerun from
# counting twice
memory_uses = Table(
    "memory_uses",
    memory_metadata,
    Column("id", Integer, Identity(), primary_key=True),
    Column("event", String, nullable=False),
    Column("fact_id", String),
    Column("story_id", String, nullable=False),
    Column("role", String, nullable=False),
    Column("query", String),
    Column("at", DateTime(timezone=True), nullable=False),
    Index("ux_memory_uses", "story_id", "role", "event", "fact_id", unique=True),
)

# derived from stories, notes and briefs (memory_index.py); can always be rebuilt
memory_texts = Table(
    "memory_texts",
    memory_metadata,
    Column("source_type", String, primary_key=True),  # story | spec | note | brief
    Column("source_id", String, primary_key=True),
    Column("story_id", String, index=True),  # NULL for briefs
    Column("project_id", String),
    Column("epic_id", String),
    Column("title", String, nullable=False),
    Column("source_at", DateTime(timezone=True), nullable=False),
    Column("tsv", TSVECTOR, nullable=False),
    Index("ix_memory_texts_tsv", "tsv", postgresql_using="gin"),
)

# one row per event the capture sweep turned into a fact or skipped
memory_captures = Table(
    "memory_captures",
    memory_metadata,
    # story_event:<id> | epic_event:<id> | brief:<project_id>:<kind>:<hash>
    Column("event_key", String, primary_key=True),
    Column("moment", String, nullable=False),
    Column("fact_id", String, index=True),
    Column("skipped", String),  # secret | duplicate
    Column("at", DateTime(timezone=True), nullable=False),
)

# one row per session of the daily batch (memory_batch.py)
memory_runs = Table(
    "memory_runs",
    memory_metadata,
    Column("id", Integer, Identity(), primary_key=True),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    Column("state", String, nullable=False),  # running | done | failed | interrupted
    Column("model", String, nullable=False),
    Column("tokens_in", Integer, nullable=False),
    Column("tokens_out", Integer, nullable=False),
    Column("estimated", Boolean, nullable=False),  # no usage came back
    Column("counts", JSONB, nullable=False),
    Column("refused", JSONB, nullable=False),  # candidate ids
    Column("error", String),
)

# two facts that contradict each other (memory_contradictions.py)
memory_contradictions = Table(
    "memory_contradictions",
    memory_metadata,
    Column("id", String, primary_key=True),
    Column("first_id", String, nullable=False),  # the two fact ids, sorted
    Column("second_id", String, nullable=False),
    Column("state", String, nullable=False),  # open | owner | settled
    Column("reporter", String, nullable=False),
    Column("outcome", String),
    Column("reason", String),
    Column("by", String),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("settled_at", DateTime(timezone=True)),
    # an answered pair never returns
    UniqueConstraint("first_id", "second_id"),
)

# extra batch tokens, at most one grant per brief version (memory_brief.py)
memory_budgets = Table(
    "memory_budgets",
    memory_metadata,
    Column("project_id", String, primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("tokens", Integer, nullable=False),
    Column("by", String, nullable=False),
    Column("role", String, nullable=False),
    Column("at", DateTime(timezone=True), nullable=False),
)
