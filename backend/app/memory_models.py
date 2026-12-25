"""Memory tables (Postgres only).

Core tables on their OWN MetaData, never SQLModel.metadata: JSONB and TSVECTOR
do not exist on SQLite. No foreign keys to projects or epics:
tools/sqlite_to_pg.py truncates with CASCADE and would wipe the memory.
"""

from sqlalchemy import (
    Column,
    Computed,
    DateTime,
    Identity,
    Index,
    Integer,
    MetaData,
    String,
    Table,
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
