# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Async SQLAlchemy engine, session boundary, and circuit-breaker guard."""

from __future__ import annotations

import asyncio
import contextlib
import weakref
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import func, select, text
from sqlalchemy.exc import (
    DBAPIError,
    InterfaceError,
    OperationalError,
    SQLAlchemyError,
)
from sqlalchemy.exc import TimeoutError as SAPoolTimeout
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from tcbot import cfg
from tcbot.database import migrations
from tcbot.database.connection_options import normalize_database_url, schema_options
from tcbot.utils import circuit_breaker as _cb
from tcbot.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from sqlalchemy.engine import CursorResult
    from sqlalchemy.ext.asyncio import AsyncConnection
    from sqlalchemy.sql import Executable
log = get_logger(__name__)

# * Caller-side budget for one database operation. The driver has its own
# * socket timeout; this bounds how long a handler waits for the result.
_DB_CALL_TIMEOUT_S: float = 20.0

# * Connection pool. The bot serves dozens of groups, and every handler
# * may read the member cache or the role tables at the same time. The
# * size comes from the configuration, because the pool has to fit the
# * number of connections the database grants this user.
_POOL_TIMEOUT_S: float = 10.0
# * Recycle connections before a proxy or a load balancer drops them.
_POOL_RECYCLE_S: float = 1800.0
_CONNECT_TIMEOUT_S: float = 10.0

# * Process-wide admission mirroring the connection pool, one gate per
# * event loop (a semaphore binds to the loop that first waits on it).
# * Burst traffic keeps its smaller gather_bounded budget; this gate bounds
# * the interactive reads (handler-level gathers of fresh role, locale, and
# * profile lookups) that previously queued invisibly inside pool checkout.
# * A nested call inside an admitted operation bypasses the gate through
# * the depth counter, so a future nesting shape cannot circular-wait.
_db_gates: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)
_db_call_depth: ContextVar[int] = ContextVar("tcbot_db_call_depth", default=0)


def _db_gate() -> asyncio.Semaphore:
    """Return the process-wide database admission gate for this loop."""
    loop = asyncio.get_running_loop()
    gate = _db_gates.get(loop)
    if gate is None:
        gate = asyncio.Semaphore(max(1, cfg.db_pool_size + cfg.db_max_overflow))
        _db_gates[loop] = gate
    return gate


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def _database_url() -> str:
    """Return the configured PostgreSQL URL with the async driver."""
    return normalize_database_url(cfg.database_url)


# * SQLSTATEs that mean the server answered and refused this statement. They
# * arrive as ``OperationalError`` in psycopg 3, but the connection is
# * healthy: counting them would open the circuit for the whole federation
# * because one statement hit a lock timeout or a deadlock.
_NON_CONNECTION_SQLSTATES: frozenset[str] = frozenset(
    {
        "40001",  # serialization_failure
        "40P01",  # deadlock_detected
        "55P03",  # lock_not_available
        "57014",  # query_canceled (statement timeout)
        # * The server answered but rejected the deployment configuration.
        # * These are permanent operator errors, never a transient outage:
        # * retrying cannot fix them, and counting them would both hide the
        # * report and open the circuit for the whole federation.
        "3D000",  # invalid_catalog_name
        "28000",  # invalid_authorization_specification
        "28P01",  # invalid_password
    }
)


def is_connection_error(exc: BaseException) -> bool:
    """Return True when the database link itself failed.

    A dropped connection, a refused socket, or a driver timeout is a
    connection failure. A constraint violation or a syntax error is not:
    the server answered, so the statement was wrong and retrying it
    would fail the same way. A server-side cancellation or lock refusal
    also proves the link is healthy, so it is not counted here.
    """
    orig = getattr(exc, "orig", None)
    sqlstate = str(getattr(orig, "sqlstate", "") or getattr(orig, "pgcode", "") or "")
    if sqlstate in _NON_CONNECTION_SQLSTATES:
        return False
    if isinstance(exc, (OperationalError, InterfaceError)):
        return True
    if isinstance(exc, DBAPIError):
        if orig is not None and isinstance(orig, (ConnectionError, TimeoutError)):
            return True
        if getattr(exc, "connection_invalidated", False):
            return True
    return False


