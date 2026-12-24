"""Thin PostgreSQL helpers around a psycopg connection pool."""

import atexit
import contextlib
import contextvars
import logging
import os

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

log = logging.getLogger(__name__)

SCHEMA_LOCK_ID = 0x5A17C0D  # arbitrary key for pg_advisory_lock

_pool = None
_schema_applied = False
_transaction = contextvars.ContextVar("conductor_db_transaction", default=None)

__all__ = ["init_db", "query", "query_one", "execute", "transaction", "Jsonb", "available"]


def init_db(app):
    global _pool, _schema_applied
    _schema_applied = False
    _pool = ConnectionPool(
        app.config["DATABASE_URL"],
        min_size=1,
        max_size=int(os.environ.get("CONDUCTOR_DB_POOL", "8")),
        timeout=float(os.environ.get("CONDUCTOR_DB_TIMEOUT", "10")),
        check=ConnectionPool.check_connection,  # replaces the connections lost in a database restart
        kwargs={"row_factory": dict_row, "autocommit": True},
        open=False,
    )
    atexit.register(_pool.close)
    # Not open(wait=True): that closes the pool for good when the database is down, while a pool
    # opened in the background reconnects by itself.
    _pool.open()
    try:
        with _connection():
            pass
    except psycopg.OperationalError as exc:
        log.error("database unavailable, will retry on the next request: %s", exc)


def _apply_schema(conn):
    global _schema_applied
    schema = os.path.join(os.path.dirname(__file__), "schema.sql")
    try:
        with open(schema, encoding="utf-8") as fh:
            # several gunicorn workers start together: IF NOT EXISTS alone is not race-safe
            conn.execute("SELECT pg_advisory_lock(%s)", (SCHEMA_LOCK_ID,))
            try:
                conn.execute(fh.read())
            finally:
                conn.execute("SELECT pg_advisory_unlock(%s)", (SCHEMA_LOCK_ID,))
    except psycopg.OperationalError:
        raise  # connection trouble: try again with the next connection
    except psycopg.Error as exc:
        # e.g. tables created by another role: they may well be usable, and retrying won't help
        log.error("cannot apply schema.sql: %s", exc)
    _schema_applied = True


@contextlib.contextmanager
def _connection(timeout=None):
    conn = _transaction.get()
    if conn is not None:
        yield conn
        return
    with _pool.connection(timeout) as conn:
        if not _schema_applied:
            _apply_schema(conn)
        yield conn


@contextlib.contextmanager
def transaction():
    """Run every query of the block in one transaction, rolled back if the block raises."""
    with _connection() as conn, conn.transaction():
        token = _transaction.set(conn)
        try:
            yield
        finally:
            _transaction.reset(token)


def available():
    try:
        with _connection(timeout=2) as conn:
            conn.execute("SELECT 1")
        return True
    except psycopg.Error:
        return False


def query(sql, params=None):
    with _connection() as conn:
        cur = conn.execute(sql, params)
        return cur.fetchall() if cur.description else []


def query_one(sql, params=None):
    rows = query(sql, params)
    return rows[0] if rows else None


def execute(sql, params=None):
    with _connection() as conn:
        cur = conn.execute(sql, params)
        return cur.rowcount
