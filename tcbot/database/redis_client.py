# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Async Redis client: optional distributed cache and session store."""

from __future__ import annotations

import asyncio
import weakref

import redis.asyncio as aioredis

from tcbot import cfg
from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import monotonic

# * hiredis is optional at import time: only required when REDIS_URL is set.
# * This allows the bot to start with in-memory caching only when Redis is
# * not configured, matching the TwoLevelCache graceful-degradation contract.

_hiredis_available = True
_HIREDIS_VERSION: str = "unknown"

try:
    import hiredis as _hiredis_mod

    _HIREDIS_VERSION = getattr(_hiredis_mod, "__version__", "unknown")
    del _hiredis_mod
except ImportError:
    _hiredis_available = False

log = get_logger(__name__)

# ────────────────────── Module-level state ──────────────────────── #
# * Single shared async client; None until connect() succeeds.
# * The pool is tracked separately because redis-py leaves pool
# * lifecycle to the caller when a pool is passed explicitly to
# * Redis(connection_pool=...): client.aclose() alone does not
# * disconnect it (verified against the installed redis-py source).

_client: aioredis.Redis | None = None
_pool: aioredis.ConnectionPool | None = None
# * The URL the live client was built from, so a repeated connect for the
# * same endpoint is a no-op instead of a pool rebuild.
_connected_url: str | None = None

# * One lifecycle lock per event loop. Connecting and closing are serialised,
# * because they own the same pool: a background L2 write that reconnects
# * while the startup connect is still running would otherwise close the
# * pool the startup path is about to publish.
_lifecycle_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)

# * The event loop the client was created on. A redis client holds
# * sockets that belong to that loop, so a client handed to another
# * running loop would wait for an answer that can never arrive.
_client_loop: asyncio.AbstractEventLoop | None = None
_pool_loop: asyncio.AbstractEventLoop | None = None

# * Last-known Redis health, fed by cache ops via mark_op(). None until the
# * first op lands (the handle exists but no op has run yet). Used by the
# * synchronous /health route, which cannot await a probe.
_liveness: bool | None = None

# ─────────────── Connection pool / socket parameters ────────────── #
# * The socket timeout doubles as the ceiling for background L2 writes
# * (cache/twolevel.py issues them without an extra wait_for wrapper: cancelling a
# * waiter would abandon a live socket op and dirty the pooled connection,
# * while a socket-level timeout aborts cleanly). Keep it small enough
# * that a stalled Redis cannot serialize the FIFO mutation queue.

_SOCKET_CONNECT_TIMEOUT_S: float = 5.0
_SOCKET_TIMEOUT_S: float = 2.0
# * The first PING may wait for a provider that has to wake a sleeping
# * database. A longer read budget there surfaces the provider's own message
# * instead of a generic socket timeout; ordinary cache operations keep the
# * short timeout so a dead Redis cannot stall a request.
_PROBE_TIMEOUT_S: float = 5.0
_MAX_CONNECTIONS: int = 20
_HEALTH_CHECK_INTERVAL_S: int = 30

# * Backoff between reconnect attempts after a failed connection. The
# * shared cache is optional, so a dead Redis must never delay a request;
# * the reconnect runs on the cache's own schedule instead. A long outage
# * backs off further so a dead endpoint is not probed every 30 seconds.
_RECONNECT_BACKOFF_S: float = 30.0
_RECONNECT_BACKOFF_MAX_S: float = 300.0
_reconnect_backoff_s: float = _RECONNECT_BACKOFF_S
_reconnect_failures: int = 0
# * monotonic() starts near zero on a fresh host. Zero would make the first
# * reconnect look recent and skip it for the whole backoff window on a
# * short-lived process, so the sentinel must predate any reading.
_reconnect_attempted_at: float = float("-inf")


# ──────────────────────── Public API ────────────────────────────── #


