# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Redis boundary of the two-level cache: client access, timeouts, FIFO queue."""

from __future__ import annotations

import asyncio
import secrets
from typing import TYPE_CHECKING, Any, cast

import tcbot.database.redis_client as _redis_mod
from tcbot import cfg
from tcbot.utils import metrics
from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import monotonic

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

log = get_logger(__name__)

# * Strong refs to in-flight tasks; prevents GC before completion.
_redis_bg_tasks: set[asyncio.Task[object]] = set()
# * FIFO order per (prefix, loop); asyncio tasks cannot await across loops.
_redis_tails: dict[tuple[str, asyncio.AbstractEventLoop], asyncio.Task[object]] = {}
# * Past this queued depth per (prefix, loop) droppable ops drop with a
# * warning. L2 is a TTL hint layer, so a drop only extends staleness to
# * the key TTL while an unbounded queue would stall revocation paths.
_REDIS_MAX_PENDING: int = 200
# * Hard ceiling for the queue depth, droppable ops included. A dead Redis
# * would otherwise grow the queue without bound, and an unbounded queue is
# * a memory leak that outlives the outage. At this ceiling a droppable op
# * is dropped, and a revocation first evicts a droppable op that has not
# * started. When none can be evicted, the revocation is dropped here too:
# * the revoked state then survives until the key TTL, which is recoverable,
# * while exhausting process memory is not.
_REDIS_HARD_MAX_PENDING: int = 1000
# * Final backstop for a queue already above the hard ceiling. Normal
# * operation bounds the queue at the hard ceiling first, so this value is
# * only reached when a backlog was created under a lower limit.
_REDIS_ABSOLUTE_MAX_PENDING: int = 2000
_redis_pending: dict[tuple[str, asyncio.AbstractEventLoop], int] = {}
_redis_drop_warned: set[tuple[str, asyncio.AbstractEventLoop]] = set()
# * Droppable mutations that have not started yet, oldest first. A critical
# * op evicts one of these (a display hint can wait for its next refresh)
# * instead of being dropped itself.
_redis_cancellable: dict[
    tuple[str, asyncio.AbstractEventLoop], list[asyncio.Task[object]]
] = {}
# * Tasks currently inside their Redis call. Cancelling one would leave its
# * reply unread on a pooled connection, so they are never evicted.
_redis_running: set[asyncio.Task[object]] = set()
# * Not-yet-started tasks chosen for eviction. They are marked, not
# * cancelled: a cancelled middle task would let its successor run while
# * the head operation is still in flight, breaking FIFO order. A marked
# * task completes (skipped) only after its predecessor completes.
_redis_skipped: set[asyncio.Task[object]] = set()
# * Grace window for draining background mutations before the pool closes.
_DRAIN_TIMEOUT_S: float = 5.0
# * Ceiling for one clear_all wait; the sweep keeps running past it so a
# * dead-Redis backlog delays the caller briefly instead of stalling it.
_CLEAR_ALL_TIMEOUT_S: float = 10.0
# * Short-lived tombstone grace: after a successful delete the marker only
# * needs to cover reads already in flight, not the full record TTL.
TOMBSTONE_GRACE_S: int = 10
# * Atomic guarded write: set the value only while no tombstone exists, so
# * a revocation between the check and the write cannot be overtaken.
_SET_IF_NO_TOMBSTONE_LUA: str = (
    "if redis.call('EXISTS', KEYS[2]) == 1 then return 0 end "
    "redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2]) "
    "return 1"
)
# * Conditional tombstone shorten: expire the marker only while it still
# * carries this revocation's token, so a second process's fresher
# * tombstone for the same key keeps its full TTL.
_SHORTEN_IF_TOKEN_LUA: str = (
    "if redis.call('GET', KEYS[1]) == ARGV[1] then "
    "return redis.call('EXPIRE', KEYS[1], ARGV[2]) end "
    "return 0"
)
# * Per-operation deadlines belong to the client's socket timeout, not to a
# * ``wait_for`` wrapper: cancelling a Redis command leaves its reply unread
# * on the pooled connection, and the next command would read that stale
# * reply. ``redis_client`` owns the socket timeout and disconnects a
# * connection that times out before it returns to the pool.


# ─────────────────────────── Client access ─────────────────────────── #