def is_pool_timeout(exc: BaseException) -> bool:
    """Return True when the connection pool ran out before the timeout.

    The pool ran out, not the database: the server is reachable but every
    connection was busy. SQLAlchemy raises its own ``TimeoutError`` for
    this, which inherits from ``SQLAlchemyError`` alone, so the builtin
    ``TimeoutError`` check misses it.
    """
    return isinstance(exc, SAPoolTimeout)


def is_transient_db_error(exc: BaseException) -> bool:
    """Return True when the failure is worth retrying or counting.

    A dropped connection or a timeout is transient; a constraint
    violation or a syntax error is an application bug and must not open
    the circuit.
    """
    if is_connection_error(exc):
        return True
    # * A raw connection error raised inside a database operation is a
    # * link failure even when the driver did not wrap it.
    if isinstance(exc, ConnectionError):
        return True
    # * A saturated pool is a transient condition, not an application
    # * bug. Counting it keeps the half-open probe from reopening the
    # * pool to a fresh flood of callers.
    if is_pool_timeout(exc):
        return True
    # * Callers wrap database calls in asyncio.timeout for slow-path
    # * bounds; a timeout there is a hang, not an application error.
    return isinstance(exc, TimeoutError)


def is_database_error(exc: BaseException) -> bool:
    """Return True when the exception was raised by the database layer."""
    return isinstance(exc, SQLAlchemyError)


def _counts_toward_circuit(exc: Exception) -> bool:
    """Circuit predicate: only transient database errors count as failures."""
    return is_transient_db_error(exc)


def constraint_name(exc: BaseException) -> str:
    """Return the name of the constraint an integrity error violated.

    PostgreSQL reports the violated constraint in the error diagnostic, so
    a caller can tell a duplicate identifier apart from a duplicate
    partial index without matching on the message text.
    """
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    return str(getattr(diag, "constraint_name", "") or "")


def engine() -> AsyncEngine:
    """Return the shared engine, raising when the database is not connected."""
    if _engine is None:
        raise RuntimeError("Database not initialised; call connect() first.")
    return _engine


def is_connected() -> bool:
    """Return True once a connection has been established via connect()."""
    return _engine is not None


@contextlib.asynccontextmanager
async def session() -> AsyncIterator[AsyncSession]:
    """Yield a session that commits on success and rolls back on failure.

    One session per operation: PostgreSQL transactions are short, and a
    long-lived session would hold a pooled connection across awaits.
    """
    if _session_factory is None:
        raise RuntimeError("Database not initialised; call connect() first.")
    async with _session_factory() as sess:
        try:
            yield sess
            await sess.commit()
        except BaseException:
            # * The rollback is best effort. A second failure here must not
            # * replace the exception that aborted the operation: a failed
            # * rollback would otherwise turn a cancellation into a generic
            # * database error and hide the original cause from every caller.
            try:
                await sess.rollback()
            except BaseException as rollback_exc:
                log.warning("Database rollback failed: %s", rollback_exc)
            raise


@contextlib.asynccontextmanager
async def read_connection() -> AsyncIterator[AsyncConnection]:
    """Yield a connection for a read-only statement.

    A read needs no transaction, so the connection runs in autocommit and
    the statement does not pay the ``COMMIT`` that would close a
    transaction. The pool validates a connection before handing it out,
    so the checkout costs one round trip of its own.

    The isolation level is reverted when the connection returns to the
    pool, so a write that follows still runs in a normal transaction.
    """
    if _engine is None:
        raise RuntimeError("Database not initialised; call connect() first.")
    connection = await _engine.connect()
    try:
        connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
        yield connection
    finally:
        await connection.close()


async def fetch_all(stmt: Executable) -> list[dict[str, Any]]:
    """Return every row of one SELECT as plain dicts."""
    async with read_connection() as conn:
        result = await conn.execute(stmt)
        return [dict(row) for row in result.mappings()]


