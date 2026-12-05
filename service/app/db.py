"""PostgreSQL access through an asyncpg connection pool."""

import asyncio
import contextlib
import datetime
import decimal
import re
import uuid

import asyncpg

from .config import settings

_pool = None
_pool_lock = asyncio.Lock()


class QueryRejected(ValueError):
    """The query is not allowed (not a single SELECT). Maps to HTTP 400."""


class DatabaseUnavailable(RuntimeError):
    """PostgreSQL cannot be reached. Maps to HTTP 503."""


# Errors that mean "the database is not there", as opposed to "the query is bad"
CONNECTION_ERRORS = (
    OSError,
    asyncio.TimeoutError,
    asyncpg.InterfaceError,
    asyncpg.exceptions.ConnectionDoesNotExistError,
    asyncpg.exceptions.CannotConnectNowError,
    asyncpg.exceptions.TooManyConnectionsError,
)


@contextlib.contextmanager
def _unavailable_on_connection_error():
    """Turn connection failures into DatabaseUnavailable (HTTP 503)."""
    try:
        yield
    except CONNECTION_ERRORS as e:
        raise DatabaseUnavailable(f"PostgreSQL unavailable: {e!r}") from e


async def get_pool():
    """Return the pool, creating it on first use.

    Created lazily so the service still starts (and /health reports 503)
    when PostgreSQL is down, instead of crashing at startup.
    """
    global _pool
    if _pool is None:
        async with _pool_lock:
            if _pool is None:
                if not settings.postgres_dsn:
                    raise DatabaseUnavailable("POSTGRES_DSN is not set")
                try:
                    _pool = await asyncpg.create_pool(
                        settings.postgres_dsn, min_size=1, max_size=5,
                        timeout=5, command_timeout=settings.query_timeout_ms / 1000)
                except (OSError, asyncpg.PostgresError, asyncio.TimeoutError) as e:
                    raise DatabaseUnavailable(f"cannot connect to PostgreSQL: {e}") from e
    return _pool


async def close_pool():
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


async def ping():
    """Run a real query (SELECT 1). Raises DatabaseUnavailable on failure."""
    pool = await get_pool()
    try:
        async with pool.acquire(timeout=settings.health_timeout_s) as conn:
            await conn.fetchval("SELECT 1", timeout=settings.health_timeout_s)
    except CONNECTION_ERRORS + (asyncpg.PostgresError,) as e:
        raise DatabaseUnavailable(f"PostgreSQL check failed: {e!r}") from e


async def list_tables(schema):
    pool = await get_pool()
    with _unavailable_on_connection_error():
        rows = await pool.fetch(
            """SELECT table_name, table_type
               FROM information_schema.tables
               WHERE table_schema = $1
               ORDER BY table_name""", schema)
    return [{"name": r["table_name"], "type": r["table_type"]} for r in rows]


async def table_schema(schema, table):
    """Columns of one table, or None if the table does not exist."""
    pool = await get_pool()
    with _unavailable_on_connection_error():
        rows = await pool.fetch(
            """SELECT column_name, data_type, is_nullable, column_default
               FROM information_schema.columns
               WHERE table_schema = $1 AND table_name = $2
               ORDER BY ordinal_position""", schema, table)
    if not rows:
        return None
    return [{"name": r["column_name"], "type": r["data_type"],
             "nullable": r["is_nullable"] == "YES",
             "default": r["column_default"]} for r in rows]


# ---------------------------------------------------------------------------
# Read-only query
# ---------------------------------------------------------------------------
_COMMENTS = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)
_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|merge|drop|alter|create|truncate|grant|revoke|"
    r"copy|vacuum|call|lock|into|prepare|execute)\b", re.IGNORECASE)


def check_select_only(sql):
    """Return the cleaned query if it is a single SELECT, else raise QueryRejected.

    A simple keyword check (allowed by the brief). As a second safety net the
    query also runs inside a READ ONLY transaction.
    """
    cleaned = _COMMENTS.sub(" ", sql or "").strip().rstrip(";").strip()
    if not cleaned:
        raise QueryRejected("query is empty")
    if ";" in cleaned:
        raise QueryRejected("only one statement is allowed")
    if not re.match(r"(?is)^select\b", cleaned):
        raise QueryRejected("only SELECT queries are allowed")
    bad = _FORBIDDEN.search(cleaned)
    if bad:
        raise QueryRejected(f"keyword not allowed in a read-only query: {bad.group(1).upper()}")
    return cleaned


def _json_value(value):
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (datetime.date, datetime.datetime, datetime.time)):
        return value.isoformat()
    if isinstance(value, (uuid.UUID, datetime.timedelta)):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return value


async def run_select(sql, limit):
    """Run a checked SELECT in a read-only transaction; return (columns, rows, truncated)."""
    cleaned = check_select_only(sql)
    pool = await get_pool()
    wrapped = f"SELECT * FROM ({cleaned}) AS user_query LIMIT {int(limit) + 1}"
    with _unavailable_on_connection_error():
        async with pool.acquire() as conn:
            async with conn.transaction(readonly=True):
                await conn.execute(f"SET LOCAL statement_timeout = {settings.query_timeout_ms}")
                records = await conn.fetch(wrapped)
    truncated = len(records) > limit
    records = records[:limit]
    columns = list(records[0].keys()) if records else []
    rows = [{k: _json_value(v) for k, v in r.items()} for r in records]
    return columns, rows, truncated