def usable_redis_client() -> Any:
    """Return the Redis client, or None when it cannot serve this loop.

    A client whose sockets belong to another event loop would wait for
    an answer that can never arrive, so it is reported as absent and the
    cache falls back to its in-memory layer.
    """
    client = _redis_mod.client()
    if client is None or not _redis_mod.client_is_usable():
        metrics.set_redis_available(available=False)
        return None
    metrics.set_redis_available(available=True)
    return client


async def acquire_redis_client() -> Any:
    """Return the Redis client, reconnecting after a failed startup.

    The shared cache is optional, so a Redis that was down at boot must
    not disable it for the rest of the process lifetime. The reconnect is
    rate-limited by the client module; this helper only awaits it.
    """
    client = _redis_mod.client()
    if client is not None and _redis_mod.client_is_usable():
        return client
    return await _redis_mod.ensure_connected()


# ──────────────────────────── FIFO queue ───────────────────────────── #


def _release_redis_slot(tail_key: tuple[str, asyncio.AbstractEventLoop]) -> None:
    """Decrement the queued-mutation depth and re-arm the drop warning."""
    remaining = _redis_pending.get(tail_key, 1) - 1
    if remaining <= 0:
        _redis_pending.pop(tail_key, None)
        _redis_drop_warned.discard(tail_key)
        metrics.set_queue_depth(tail_key[0], 0)
    else:
        _redis_pending[tail_key] = remaining
        metrics.set_queue_depth(tail_key[0], remaining)


def _clear_redis_tail(
    tail_key: tuple[str, asyncio.AbstractEventLoop],
    task: asyncio.Task[object],
) -> None:
    """Release a namespace tail when no newer mutation follows it."""
    if _redis_tails.get(tail_key) is task:
        _redis_tails.pop(tail_key, None)


def _log_redis_task_error(task: asyncio.Task[object]) -> None:
    """Done-callback: log Redis background task errors without raising."""
    if not task.cancelled() and task.exception() is not None:
        log.debug("Redis background task failed: %s", task.exception())


def _forget_cancellable(
    tail_key: tuple[str, asyncio.AbstractEventLoop], task: asyncio.Task[object]
) -> None:
    """Done-callback: drop a finished task from the evictable list."""
    queued = _redis_cancellable.get(tail_key)
    if queued is None:
        return
    try:
        queued.remove(task)
    except ValueError:
        return
    if not queued:
        _redis_cancellable.pop(tail_key, None)


def _evict_droppable(tail_key: tuple[str, asyncio.AbstractEventLoop]) -> bool:
    """Skip the oldest droppable mutation that has not started.

    The task is marked skipped rather than cancelled: its successor waits
    for it through the FIFO chain, and a cancelled middle task completes
    immediately, which would let the successor overtake a head operation
    still in flight. A marked task finishes (without running) only after
    its predecessor finishes, so the chain order is preserved. A task
    already inside its Redis call is never evicted.
    """
    queued = _redis_cancellable.get(tail_key)
    if not queued:
        return False
    while queued:
        task = queued.pop(0)
        if task.done() or task in _redis_running:
            continue
        _redis_skipped.add(task)
        return True
    return False


