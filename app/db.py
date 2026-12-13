"""Postgres storage.

`open_async()` gives the app's async connection: `await db.execute(...)` and `async with db.execute(...) as cur`.
Each statement commits on its own. `connect()` is the synchronous version, a transaction per block.
Queries use `?` placeholders; rows read by position, by column name and through dict().

Settings:
  DATABASE_URL or DATABASE_URL_FILE  the Postgres connection string. For Neon, use the direct (non "-pooler")
                                     endpoint.
  DB_SCHEMA                          the schema for this app's tables (default agent_teams)
  DB_POOL                            connections in the pool (default 10)
"""
from __future__ import annotations

import os
import re
import threading
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg import sql as pgsql
from psycopg.conninfo import make_conninfo
from psycopg_pool import AsyncConnectionPool, ConnectionPool


def url() -> str:
    value = os.environ.get("DATABASE_URL", "")
    path = os.environ.get("DATABASE_URL_FILE", "")
    if not value and path and Path(path).is_file():
        value = Path(path).read_text(encoding="utf-8").strip()
    if not value.startswith(("postgres://", "postgresql://")):
        raise RuntimeError("DATABASE_URL (or DATABASE_URL_FILE) must be a Postgres connection string")
    return value


def schema() -> str:
    name = os.environ.get("DB_SCHEMA", "agent_teams")
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", name):
        raise RuntimeError("DB_SCHEMA must be a lowercase identifier")
    return name


def conninfo() -> str:
    """The connection string with this service's schema as the search path (used by the checkpointer too)."""
    return make_conninfo(url(), options=f"-c search_path={schema()}")


class Row(tuple):
    """A result row readable by position, by column name and as a mapping, like sqlite3.Row."""

    __slots__ = ()
    _names: tuple[str, ...] = ()
    _index: dict[str, int] = {}

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                return tuple.__getitem__(self, self._index[key])
            except KeyError:
                raise IndexError(f"No column named {key}") from None
        return tuple.__getitem__(self, key)

    def keys(self):
        return list(self._names)

    def get(self, key, default=None):
        return self[key] if key in self._index else default


def row_factory(cursor):
    if cursor.description is None:
        return lambda values: values
    names = tuple(c.name for c in cursor.description)
    cls = type("Row", (Row,), {"__slots__": (), "_names": names, "_index": {n: i for i, n in enumerate(names)}})
    return cls


def translate(query: str, with_params: bool) -> str:
    """SQLite-style `?` placeholders to psycopg's `%s`, leaving quoted text alone."""
    if not with_params:
        return query
    parts = query.split("'")
    for i, part in enumerate(parts):
        part = part.replace("%", "%%")
        parts[i] = part.replace("?", "%s") if i % 2 == 0 else part
    return "'".join(parts)


def _ensure_schema() -> None:
    with psycopg.connect(url(), autocommit=True) as conn:
        try:
            conn.execute(pgsql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(pgsql.Identifier(schema())))
        except (psycopg.errors.UniqueViolation, psycopg.errors.DuplicateSchema):
            pass  # another process created it at the same moment


# ------------------------------------------------------------------------------------------- async

class Result:
    """A finished statement: its rows are read already, so the connection is back in the pool."""

    def __init__(self, rows, rowcount):
        self._rows, self._at, self.rowcount = rows, 0, rowcount

    async def fetchone(self):
        if self._at >= len(self._rows):
            return None
        self._at += 1
        return self._rows[self._at - 1]

    async def fetchall(self):
        rows, self._at = self._rows[self._at:], len(self._rows)
        return rows

    def __aiter__(self):
        return self

    async def __anext__(self):
        row = await self.fetchone()
        if row is None:
            raise StopAsyncIteration
        return row


class _Statement:
    """What `db.execute` returns: awaitable, and usable as `async with db.execute(...) as cur`."""

    def __init__(self, db: "AsyncDatabase", query: str, params):
        self.db, self.query, self.params = db, query, params

    async def _run(self) -> Result:
        async with self.db.pool.connection() as conn:
            async with conn.cursor(row_factory=row_factory) as cur:
                await cur.execute(translate(self.query, self.params is not None), self.params)
                rows = await cur.fetchall() if cur.description is not None else []
                return Result(rows, cur.rowcount)

    def __await__(self):
        return self._run().__await__()

    async def __aenter__(self) -> Result:
        return await self._run()

    async def __aexit__(self, *exc):
        return False


class AsyncDatabase:
    def __init__(self, pool: AsyncConnectionPool):
        self.pool = pool

    def execute(self, query: str, params=None) -> _Statement:
        return _Statement(self, query, params)

    async def commit(self) -> None:
        """Statements commit on their own."""

    async def close(self) -> None:
        await self.pool.close()


async def open_async(min_size: int = 1, max_size: int | None = None) -> AsyncDatabase:
    _ensure_schema()
    size = max_size or max(2, int(os.environ.get("DB_POOL", "10")))
    pool = AsyncConnectionPool(conninfo(), min_size=min_size, max_size=size, open=False, name="agent-teams",
                               kwargs={"autocommit": True, "prepare_threshold": None})
    await pool.open()
    return AsyncDatabase(pool)


# -------------------------------------------------------------------------------------------- sync

class Connection:
    def __init__(self, conn: psycopg.Connection):
        self.raw = conn

    def execute(self, query: str, params=None):
        return self.raw.execute(translate(query, params is not None), params)

    def lock(self, name: str) -> None:
        """Serialise this transaction with every other one that takes the same named lock."""
        self.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (schema() + ":" + name,))


_sync: dict[str, ConnectionPool] = {}
_sync_lock = threading.Lock()


@contextmanager
def connect():
    """A transaction: committed when the block ends, rolled back if it raises."""
    key = conninfo()
    with _sync_lock:
        if key not in _sync:
            _ensure_schema()
            _sync[key] = ConnectionPool(key, min_size=1, max_size=4, open=True, timeout=30, name="agent-teams-sync",
                                        kwargs={"prepare_threshold": None, "row_factory": row_factory})
    with _sync[key].connection() as conn:
        yield Connection(conn)


def close_sync() -> None:
    with _sync_lock:
        for pool in _sync.values():
            pool.close()
        _sync.clear()
