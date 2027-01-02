"""One-shot copy of a Fubala SQLite database into Postgres, then verify it.

Run from backend/:
    uv run python tools/sqlite_to_pg.py --sqlite PATH --pg-url URL [--verify-only]

Exit codes: 0 = verified, 1 = mismatch or copy error, 2 = usage error.
"""

import argparse
import hashlib
import json
import sys
import warnings
from datetime import UTC, date, datetime
from pathlib import Path

from sqlalchemy import Integer, Table, create_engine, inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SAWarning
from sqlmodel import SQLModel

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.db import _pg_url, init_db  # noqa: E402
from app.migrations import schema_migrations  # noqa: E402

BATCH = 1000
NULL_MARK = "\x00NULL"

DESCRIPTION = """\
Copy every table of a Fubala SQLite file into Postgres, reset the sequences, and
compare row counts and an ordered-row SHA-256 per table.

WARNING: the copy runs TRUNCATE ... CASCADE on the target and takes locks. Never run
it against a live Fubala instance: stop the backend first. Re-running truncates the
target again and gives the same result. The SQLite file is opened read-only.
"""


class CopyError(Exception):
    pass


def _pk_columns(table: Table):
    return list(table.primary_key.columns)


def _ordered_select(table: Table):
    return select(table).order_by(*_pk_columns(table))


def _norm(value) -> str:
    if value is None:
        return NULL_MARK
    if isinstance(value, bool):
        return f"b:{int(value)}"
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(UTC).replace(tzinfo=None)
        return f"t:{value.isoformat()}"
    if isinstance(value, date):
        return f"d:{value.isoformat()}"
    if isinstance(value, bytes | bytearray | memoryview):
        return f"x:{bytes(value).hex()}"
    if isinstance(value, dict | list):
        return f"j:{json.dumps(value, sort_keys=True)}"
    if isinstance(value, int):
        return f"i:{value}"
    if isinstance(value, float):
        return f"f:{value!r}"
    return f"s:{value}"


def table_digest(engine: Engine, table: Table) -> tuple[int, str]:
    """Row count and SHA-256 over all rows ordered by PK, in metadata column order."""
    digest = hashlib.sha256()
    count = 0
    with engine.connect() as conn:
        result = conn.execution_options(stream_results=True, yield_per=BATCH).execute(
            _ordered_select(table)
        )
        for row in result:
            digest.update(json.dumps([_norm(v) for v in row]).encode())
            digest.update(b"\n")
            count += 1
    return count, digest.hexdigest()


def sorted_tables() -> list[Table]:
    with warnings.catch_warnings():
        warnings.simplefilter("error", SAWarning)
        try:
            return list(SQLModel.metadata.sorted_tables)
        except SAWarning as exc:
            raise CopyError(f"foreign key cycle in the metadata: {exc}") from None


def check_tables(sqlite_engine: Engine, tables: list[Table]) -> None:
    present = {n for n in inspect(sqlite_engine).get_table_names() if not n.startswith("sqlite_")}
    present.discard(schema_migrations.name)  # the target keeps its own record
    known = {t.name for t in tables}
    extra = sorted(present - known)
    if extra:
        raise CopyError(f"SQLite tables not in the metadata (data would be dropped): {extra}")
    missing = sorted(known - present)
    if missing:
        raise CopyError(f"tables missing from the SQLite file: {missing}")


def copy(sqlite_engine: Engine, pg_engine: Engine, tables: list[Table]) -> None:
    init_db(pg_engine)
    quote = pg_engine.dialect.identifier_preparer.quote
    names = ", ".join(quote(t.name) for t in tables)
    with pg_engine.begin() as pg, sqlite_engine.connect() as src:
        pg.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
        # unmarked: the next start runs the baseline on the copied data
        if inspect(pg).has_table(schema_migrations.name):
            pg.execute(schema_migrations.delete())
        for table in tables:
            try:
                result = src.execution_options(stream_results=True, yield_per=BATCH).execute(
                    _ordered_select(table)
                )
                cols = [c.key for c in table.columns]
                for part in result.partitions(BATCH):
                    pg.execute(table.insert(), [dict(zip(cols, row, strict=True)) for row in part])
            except Exception as exc:
                raise CopyError(f"table {table.name}: {type(exc).__name__}: {exc}") from exc
        for table in tables:
            pk = _pk_columns(table)
            if (
                len(pk) == 1
                and isinstance(pk[0].type, Integer)
                and pk[0].autoincrement is not False
            ):
                col, tbl = quote(pk[0].name), quote(table.name)
                pg.execute(
                    text(
                        f"SELECT setval(pg_get_serial_sequence(:t, :c), COALESCE(MAX({col}), 1), "
                        f"MAX({col}) IS NOT NULL) FROM {tbl}"
                    ),
                    {"t": tbl, "c": pk[0].name},
                )


def verify(sqlite_engine: Engine, pg_engine: Engine, tables: list[Table]) -> bool:
    ok = True
    for table in tables:
        n_src, h_src = table_digest(sqlite_engine, table)
        n_dst, h_dst = table_digest(pg_engine, table)
        good = n_src == n_dst and h_src == h_dst
        ok &= good
        print(
            f"{table.name}: sqlite={n_src} pg={n_dst} "
            f"sha={h_src[:12]}/{h_dst[:12]} {'OK' if good else 'MISMATCH'}"
        )
    return ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sqlite_to_pg.py",
        description=DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--sqlite", required=True, help="path to the SQLite file")
    parser.add_argument("--pg-url", required=True, help="Postgres URL of the target database")
    parser.add_argument("--verify-only", action="store_true", help="skip the copy, only verify")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    sqlite_path = Path(args.sqlite)
    if not sqlite_path.is_file():
        print(f"usage error: SQLite file not found: {sqlite_path}", file=sys.stderr)
        return 2
    try:
        url = _pg_url(args.pg_url)
    except ValueError as exc:
        print(f"usage error: {exc}", file=sys.stderr)
        return 2
    secret = url.password

    def scrub(msg: str) -> str:
        return msg.replace(secret, "***") if secret else msg

    print(f"target: {url.render_as_string(hide_password=True)}")
    sqlite_engine = create_engine(f"sqlite:///file:{sqlite_path.resolve()}?mode=ro&uri=true")
    pg_engine = create_engine(url)
    try:
        tables = sorted_tables()
        check_tables(sqlite_engine, tables)
        if not args.verify_only:
            copy(sqlite_engine, pg_engine, tables)
        return 0 if verify(sqlite_engine, pg_engine, tables) else 1
    except Exception as exc:
        print(scrub(f"error: {exc}"), file=sys.stderr)
        return 1
    finally:
        sqlite_engine.dispose()
        pg_engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