def enqueue_redis_mutation(
    prefix: str,
    operation: Callable[[], Awaitable[object]],
    *,
    droppable: bool = True,
) -> asyncio.Task[object] | None:
    """Run Redis mutations FIFO for this Redis prefix and event loop.

    ``put()``, ``invalidate()``, and ``clear_all()`` are called from
    different synchronous and asynchronous paths.  Chaining each operation
    to the previous task prevents a slower Redis write from completing
    after a newer delete or prefix-wide clear, including when separate
    cache objects share the same Redis namespace.

    The queue is bounded: past ``_REDIS_MAX_PENDING`` queued ops a
    droppable op drops with a warning instead of growing memory.
    ``clear_all()`` enqueues with ``droppable=False``: a prefix-wide
    revocation (e.g. after an ownership transfer) must never be
    dropped, or other processes keep serving revoked roles from L2
    until the key TTL. Single-key deletes and writes for revocation
    prefixes (``role``, ``conn``, ``groups``, ``owner``) take the same
    non-droppable path for the same reason; display-name hints
    (``umention``) remain droppable.

    At the hard ceiling a critical op evicts the oldest droppable op that
    has not started. If none can be evicted, the revocation is dropped to
    keep the queue bounded; the absolute ceiling is a final backstop for a
    queue already above the hard limit.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        log.debug("Redis mutation skipped for prefix %s: no running loop.", prefix)
        metrics.record_drop(prefix)
        return None

    tail_key = (prefix, loop)
    depth = _redis_pending.get(tail_key, 0)
    if depth >= _REDIS_HARD_MAX_PENDING:
        if (
            not droppable
            and depth < _REDIS_ABSOLUTE_MAX_PENDING
            and _evict_droppable(tail_key)
        ):
            # * The evicted task releases its slot on the next loop tick;
            # * this critical op may sit one past the soft ceiling until
            # * then, which is bounded.
            log.warning(
                "Redis mutation queue full for prefix %s (%d pending); "
                "evicted a droppable op to queue a revocation.",
                prefix,
                depth,
            )
            metrics.record_eviction(prefix)
        else:
            # * Absolute ceiling: a dead Redis would otherwise grow the
            # * queue without bound. Dropping a revocation leaves the
            # * revoked state visible until the key TTL, which is
            # * recoverable; exhausting the process memory is not.
            log.error(
                "Redis mutation queue critically full for prefix %s (%d pending); "
                "dropping op to keep memory bounded.",
                prefix,
                depth,
            )
            metrics.record_drop(prefix)
            return None
    if droppable and depth >= _REDIS_MAX_PENDING:
        if tail_key not in _redis_drop_warned:
            _redis_drop_warned.add(tail_key)
            log.warning(
                "Redis mutation queue full for prefix %s (%d pending); "
                "dropping newest op.",
                prefix,
                depth,
            )
        metrics.record_drop(prefix)
        return None
    _redis_pending[tail_key] = depth + 1
    metrics.set_queue_depth(prefix, depth + 1)
    previous = _redis_tails.get(tail_key)

    async def _run() -> object:
        if previous is not None:
            # * Each mutation has its own fault domain: a cancelled
            # * predecessor must not drop the rest of the tail. Shielding
            # * surfaces the predecessor's CancelledError here without
            # * marking this task cancelled, so only a self-cancellation
            # * (cancelling() > 0) aborts the operation.
            try:
                await asyncio.shield(previous)
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling() > 0:
                    raise
                log.debug(
                    "Previous Redis mutation cancelled for prefix %s; continuing",
                    prefix,
                )
            except BaseException as exc:
                log.debug(
                    "Previous Redis mutation failed for prefix %s: %s",
                    prefix,
                    exc,
                )
        task = asyncio.current_task()
        if task is not None and task in _redis_skipped:
            _redis_skipped.discard(task)
            return False
        if task is not None:
            _redis_running.add(task)
        try:
            return await operation()
        finally:
            if task is not None:
                _redis_running.discard(task)

    task = loop.create_task(_run(), name=f"tcbot.redis.{prefix}")
    _redis_tails[tail_key] = task
    _redis_bg_tasks.add(task)
    if droppable:
        _redis_cancellable.setdefault(tail_key, []).append(task)
        task.add_done_callback(
            lambda completed: _forget_cancellable(tail_key, completed)
        )
    task.add_done_callback(_redis_bg_tasks.discard)
    task.add_done_callback(_log_redis_task_error)
    task.add_done_callback(lambda completed: _clear_redis_tail(tail_key, completed))
    task.add_done_callback(lambda _: _release_redis_slot(tail_key))
    return task


async def drain_redis_mutations(timeout: float = _DRAIN_TIMEOUT_S) -> None:
    """Await pending Redis background mutations, up to *timeout* seconds.

    Call before closing the Redis pool at shutdown so queued writes and
    deletes land instead of dying with the loop. The wait is shielded and
    re-snapshots until the budget ends, so a second cancellation cannot
    abandon the join and mutations enqueued during the drain are included.
    Survivors past the budget are cancelled and collected before returning:
    the pool closes next, and no mutation may outlive it unobserved.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    cancelled: asyncio.CancelledError | None = None
    deadline = monotonic() + timeout
    while True:
        pending = [
            t for t in list(_redis_bg_tasks) if not t.done() and t.get_loop() is loop
        ]
        if not pending:
            break
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        try:
            await asyncio.shield(asyncio.wait(pending, timeout=remaining))
        except asyncio.CancelledError as exc:
            if cancelled is None:
                cancelled = exc
    pending = [
        t for t in list(_redis_bg_tasks) if not t.done() and t.get_loop() is loop
    ]
    if pending:
        log.warning(
            "Redis drain timed out with %d mutations still pending; cancelling them.",
            len(pending),
        )
        for task in pending:
            task.cancel()
        try:
            await asyncio.shield(
                asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True),
                    timeout=_DRAIN_TIMEOUT_S,
                )
            )
        except TimeoutError:
            log.warning("Redis mutations ignored cancellation during drain.")
        except asyncio.CancelledError as exc:
            if cancelled is None:
                cancelled = exc
    if cancelled is not None:
        raise cancelled