async def connect(url: str) -> None:
    """Create the async Redis client from *url* and verify connectivity with PING.

    Stores the client in the module-level ``_client`` singleton.
    Raises :class:`redis.asyncio.RedisError` on connection failure so the
    caller can decide whether to abort or continue without Redis.

    * hiredis is verified lazily here instead of at import time so that the
    * bot can start without Redis (or without hiredis) when REDIS_URL is
    * unset. This keeps the "Redis is optional" contract intact.

    Connecting is serialised per event loop and idempotent for the same
    URL: a concurrent caller waits for the running attempt and then reuses
    its client instead of building a second pool and closing the first.
    """
    if not _hiredis_available:
        raise RuntimeError(
            "hiredis C extension is required when REDIS_URL is set. "
            "Install with: uv add 'redis[hiredis]'"
        )
    async with _lifecycle_lock():
        if _connected_url == url and client_is_usable():
            return
        await _connect_locked(url)


async def _connect_locked(url: str) -> None:
    """Build the pool and client; the caller holds the lifecycle lock."""
    global _client, _client_loop, _connected_url, _pool, _pool_loop
    # * Reconnect must not orphan the previous pool: with an explicitly
    # * passed pool the client does not own it, so close first (silent
    # * when nothing is connected yet).
    await _close_locked()
    # * Probe on a dedicated client with a longer read budget. A hosted
    # * cache can answer a PING with a provider message (for example a free
    # * plan that sleeps an idle database) after the ordinary two-second
    # * cache timeout, which used to surface only as "Timeout reading".
    probe = aioredis.Redis.from_url(
        url,
        decode_responses=True,
        socket_connect_timeout=_SOCKET_CONNECT_TIMEOUT_S,
        socket_timeout=_PROBE_TIMEOUT_S,
    )
    try:
        await probe.ping()
    except BaseException:
        mark_op(ok=False)
        raise
    finally:
        try:
            await probe.aclose()
        except Exception as exc:
            log.debug("Redis probe cleanup failed: %s", exc)
    pool = aioredis.ConnectionPool.from_url(
        url,
        decode_responses=True,
        max_connections=_MAX_CONNECTIONS,
        socket_connect_timeout=_SOCKET_CONNECT_TIMEOUT_S,
        socket_timeout=_SOCKET_TIMEOUT_S,
        health_check_interval=_HEALTH_CHECK_INTERVAL_S,
    )
    c = aioredis.Redis(connection_pool=pool)
    try:
        await c.ping()
    except BaseException:
        # * A failed or cancelled PING must not orphan the pool's sockets:
        # * the pool was passed explicitly, so client.aclose() would leave
        # * it behind. Re-raise after cleanup so cancellation still wins.
        mark_op(ok=False)
        try:
            await pool.aclose()
        except Exception as exc:
            log.debug("Redis pool cleanup after failed PING: %s", exc)
        raise
    # * A reconnect can succeed without a cache operation following it. Update
    # * liveness here so /health does not keep reporting the old outage.
    mark_op(ok=True)
    _client = c
    _pool = pool
    _connected_url = url
    # * The client now belongs to this loop. A later call on another loop
    # * has to treat it as absent.
    _client_loop = asyncio.get_running_loop()
    _pool_loop = _client_loop
    log.info("Redis connected (hiredis %s).", _HIREDIS_VERSION)


def _lifecycle_lock() -> asyncio.Lock:
    """Return the connect/close lock of the running event loop."""
    loop = asyncio.get_running_loop()
    lock = _lifecycle_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _lifecycle_locks[loop] = lock
    return lock


async def connect_if_configured() -> None:
    """Connect Redis when REDIS_URL is set; otherwise log and stay in-memory only.

    Never raises: a failed Redis connection degrades to the L1 in-memory
    cache (the TwoLevelCache contract) instead of aborting startup. This
    is the single owner of the Redis connect/graceful-degrade decision;
    every runtime entry point calls this instead of re-implementing it.
    """
    if cfg.redis_url:
        try:
            await connect(cfg.redis_url)
        except Exception as exc:
            log.warning(
                "Redis connection failed; running with in-memory cache only: %s",
                exc,
            )
    else:
        log.info("REDIS_URL not set; in-memory cache only.")


