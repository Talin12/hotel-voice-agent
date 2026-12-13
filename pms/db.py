"""SQLite access: connections, schema setup, and the transaction helper every write goes through."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

# The booking claim uses UPDATE ... RETURNING, added in SQLite 3.35 (2021).
if sqlite3.sqlite_version_info < (3, 35, 0):
    raise RuntimeError(f"SQLite 3.35+ is required, this Python has {sqlite3.sqlite_version}")

# How long a writer waits for another writer's lock before giving up with "database is locked".
BUSY_TIMEOUT_SECONDS = 10.0


def connect(db_path: str | Path) -> sqlite3.Connection:
    # isolation_level=None: the sqlite3 module never opens transactions on its own;
    # write_transaction() opens them explicitly, so every transaction boundary is visible.
    conn = sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def connection(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        yield conn
    finally:
        conn.close()


def init_schema(db_path: str | Path) -> None:
    with connection(db_path) as conn:
        # WAL lets readers keep reading while one writer writes; the setting persists in the file.
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA_PATH.read_text())


@contextmanager
def write_transaction(conn: sqlite3.Connection, *, commit: bool = True) -> Iterator[sqlite3.Connection]:
    """Run a block as one all-or-nothing write transaction.

    BEGIN IMMEDIATE takes SQLite's write lock before the first statement, so writers queue
    up (for up to the busy timeout) instead of interleaving, whether they are threads or
    separate processes. A plain BEGIN takes the lock lazily at the first write, and if another
    writer committed in between, SQLite fails that upgrade with "database is locked" instead
    of waiting.

    commit=False runs exactly the same statements and then rolls back. Dry runs (previews of a
    change or a cancellation) use it, so a preview can never disagree with the real change.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT" if commit else "ROLLBACK")