# ──────────────────────── Client access and transport ──────────────────── #


async def resolve_client() -> Any:
    """Return the Redis client, reconnecting after a failed startup.

    A configured Redis that cannot serve this loop is an outage even when
    no command reaches the driver to report one, so it is marked down here.
    """
    rc = usable_redis_client()
    if rc is None:
        if cfg.redis_url:
            _redis_mod.mark_op(ok=False)
        rc = await acquire_redis_client()
    return rc


async def tombstoned(rc: Any, tombstone_key: str) -> bool:
    """Return True while another process has a pending revocation.

    An unreadable marker is treated as a revocation: a display read that
    continues past a failed EXISTS could promote a role or locale that
    another process already revoked.
    """
    try:
        exists = await rc.exists(tombstone_key)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # ! CRITICAL: fail closed, a revoked value must never authorize.
        _redis_mod.mark_op(ok=False)
        log.debug("Redis tombstone check failed for %s: %s", tombstone_key, exc)
        return True
    _redis_mod.mark_op(ok=True)
    return bool(exists)


async def tombstone_flags(rc: Any, tombstone_keys: Sequence[str]) -> list[bool]:
    """Return one revocation flag per tombstone key in a single round trip.

    The batch form of :func:`tombstoned` with the same fail-closed policy:
    an unreadable marker batch reports every key as tombstoned, so a batch
    read never promotes a value another process may have revoked.
    """
    if not tombstone_keys:
        return []
    try:
        raws = await rc.mget(*tombstone_keys)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # ! CRITICAL: fail closed, a revoked value must never authorize.
        _redis_mod.mark_op(ok=False)
        log.debug("Redis tombstone batch check failed: %s", exc)
        return [True] * len(tombstone_keys)
    _redis_mod.mark_op(ok=True)
    return [raw is not None for raw in raws]


async def write_tombstone(
    tomb_key: str, *, ttl_s: int, token: str | None = None
) -> bool:
    """Write the revocation marker with the shared failure policy."""
    rc = await resolve_client()
    if rc is None:
        return False
    try:
        # * The marker must outlive any stale L2 value when the delete
        # * fails, otherwise another process can promote it after the
        # * short marker expires while the key still lives in Redis.
        await rc.set(tomb_key, token or "1", ex=max(TOMBSTONE_GRACE_S, ttl_s))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # * A failed revocation marker is an outage, not a cache miss.
        _redis_mod.mark_op(ok=False)
        log.debug("Redis tombstone write failed for %s: %s", tomb_key, exc)
        return False
    _redis_mod.mark_op(ok=True)
    return True


async def delete_value(rkey: str) -> bool:
    """Delete one Redis value and keep failures observable but non-fatal."""
    rc = await resolve_client()
    if rc is None:
        return False
    try:
        await rc.delete(rkey)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _redis_mod.mark_op(ok=False)
        log.debug("Redis delete failed for %s: %s", rkey, exc)
        return False
    _redis_mod.mark_op(ok=True)
    return True