async def fetch_one(stmt: Executable) -> dict[str, Any] | None:
    """Return the first row of one SELECT as a plain dict, or None."""
    async with read_connection() as conn:
        result = await conn.execute(stmt)
        row = result.mappings().first()
        return dict(row) if row is not None else None


async def fetch_value(stmt: Executable) -> Any | None:
    """Return the first column of the first row of one SELECT."""
    async with read_connection() as conn:
        result = await conn.execute(stmt)
        return result.scalar()


async def fetch_count(stmt: Executable) -> int:
    """Return the integer result of one counting SELECT.

    The statement must project a single aggregate count, as in
    ``select(func.count()).select_from(table)``. Use :func:`count_rows`
    to count the rows of an arbitrary selection.
    """
    value = await fetch_value(stmt)
    return int(value or 0)


async def count_rows(stmt: Executable) -> int:
    """Return the number of rows one SELECT returns.

    The statement is wrapped in a counting query, so the result is the
    row count and never the first column of the first row.
    """
    return await fetch_value(
        select(func.count()).select_from(stmt.subquery())  # type: ignore[attr-defined]
    )


async def run(stmt: Executable) -> int:
    """Run one write and return the number of affected rows."""
    async with session() as sess:
        result = await sess.execute(stmt)
        # * A write returns a cursor result, which carries the affected
        # * row count. The generic result type does not expose it.
        return cast("CursorResult", result).rowcount


async def run_script(sql: str) -> None:
    """Run one script of plain SQL on the shared engine.

    The script is sent as plain SQL, not as a parameterised statement.
    The parameter parser of the driver reads a percent sign or a colon
    as the start of a placeholder, and the scripts of this project carry
    both: the percent signs of ``format()`` and the colons of the
    idempotency keys.

    The script runs in the transaction of the session, so it commits or
    rolls back with the statements around it.
    """
    async with session() as sess:
        connection = await sess.connection()
        raw = await connection.get_raw_connection()
        driver_connection = raw.driver_connection
        if driver_connection is None:
            raise RuntimeError("the database did not open a driver connection")
        cursor = driver_connection.cursor()
        try:
            await cursor.execute(sql)
        finally:
            await cursor.close()


async def run_returning(stmt: Executable) -> list[dict[str, Any]]:
    """Run one write with a RETURNING clause and return the stored rows."""
    async with session() as sess:
        result = await sess.execute(stmt)
        return [dict(row) for row in result.mappings()]


async def db_call[T](
    op: Callable[[], Awaitable[T]],
    *,
    timeout: float | None = _DB_CALL_TIMEOUT_S,
) -> T:
    """Run one database operation through admission, the circuit breaker, and a timeout.

    Every database read and write goes through this boundary so a dead
    database fails fast for every caller instead of each helper inventing
    its own timeout. Admission mirrors the connection pool, so concurrent
    handlers queue at one observable gate instead of inside pool checkout.
    The circuit opens after repeated transient failures and rejects further
    calls without touching the server.
    """

    async def _run() -> T:
        if timeout is None:
            return await op()
        async with asyncio.timeout(timeout):
            return await op()

    # * Nested calls (an operation awaiting a helper that calls db_call)
    # * skip admission: they already hold the caller's slot, and waiting
    # * for another could circular-wait. Sibling gathers at handler level
    # * run at depth zero and acquire independently.
    if _db_call_depth.get() > 0:
        return await _cb.postgres.call(_run(), count_failure=_counts_toward_circuit)
    gate = _db_gate()
    loop = asyncio.get_running_loop()
    # * One absolute deadline covers queueing and execution when a timeout
    # * is set, so admission waiting cannot extend the caller's budget.
    # * Without one, only the acquisition is bounded, by the pool timeout.
    if timeout is not None:
        deadline = loop.time() + timeout
        async with asyncio.timeout_at(deadline):
            await gate.acquire()
            token = _db_call_depth.set(1)
            try:
                return await _cb.postgres.call(
                    _run(), count_failure=_counts_toward_circuit
                )
            finally:
                _db_call_depth.reset(token)
                gate.release()
    async with asyncio.timeout(_POOL_TIMEOUT_S):
        await gate.acquire()
    token = _db_call_depth.set(1)
    try:
        return await _cb.postgres.call(_run(), count_failure=_counts_toward_circuit)
    finally:
        _db_call_depth.reset(token)
        gate.release()