async def ensure_connected() -> aioredis.Redis | None:
    """Return the active client, reconnecting once after a failed startup.

    A Redis outage during boot used to disable the shared cache for the
    whole process lifetime, so cross-process role and connection state
    diverged until the key TTL expired. The client is re-established
    lazily here, at most once per backoff window, so a Redis that comes
    back is picked up without a bot restart. Never raises: the cache
    degrades to its in-memory layer instead.
    """
    global _client, _reconnect_attempted_at, _reconnect_backoff_s, _reconnect_failures
    if _client is not None:
        if client_is_usable():
            return _client
        # * A stale loop or a last-known failed operation both make the
        # * handle unusable. Handing it out would cost one socket timeout
        # * on every cache read and every rate-limit check, so close and
        # * replace it instead.
        log.info("Redis client is unusable; reconnecting.")
        await close()
    url = cfg.redis_url
    if not url:
        return None
    now = monotonic()
    if now - _reconnect_attempted_at < _reconnect_backoff_s:
        return None
    _reconnect_attempted_at = now
    try:
        await connect(url)
    except Exception as exc:
        _reconnect_failures += 1
        _reconnect_backoff_s = min(_reconnect_backoff_s * 2, _RECONNECT_BACKOFF_MAX_S)
        # * One warning names the outage; the following attempts stay at INFO
        # * so a dead endpoint does not flood the log every backoff window.
        level = log.warning if _reconnect_failures == 1 else log.info
        level(
            "Redis reconnect failed; running in-memory only "
            "(next attempt in %.0fs): %s",
            _reconnect_backoff_s,
            exc,
        )
        return None
    _reconnect_failures = 0
    _reconnect_backoff_s = _RECONNECT_BACKOFF_S
    return _client


async def close() -> None:
    """Close the Redis client and release all pooled connections."""
    async with _lifecycle_lock():
        await _close_locked()


async def _close_locked() -> None:
    """Release the client and pool; the caller holds the lifecycle lock."""
    global _client, _client_loop, _connected_url, _pool, _pool_loop
    _connected_url = None
    if _client is not None:
        try:
            if _loop_is_usable(_client_loop):
                await _client.aclose()
            # * A client that belongs to another loop cannot be closed
            # * from here: closing it would wait for a socket that can
            # * never answer. Its sockets die with that loop anyway, so
            # * the references are dropped and the client is replaced.
        except Exception as exc:
            # * Debug-level: close() runs on the shutdown path where the
            # * pool disconnect below matters more than a client error.
            log.debug("Redis client aclose failed: %s", exc)
        finally:
            _client = None
            _client_loop = None
    # * Explicit pool disconnect: with an explicitly passed pool the
    # * client does not own it, so this is what actually releases sockets.
    pool, _pool = _pool, None
    pool_loop, _pool_loop = _pool_loop, None
    if pool is not None:
        try:
            if _loop_is_usable(pool_loop):
                await pool.aclose()
        except Exception as exc:
            log.debug("Redis pool disconnect failed: %s", exc)
        log.info("Redis disconnected.")


def client() -> aioredis.Redis | None:
    """Return the active Redis client, or ``None`` when Redis is not configured."""
    return _client


def client_is_usable() -> bool:
    """Return True when the cached client can serve the running loop.

    The client holds sockets bound to the loop that created it. A closed
    loop, a different running loop, or a last-known failed operation means
    every operation on it would either wait forever for an answer or pay a
    full socket timeout. All three make the client unusable so callers fall
    back to L1 and the cache can reconnect on its backoff schedule.
    """
    if _client is None or _liveness is False:
        return False
    return _loop_is_usable(_client_loop)


def _loop_is_usable(loop: asyncio.AbstractEventLoop | None) -> bool:
    """Return True when *loop* is the loop the caller runs on.

    The client and its pool hold sockets bound to the loop that created
    them. A closed loop, or a different running loop, means every
    operation on them would wait for an answer that can never arrive.
    """
    if loop is None or loop.is_closed():
        return False
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        # * No running loop: the caller is synchronous, so it cannot use
        # * an async client anyway.
        return False
    return running is loop


def mark_op(*, ok: bool) -> None:
    """Record the outcome of one Redis operation (called from cache/twolevel.py).

    Sets module-level liveness and logs transitions, so an outage is
    visible in the log stream on failure and the recovery is visible
    when operations succeed again.
    """
    global _liveness
    if not ok and _liveness is not False:
        log.warning("Redis operation failed; marking Redis unhealthy.")
    elif ok and _liveness is False:
        log.info("Redis operation succeeded; marking Redis healthy again.")
    _liveness = ok


def liveness() -> bool | None:
    """Last known Redis liveness (None = no operation observed yet)."""
    return _liveness