async def revoke(rkey: str, tomb_key: str, *, ttl_s: int) -> bool:
    """Write the cross-process marker before deleting the L2 value.

    The delete is attempted even when the marker write failed: skipping it
    would leave the revoked value readable by every other process until
    its TTL, while the delete closes that window for all later readers.
    The result reports the final state: a marker rewritten after the
    delete plus a landed second delete returns True, and the caller's
    local marker is released because the Redis marker itself holds
    every process for the full TTL. Any unrecovered step returns False
    and the watcher holds the local marker for the full TTL.
    """
    token = secrets.token_hex(8)
    marked = await write_tombstone(tomb_key, ttl_s=ttl_s, token=token)
    first_marked = marked
    deleted = await delete_value(rkey)
    rewritten = False
    if deleted and not marked:
        # * The delete landed without a marker: a delayed guarded write
        # * from another process would pass its tombstone check (no
        # * marker exists) and restore the revoked value. Rewrite the
        # * marker after the delete so those writers stay blocked for
        # * the full TTL instead. A writer that slipped into the gap is
        # * removed by a second delete, and the rewritten marker is
        # * never shortened: the grace window is only safe when the
        # * marker was already in place before the delete.
        marked = await write_tombstone(tomb_key, ttl_s=ttl_s, token=token)
        rewritten = marked
        if marked:
            deleted = await delete_value(rkey)
    if marked and deleted and first_marked and not rewritten:
        # * The delete landed, so the marker only needs to cover reads
        # * already in flight. Shortening it to the grace window lets
        # * legitimate refills publish again instead of suppressing the
        # * key for the full record TTL. The shorten is token-bound: a
        # * fresher tombstone written by another process for the same
        # * key keeps its full TTL. A failed shorten keeps the full
        # * TTL, which is the safe direction.
        rc = await resolve_client()
        if rc is not None:
            try:
                eval_script = getattr(rc, "eval", None)
                if callable(eval_script):
                    await cast("Callable[..., Awaitable[int]]", eval_script)(
                        _SHORTEN_IF_TOKEN_LUA,
                        1,
                        tomb_key,
                        token,
                        str(TOMBSTONE_GRACE_S),
                    )
                else:
                    current = await rc.get(tomb_key)
                    value = current.decode() if isinstance(current, bytes) else current
                    if value == token:
                        await rc.expire(tomb_key, TOMBSTONE_GRACE_S)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _redis_mod.mark_op(ok=False)
                log.debug("Redis tombstone shorten failed for %s: %s", tomb_key, exc)
            else:
                _redis_mod.mark_op(ok=True)
    return marked and deleted


async def set_value(rkey: str, payload: str, *, ttl_s: int) -> bool:
    """Write one Redis value and keep failures observable but non-fatal.

    The client resolves at run time, not enqueue time: a reconnect between
    queueing and execution must not write through a dead pool. The client's
    socket timeout bounds the op; the call is not wrapped in ``wait_for``
    because a cancelled Redis command leaves its reply unread on the
    pooled connection.
    """
    rc = await resolve_client()
    if rc is None:
        return False
    try:
        await rc.set(rkey, payload, ex=ttl_s)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _redis_mod.mark_op(ok=False)
        log.debug("Redis set failed for %s: %s", rkey, exc)
        return False
    _redis_mod.mark_op(ok=True)
    return True


async def set_guarded(
    rkey: str,
    payload: str,
    tombstone_key: str,
    *,
    ttl_s: int,
    critical_delete: bool,
) -> bool:
    """Skip a queued write when another process revoked the key meanwhile.

    The value in *payload* was fetched before the remote revocation.
    Writing it after the remote delete would restore the revoked role or
    group flag for the full TTL. The tombstone is written before that
    delete and lives longer than the queue, so checking it at write time
    closes the window. An unreadable marker also skips the write: the
    payload cannot be proven fresh, so it must not be published back
    into L2. A skipped write returns False, never a landed success.
    """
    # * Display-only caches never write tombstones (their invalidation is
    # * a plain delete), so the guard would be a wasted round trip on
    # * every fill. Only critical-delete prefixes carry a marker.
    if not critical_delete:
        return await set_value(rkey, payload, ttl_s=ttl_s)
    rc = await resolve_client()
    if rc is None:
        return False
    eval_script = getattr(rc, "eval", None)
    if callable(eval_script):
        eval_fn = cast("Callable[..., Awaitable[int]]", eval_script)
        # * Atomic check-and-set via Lua: a revocation between EXISTS and
        # * SET cannot be overtaken by this payload.
        try:
            written = await eval_fn(
                _SET_IF_NO_TOMBSTONE_LUA,
                2,
                rkey,
                tombstone_key,
                payload,
                str(ttl_s),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # ! CRITICAL: without a readable marker the payload may
            # ! restore a remotely revoked role, so drop the write.
            _redis_mod.mark_op(ok=False)
            log.debug("Tombstone guard before L2 write failed for %s: %s", rkey, exc)
            return False
        _redis_mod.mark_op(ok=True)
        if not written:
            log.debug("Skipping L2 write for tombstoned %s", rkey)
        return bool(written)
    try:
        if await rc.exists(tombstone_key):
            log.debug("Skipping L2 write for tombstoned %s", rkey)
            return False
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # ! CRITICAL: without a readable marker the payload may restore
        # ! a remotely revoked role, so drop the write entirely.
        _redis_mod.mark_op(ok=False)
        log.debug("Tombstone guard before L2 write failed for %s: %s", rkey, exc)
        return False
    _redis_mod.mark_op(ok=True)
    return await set_value(rkey, payload, ttl_s=ttl_s)
