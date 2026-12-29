"""Run by test_suite_db_guard.py by explicit path only (the name keeps it out
of collection): a test that opens a foreign database and hides the error."""

import contextlib
import os
from pathlib import Path

from sqlalchemy import create_engine


def test_foreign_engine_swallowed():
    with contextlib.suppress(Exception):
        create_engine("postgresql+psycopg://fubala:s3cretpw@127.0.0.1:1/live")


def test_runs_after():
    Path(os.environ["FUBALA_PROBE_MARKER"]).write_text("ran")