async def run_transaction[T](
    op: Callable[[AsyncSession], Awaitable[T]],
    *,
    timeout: float | None = _DB_CALL_TIMEOUT_S,
) -> T:
    """Run one unit of work that spans several statements atomically.

    Every statement the callback issues on the session runs in the same
    transaction, so the unit either lands completely or not at all. Use
    it when two writes must agree, such as a warning history row and the
    counter that decides the auto-ban threshold. A compensating delete
    after the fact cannot restore that guarantee: a crash between the
    two writes would leave the pair inconsistent.

    The unit already runs through the circuit breaker and the timeout,
    so callers must not wrap it in another ``db_call``: the nested call
    would record one failure twice and trip the circuit early.
    """

    async def _run() -> T:
        async with session() as sess:
            return await op(sess)

    return await db_call(_run, timeout=timeout)


async def connect() -> None:
    """Apply the schema migrations, create the engine, and verify the link."""
    global _engine, _session_factory
    url = _database_url()
    # * The migrations run before the engine is published, so the schema is
    # * current before the first handler query reaches the database. A
    # * fresh deployment therefore boots against an empty database.
    await asyncio.to_thread(migrations.ensure_schema, url, cfg.db_schema)
    await asyncio.to_thread(migrations.upgrade_head, url, cfg.db_schema)
    _engine = create_async_engine(
        url,
        # * SQLAlchemy otherwise embeds bound parameter values in exception
        # * strings. MTProto writes bind the raw auth key, so a statement
        # * error would leak session credentials into logs and error reports.
        hide_parameters=True,
        pool_size=cfg.db_pool_size,
        max_overflow=cfg.db_max_overflow,
        pool_timeout=_POOL_TIMEOUT_S,
        pool_recycle=_POOL_RECYCLE_S,
        pool_pre_ping=True,
        connect_args={
            "connect_timeout": _CONNECT_TIMEOUT_S,
            "options": schema_options(cfg.db_schema),
        },
    )
    _session_factory = async_sessionmaker(_engine, expire_on_commit=False)
    try:
        # * This startup check calls the breaker directly instead of going
        # * through db_call, so it needs its own bound: a server that accepts
        # * the socket but stalls SELECT 1 must not hang boot forever.
        async def _bounded_ping() -> None:
            async with asyncio.timeout(_DB_CALL_TIMEOUT_S):
                await _ping()

        await _cb.postgres.call(
            _bounded_ping(),
            count_failure=_counts_toward_circuit,
        )
    except BaseException:
        # * The engine is not published yet, so close() can never reclaim
        # * it. Leaking it would keep a pool and its sockets alive for
        # * every failed connect attempt. A disposal failure must not
        # * replace the original startup error.
        try:
            await _dispose()
        except Exception as dispose_exc:
            log.warning("Engine disposal failed after connect error: %s", dispose_exc)
        raise
    log.info("PostgreSQL connected")


async def _ping() -> None:
    """Verify the connection with a trivial statement."""
    async with session() as sess:
        await sess.execute(text("SELECT 1"))


async def _dispose() -> None:
    """Dispose the engine and drop the session factory.

    The globals stay published until disposal succeeds. A failed dispose
    would otherwise orphan the pool with no way for a later close() to
    retry it.
    """
    global _engine, _session_factory
    engine_obj = _engine
    if engine_obj is None:
        _session_factory = None
        return
    await engine_obj.dispose()
    if _engine is engine_obj:
        _engine = None
        _session_factory = None


async def close() -> None:
    """Close the shared engine, releasing pooled connections (shutdown path).

    Called after every drain in ``_post_shutdown`` so no in-flight write
    outlives the pool. Safe to call without a prior connect.
    """
    await _dispose()
