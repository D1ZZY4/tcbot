# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""MTProto client: bot-token session for lookups beyond Bot API enumeration."""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import socket
from typing import TYPE_CHECKING, cast

from tcbot import cfg
from tcbot.utils.circuit_breaker import CircuitOpenError
from tcbot.utils.errors.exceptions import (
    flood_wait_delay,
    is_global_auth_death,
)
from tcbot.utils.errors.exceptions import (
    is_auth_key_duplicated as _taxonomy_is_auth_key_duplicated,
)
from tcbot.utils.errors.exceptions import (
    is_auth_key_not_found as _taxonomy_is_auth_key_not_found,
)
from tcbot.utils.errors.exceptions import (
    is_session_revoked as _taxonomy_is_session_revoked,
)
from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import monotonic
from tcbot.utils.transport import (
    TELEGRAM_LOOKUP_TIMEOUT,
    TELEGRAM_STARTUP_LOOKUP_TIMEOUT,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from pyrogram import Client
    from pyrogram.types import User

    from tcbot.database.mtproto_store import PostgresStorage

log = get_logger(__name__)

# ─────────── Shared mutable state (single owner: this module) ────── #

_client: Client | None = None
_lease_owner: str | None = None
_heartbeat_task: asyncio.Task[None] | None = None
_auth_dead: bool = False
# * Teardown tasks spawned by a lookup worker. A worker cannot await its own
# * dispatcher shutdown, so the stop is detached and tracked until it finishes.
_park_tasks: set[asyncio.Task[None]] = set()
# * A client parked at runtime cannot recover inside this process. The polling
# * lifecycle waits for this signal and exits non-zero so a supervisor restarts
# * the bot instead of leaving a live process that receives no updates.
_fatal_event: asyncio.Event | None = None
_fatal_reason: str | None = None
# * One stop owns the teardown; a park teardown and shutdown can overlap.
_stopping: bool = False

# * Ceiling for the initial session connect at boot. A network partition
# * must fail the boot loudly instead of hanging it forever.
_START_TIMEOUT_S: float = 60.0

# * Single-owner lease bounds: only the instance holding the lease keeps a
# * live MTProto connection, because Telegram kills the shared auth key
# * when two clients connect with it at once (406 AUTH_KEY_DUPLICATED).
# * The heartbeat refreshes well inside the TTL; a crashed holder fails
# * over to the next claimant after at most one TTL.
_LEASE_TTL_S: float = 90.0
_HEARTBEAT_S: float = 30.0
# * A single missed beat is an ordinary transient outage and must not drop
# * a healthy session. Two consecutive misses span one full TTL from the
# * last successful refresh, so a peer could claim the lease at any moment;
# * park our client while there is still a heartbeat of margin left.
_LEASE_MAX_MISSED_BEATS: int = 2
# * A single refresh may not consume a third of the lease TTL.
_LEASE_REFRESH_TIMEOUT_S: float = 10.0
# * Fence one heartbeat before expiry so a peer cannot claim a lease that is
# * still serving a connected client.
_LEASE_FENCE_MARGIN_S: float = _HEARTBEAT_S
# * A graceful stop extends the lease before it stops the heartbeat. Client
# * shutdown joins dispatcher workers and can take longer than the normal TTL;
# * the extension keeps the auth key fenced for the whole drain.
_STOP_LEASE_TTL_S: float = 300.0

# * A failed start may have opened a socket. Fence the client before the
# * lease is released; a peer that reuses a still-connected auth key gets
# * AUTH_KEY_DUPLICATED and kills both sessions.
_START_STOP_TIMEOUT_S: float = 20.0

# ───────────────────────── Lifecycle ───────────────────────────── #


def _instance_id() -> str:
    """Owner label for lease diagnostics (host:pid:random, no secrets)."""
    return f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(4)}"


def _expected_bot_id() -> int | None:
    """Return the numeric bot id encoded in the configured token."""
    prefix = cfg.bot_token.split(":", 1)[0]
    return int(prefix) if prefix.isdigit() else None


async def _verify_bot_identity(c: Client) -> None:
    """Refuse a stored session that is not this bot.

    ``Client.connect`` accepts any stored ``user_id`` and skips the bot-token
    login, so a stale user session or another bot's session would run as that
    identity. Verify ``me`` before the lease heartbeat starts.
    """
    me = getattr(c, "me", None)
    if me is None:
        get_me = getattr(c, "get_me", None)
        if not callable(get_me):
            raise RuntimeError("MTProto client did not expose its identity")
        async with asyncio.timeout(TELEGRAM_STARTUP_LOOKUP_TIMEOUT):
            me = await cast("Callable[[], Awaitable[object]]", get_me)()
    if not getattr(me, "is_bot", False):
        raise RuntimeError(
            "MTProto stored session is not a bot identity; purge the session "
            "namespace before starting"
        )
    expected = _expected_bot_id()
    actual = int(getattr(me, "id", 0) or 0)
    if expected is not None and actual != expected:
        raise RuntimeError(
            f"MTProto stored session belongs to bot {actual}, but BOT_TOKEN "
            f"names bot {expected}; use a new MTPROTO_SESSION namespace or "
            "purge the old session"
        )


async def _fence_failed_start(c: Client, store: PostgresStorage, owner: str) -> None:
    """Disconnect a failed startup before releasing the auth-key lease.

    A timed-out or cancelled ``Client.start`` can leave the socket open.
    Releasing the lease then lets a peer reuse a live auth key; keep it when
    disconnection cannot be confirmed.
    """
    global _lease_owner
    try:
        if c.is_connected:
            await asyncio.wait_for(c.stop(), timeout=_START_STOP_TIMEOUT_S)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("MTProto failed-start fence could not stop the client: %s", exc)
    if c.is_connected:
        log.error(
            "MTProto failed-start client is still connected; retaining the "
            "owner lease until it expires."
        )
        return
    await _release_lease_quietly(store, owner)
    _lease_owner = None


def _worker_count() -> int:
    """Size the dispatcher without outgrowing the app or the database pool.

    Kurigram's default is ``min(32, cpu_count + 4)`` workers. More workers
    help when many independent chats are active, but every worker can hold a
    handler and a database connection. The application processor caps
    handler concurrency from the database pool (floored at eight, capped at
    64), so a larger count only adds idle tasks and threads.
    """
    if cfg.kurigram_workers:
        return cfg.kurigram_workers
    cpus = os.cpu_count() or 2
    pool = cfg.db_pool_size + cfg.db_max_overflow
    return max(8, min(64, cpus * 4, pool * 4))


def client() -> Client:
    """Return the shared unstarted bot-token client.

    Raises RuntimeError when API_ID/API_HASH are not set: MTProto is
    mandatory, so a missing configuration must fail fast, never silently
    degrade into Bot-API-only mode.
    """
    global _client
    if _client is not None:
        return _client
    if not cfg.mtproto_enabled:
        raise RuntimeError(
            "API_ID/API_HASH are required for MTProto identity resolution; refusing to boot degraded."
        )
    from pyrogram import (  # noqa: PLC0415 (heavy extra; import only when configured)
        Client,
    )

    from tcbot.database.mtproto_store import (  # noqa: PLC0415 (same; keeps startup lean)
        PostgresStorage,
    )

    # * Transport retry policy is pinned to the library defaults explicitly
    # * (Session.MAX_RETRIES / SLEEP_THRESHOLD in the installed version) and
    # * bounded by the application deadlines around every call: the
    # * session resends the identical RPC object (same random_id for sends),
    # * and retry decisions after an uncertain outcome belong to the
    # * durable, idempotent paths, never to silent replays here.
    _client = Client(
        cfg.mtproto_session,
        api_id=cfg.api_id,
        api_hash=cfg.api_hash,
        bot_token=cfg.bot_token,
        storage_engine=PostgresStorage(cfg.mtproto_session),
        workers=_worker_count(),
        retries=10,
        sleep_threshold=10,
    )
    return _client


def _ensure_heartbeat(
    c: Client, store: PostgresStorage, owner: str, claimed_at: float
) -> None:
    """Start the lease heartbeat exactly once for a claimed client."""
    global _heartbeat_task
    if _heartbeat_task is None or _heartbeat_task.done():
        task = asyncio.get_running_loop().create_task(
            _heartbeat_lease(c, store, owner, claimed_at),
            name="tcbot-mtproto-heartbeat",
        )
        _heartbeat_task = task
        task.add_done_callback(_heartbeat_done)


async def start() -> bool:
    """Claim the single-owner lease, then connect the shared client.

    Returns True when the client connected, and False when the lease cannot
    be claimed, whether because another live instance holds it or the claim
    itself failed. Kurigram is the sole transport, so startup treats False
    as fatal rather than silently degrading.

    A revoked or missing session is recoverable from the bot token; a
    duplicate key, bad credentials, or a failed recovery fail closed.
    """
    global _lease_owner, _heartbeat_task, _auth_dead, _client
    if _auth_dead:
        raise RuntimeError(
            "MTProto session was invalidated (AUTH_KEY_DUPLICATED, "
            "AUTH_KEY_NOT_FOUND, or SESSION_REVOKED); refusing to reconnect "
            "in-process. Stop every instance, purge the session docs, and "
            "boot one."
        )
    c = client()
    if c.is_connected:
        await _verify_bot_identity(c)
        # * A live heartbeat under an already-claimed lease means this
        # * process owns the session; a second start stays idempotent.
        if (
            _lease_owner is not None
            and _heartbeat_task is not None
            and not _heartbeat_task.done()
        ):
            return True
        # * Connected without this process's lease would share one auth
        # * key with a peer; claim ownership (or refuse) before trusting it.
        from tcbot.database.mtproto_store import (  # noqa: PLC0415 (same as client())
            PostgresStorage,
        )

        owner = _instance_id()
        store = PostgresStorage(cfg.mtproto_session)
        try:
            claimed = await store.claim_owner(owner, ttl_s=_LEASE_TTL_S)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("MTProto owner-lease claim failed; startup will abort")
            return False
        if not claimed:
            log.warning(
                "MTProto owner lease held by another live instance; startup will "
                "abort. Stop the duplicate instance if this one should own the "
                "session."
            )
            return False
        _lease_owner = owner
        _ensure_heartbeat(c, store, owner, monotonic())
        return True
    from tcbot.database.mtproto_store import (  # noqa: PLC0415 (same as client())
        PostgresStorage,
    )

    owner = _instance_id()
    store = PostgresStorage(cfg.mtproto_session)
    try:
        claimed = await store.claim_owner(owner, ttl_s=_LEASE_TTL_S)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("MTProto owner-lease claim failed; startup will abort")
        return False
    if not claimed:
        log.warning(
            "MTProto owner lease held by another live instance; startup will "
            "abort. Stop the duplicate instance if this one should own the "
            "session."
        )
        return False
    claimed_at = monotonic()
    _lease_owner = owner
    try:
        async with asyncio.timeout(_START_TIMEOUT_S):
            await c.start()
        await _verify_bot_identity(c)
    except TimeoutError as exc:
        await _fence_failed_start(c, store, owner)
        raise RuntimeError(
            f"MTProto bot session timed out after {_START_TIMEOUT_S:.0f}s."
        ) from exc
    except asyncio.CancelledError:
        await _fence_failed_start(c, store, owner)
        raise
    except Exception as exc:
        if is_session_revoked(exc) or is_auth_key_not_found(exc):
            # * Telegram rejected the stored key but the bot token can mint
            # * a new one. Clear only session rows under the held lease, then
            # * retry once on the same Client object, which start() resets to
            # * disconnected after a failed login.
            if c.is_connected:
                await _fence_failed_start(c, store, owner)
                raise RuntimeError(
                    "MTProto session recovery refused: the failed client is "
                    "still connected"
                ) from exc
            try:
                # ! CRITICAL: the Client owns the peer cache. Clearing only
                # ! the lease helper's separate storage instance leaves stale
                # ! InputPeer entries that resolve offline after a relogin.
                client_store = getattr(c, "storage", store)
                await cast("PostgresStorage", client_store).clear_session_for_relogin()
                if not await store.refresh_owner(owner, ttl_s=_LEASE_TTL_S):
                    raise RuntimeError("MTProto lease was lost during session recovery")
                async with asyncio.timeout(_START_TIMEOUT_S):
                    await c.start()
                await _verify_bot_identity(c)
            except asyncio.CancelledError:
                await _fence_failed_start(c, store, owner)
                raise
            except Exception as recover_exc:
                _auth_dead = True
                await _fence_failed_start(c, store, owner)
                raise RuntimeError(
                    f"MTProto session recovery failed: {recover_exc}"
                ) from recover_exc
            log.warning(
                "MTProto stored session was rejected by Telegram; rebuilt a "
                "fresh bot-token session."
            )
        elif _is_auth_fatal(exc):
            # * AUTH_KEY_DUPLICATED means a peer is already live. Recovering
            # * here would create two sessions and get both killed.
            _auth_dead = True
            await _fence_failed_start(c, store, owner)
            raise RuntimeError(
                "MTProto session is held by another live instance "
                "(AUTH_KEY_DUPLICATED); stop it before starting this one."
            ) from exc
        else:
            await _fence_failed_start(c, store, owner)
            raise RuntimeError(f"MTProto bot session failed: {exc}") from exc
    me = getattr(c, "me", None)
    log.info(
        "MTProto connected (bot session, id=%s).",
        getattr(me, "id", "?"),
    )
    _ensure_heartbeat(c, store, owner, claimed_at)
    return True


def _heartbeat_done(task: asyncio.Task[None]) -> None:
    """Observe and release a finished heartbeat task."""
    global _heartbeat_task
    if _heartbeat_task is task:
        _heartbeat_task = None
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("MTProto lease heartbeat task failed: %s", exc, exc_info=exc)
        # * An unexpected heartbeat death while the client should be running
        # * loses lease ownership silently; fence through the same fatal
        # * signal a lost lease uses instead of polling on unowned.
        if not _stopping:
            request_fatal_shutdown(f"the MTProto lease heartbeat failed: {exc!r}")


async def _release_lease_quietly(store: PostgresStorage, owner: str) -> None:
    """Release the owner lease; expiry covers leftovers, never raises."""
    try:
        await store.release_owner(owner)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("MTProto lease release failed (expiry covers it): %s", exc)


def request_fatal_shutdown(reason: str) -> None:
    """Ask the polling lifecycle to exit after a runtime session loss.

    A parked client cannot recover inside this process, and the repository's
    supervisors restart an exited process rather than an unhealthy one. The
    reason is kept once so repeated fence paths do not overwrite the first
    actionable cause.
    """
    global _fatal_event, _fatal_reason
    if _fatal_reason is None:
        _fatal_reason = reason
        log.error("MTProto fatal shutdown requested: %s", reason)
    if _fatal_event is None:
        _fatal_event = asyncio.Event()
    _fatal_event.set()


async def wait_for_fatal_shutdown() -> str:
    """Wait until a runtime fence requires a supervised process restart."""
    global _fatal_event
    if _fatal_event is None:
        _fatal_event = asyncio.Event()
    await _fatal_event.wait()
    return _fatal_reason or "the MTProto client is no longer available"


async def drain_park_tasks() -> None:
    """Await detached park teardowns before the database closes.

    Bounded and shielded: a second cancellation during shutdown must not
    abandon the join, and a wedged teardown must not hang shutdown forever.
    """
    tasks = [task for task in _park_tasks if not task.done()]
    if not tasks:
        return
    try:
        await asyncio.shield(
            asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=_START_STOP_TIMEOUT_S,
            )
        )
    except TimeoutError:
        log.warning(
            "MTProto park teardowns still running after %.0fs; continuing shutdown.",
            _START_STOP_TIMEOUT_S,
        )


async def _fence_leased_client(c: Client) -> None:
    """Stop a client whose lease can no longer be proven and clear its owner.

    A peer may claim an expired lease and connect with the same auth key,
    which Telegram rejects with AUTH_KEY_DUPLICATED. Clearing the module
    client makes is_available() false before that can happen.
    """
    global _client, _lease_owner
    # * Detach first: is_available() goes false immediately, and a wedged
    # * stop (bounded below like every other stop path) cannot resurrect
    # * the refs or delay the fatal signal past lease expiry.
    if _client is c:
        _client = None
    _lease_owner = None
    request_fatal_shutdown("the MTProto owner lease was lost or could not be renewed")
    try:
        await asyncio.wait_for(c.stop(), timeout=_START_STOP_TIMEOUT_S)
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        log.exception(
            "MTProto fenced stop timed out after %.0fs; client detached "
            "without a confirmed disconnect.",
            _START_STOP_TIMEOUT_S,
        )
    except Exception as exc:
        log.debug("MTProto fenced-stop failed (non-fatal): %s", exc)


async def _heartbeat_lease(
    c: Client,
    store: PostgresStorage,
    owner: str,
    claimed_at: float,
) -> None:
    """Renew the owner lease until cancelled; park the client when fenced out.

    Owned by start()/stop(): stop() cancels this task on shutdown. A lost
    lease means another instance took over after our heartbeat stalled past
    expiry, so the client stops instead of sharing one auth key twice.

    A failed refresh is not proof of a takeover, but a database partition
    that outlasts the lease is indistinguishable from one from this process.
    After the configured number of consecutive failed beats the client is
    parked while the lease still has a heartbeat of margin left. ``claimed_at``
    is the monotonic instant of the successful claim, so a slow client start
    cannot hide the lease age from the first heartbeat.
    """
    missed = 0
    last_success = claimed_at
    try:
        while True:
            # * Refresh before the first sleep: a slow but successful client
            # * start can already be past the fence margin when this task is
            # * born. Refreshing first extends the held lease instead of
            # * parking a healthy session for having started slowly.
            try:
                async with asyncio.timeout(_LEASE_REFRESH_TIMEOUT_S):
                    held = await store.refresh_owner(owner, ttl_s=_LEASE_TTL_S)
            except asyncio.CancelledError:
                raise
            except TimeoutError as exc:
                log.warning("MTProto lease heartbeat refresh timed out: %s", exc)
                held = None
            except CircuitOpenError as exc:
                # * Expected outage shape: keep the error-level shipper
                # * quiet by logging at warning without a traceback.
                log.warning("MTProto lease heartbeat deferred: %s", exc)
                held = None
            except Exception:
                log.exception("MTProto lease heartbeat failed; retrying next beat")
                held = None
            if held is True:
                missed = 0
                last_success = monotonic()
                await asyncio.sleep(_HEARTBEAT_S)
                continue
            if held is False:
                log.error(
                    "MTProto owner lease lost; stopping the client to avoid "
                    "duplicate session use. Identity lookups fall back to cached "
                    "profiles where the resolution path allows it."
                )
                await _fence_leased_client(c)
                return
            missed += 1
            # * Fence by lease age, not only by beat count: a refresh that
            # * consumes its timeout can make two missed beats outlast the TTL.
            if (
                missed >= _LEASE_MAX_MISSED_BEATS
                or monotonic() - last_success >= _LEASE_TTL_S - _LEASE_FENCE_MARGIN_S
            ):
                log.error(
                    "MTProto lease refresh failed for %d consecutive beats; "
                    "parking the client before a peer can claim the lease.",
                    missed,
                )
                await _fence_leased_client(c)
                return
            await asyncio.sleep(_HEARTBEAT_S)
    except asyncio.CancelledError:
        raise


async def stop() -> None:
    """Disconnect the shared client and release the owner lease.

    Best-effort, never raises (except CancelledError which propagates). The
    lease is extended before the heartbeat stops, because ``Client.stop()``
    joins dispatcher workers and can outlast the normal TTL. The lease is
    released only after the client is confirmed disconnected; when shutdown is
    cancelled mid-stop, the extended lease expires on its own instead of
    letting a peer claim a still-connected auth key.
    """
    global _heartbeat_task, _lease_owner, _client, _stopping
    if _stopping:
        log.debug("MTProto stop already in progress; the owning call finishes it.")
        return
    _stopping = True
    try:
        owner = _lease_owner
        store: PostgresStorage | None = None
        if owner is not None:
            try:
                from tcbot.database.mtproto_store import (  # noqa: PLC0415
                    PostgresStorage,
                )

                store = PostgresStorage(cfg.mtproto_session)
                held = await store.refresh_owner(owner, ttl_s=_STOP_LEASE_TTL_S)
            except asyncio.CancelledError:
                # * The heartbeat must not outlive a cancelled stop: it would
                # * keep extending the lease of a process that is leaving.
                task, _heartbeat_task = _heartbeat_task, None
                if task is not None and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await asyncio.shield(
                            asyncio.gather(task, return_exceptions=True)
                        )
                raise
            except Exception as exc:
                log.debug("MTProto stop could not extend the owner lease: %s", exc)
                store = None
            else:
                if held is False:
                    log.warning(
                        "MTProto stop: the owner lease was already lost; "
                        "another instance may own the session."
                    )
        # * The heartbeat must not race this teardown: it is cancelled only
        # * after the lease extension, so the auth key stays fenced while the
        # * client's dispatcher drains.
        task, _heartbeat_task = _heartbeat_task, None
        cancelled: asyncio.CancelledError | None = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.gather(task, return_exceptions=True)
            except asyncio.CancelledError as exc:
                # * A second cancellation landed during the heartbeat join.
                # * Finish the teardown and re-raise once the lease decision
                # * is made; releasing a still-connected auth key is worse.
                cancelled = exc
        c = _client
        disconnected = True
        if c is not None:
            try:
                await asyncio.wait_for(c.stop(), timeout=_START_STOP_TIMEOUT_S)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("MTProto stop failed (non-fatal): %s", exc)
            disconnected = not _client_is_connected(c)
            if disconnected and _client is c:
                _client = None
        if not disconnected:
            # ! CRITICAL: a client that is still connected keeps the auth key.
            # ! The extended lease stays in place and expires by itself; a
            # ! peer must not claim the key while this process still uses it.
            log.warning(
                "MTProto client is still connected after stop; keeping the "
                "owner lease for %.0fs instead of releasing a live auth key.",
                _STOP_LEASE_TTL_S,
            )
            if cancelled is not None:
                raise cancelled
            return
        if owner is not None:
            if store is None:
                try:
                    from tcbot.database.mtproto_store import (  # noqa: PLC0415
                        PostgresStorage,
                    )
                except ImportError:
                    store = None
                else:
                    store = PostgresStorage(cfg.mtproto_session)
            if store is not None:
                await _release_lease_quietly(store, owner)
            _lease_owner = None
        if cancelled is not None:
            raise cancelled
    finally:
        _stopping = False


def _client_is_connected(c: Client) -> bool:
    """Return the client connection state, treating an unknown value as live."""
    try:
        return bool(getattr(c, "is_connected", False))
    except Exception:
        # * An unreadable state cannot prove the auth key is free.
        return True


def is_auth_dead() -> bool:
    """Report whether Telegram invalidated the shared auth key (see handle_auth_failure)."""
    return _auth_dead


def is_available() -> bool:
    """Report whether MTProto can currently answer identity lookups.

    False when the session was parked, the client was never started, or it
    was stopped. The client's connected flag survives a transport restart, so
    this is not a live-liveness probe. Target resolvers use it to decide
    whether a cached username is an acceptable last resort: while a live
    resolver exists, an unknown username really is unknown and must not be
    guessed from the cache.
    """
    c: Client | None = _client
    return not _auth_dead and c is not None and bool(c.is_connected)


async def ping() -> bool:
    """Prove an authorized MTProto round trip for health probes.

    ``updates.GetState`` is an authorized-session RPC the library itself
    invokes at client start, so a completed call proves more than
    transport: a revoked session cannot answer it. Returns False without
    invoking when parked or disconnected. Fatal auth outcomes park
    through the same seam as lookups; other failures are a soft False
    for the caller's freshness snapshot. Cancellation propagates.
    """
    c: Client | None = _client
    if _auth_dead or c is None or not c.is_connected:
        return False
    try:
        # * Direct submodule import: the functions package does not export
        # * the updates namespace, and the raw layer is a heavy extra that
        # * should only load on first use.
        from pyrogram.raw.functions.updates.get_state import (  # noqa: PLC0415
            GetState,
        )

        async with asyncio.timeout(TELEGRAM_LOOKUP_TIMEOUT):
            await c.invoke(GetState(), retries=1)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        await note_auth_failure(exc)
        return False
    return True


def is_auth_key_duplicated(exc: BaseException) -> bool:
    """Check whether *exc* is Telegram's 406 AUTH_KEY_DUPLICATED."""
    return _taxonomy_is_auth_key_duplicated(exc)


def is_auth_key_not_found(exc: BaseException) -> bool:
    """Check whether *exc* is Telegram's transport 404 AUTH_KEY_NOT_FOUND.

    Kurigram raises this from the session receive worker when the server
    reports the auth key is gone. It is a ``TransportError`` subclass, not
    an ``RPCError``, so it is detected in its own module instead.
    """
    return _taxonomy_is_auth_key_not_found(exc)


def is_session_revoked(exc: BaseException) -> bool:
    """Check whether Telegram revoked the stored session (401 SESSION_REVOKED).

    A revoked session is not a transport failure: the auth key is still
    present locally but Telegram no longer accepts it, because the session
    was terminated from another client. Startup clears the stale session
    and performs one fresh bot-token login; a late runtime failure parks
    the client instead of reconnecting inside a live handler.
    """
    return _taxonomy_is_session_revoked(exc)


def _is_auth_fatal(exc: BaseException) -> bool:
    """Return True when *exc* means the stored session can never reconnect."""
    return (
        is_auth_key_duplicated(exc)
        or is_auth_key_not_found(exc)
        or is_session_revoked(exc)
    )


async def _park_on_auth_failure(exc: BaseException) -> None:
    """Park MTProto when a lookup reports an invalidated session.

    Runtime lookups swallow their errors and fall through to the next
    resolver, which would keep a revoked session in place and log a debug
    line per lookup. The first fatal error parks the client instead, so the
    log carries one actionable line and every later lookup returns quickly.
    """
    if _auth_dead or not _is_auth_fatal(exc):
        return
    await handle_auth_failure()


async def handle_auth_failure() -> None:
    """Park MTProto after Telegram invalidates the shared auth key.

    Idempotent and never raises: stops the client, releases the lease, and
    marks the session dead so every resolver stops hammering a dead key.
    Startup handles session recovery once under the lease; a failure while
    the process is live is reported to the operator and needs a restart
    rather than an in-process re-login that could race a live duplicate.
    """
    global _auth_dead
    if _auth_dead:
        return
    _auth_dead = True
    request_fatal_shutdown("the MTProto session was invalidated by Telegram")
    log.error(
        "MTProto session invalidated by Telegram (406 AUTH_KEY_DUPLICATED, "
        "transport 404 AUTH_KEY_NOT_FOUND, or 401 SESSION_REVOKED): the "
        "stored session is dead. Parked MTProto; identity lookups fall back to "
        "cached profiles where the resolution path allows it. Operator action: "
        "stop every bot instance, delete the "
        "'%s:*' docs from mtproto_state, then boot one.",
        cfg.mtproto_session,
    )

    def _teardown_done(task: asyncio.Task[None]) -> None:
        _park_tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                log.debug("MTProto park-teardown failed (non-fatal): %s", exc)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        try:
            await stop()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("MTProto park-teardown failed (non-fatal): %s", exc)
        return
    # ! CRITICAL: Client.stop() joins dispatcher workers, including the lookup
    # ! worker calling this function. Awaiting it here deadlocks until the
    # ! worker is cancelled. Detach the teardown; _auth_dead already stops all
    # ! further lookups from reusing the dead session.
    task = loop.create_task(stop(), name="tcbot.mtproto-park-teardown")
    _park_tasks.add(task)
    task.add_done_callback(_teardown_done)


async def note_auth_failure(exc: BaseException) -> bool:
    """Park the session when *exc* proves global auth death.

    Public seam for delivery paths that must not import the private park
    helper: the first fatal-auth failure parks once (idempotent through
    ``handle_auth_failure``), any other exception is a no-op returning
    False so the caller keeps its existing failure handling.
    """
    if _auth_dead or not is_global_auth_death(exc):
        return False
    await handle_auth_failure()
    return True


# ───────────────────────── Identity resolution ─────────────────────── #


async def _fetch_user(target_id: int) -> User | None:
    """Single peer lookup shared by resolve_user and is_bot_user.

    Returns the raw peer, or None when the client is down, the lookup
    times out, or the peer is unknown/rate-limited. Cancellation propagates.
    """
    c: Client | None = _client
    if _auth_dead or c is None or not c.is_connected:
        return None
    try:
        async with asyncio.timeout(TELEGRAM_LOOKUP_TIMEOUT):
            return await c.get_users(target_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # * Either way the answer is "not now": never sleep the moderation
        # * loop for it. Only the 420 family carries a real wait, so the
        # * shared duration owner decides instead of a generic ``value``.
        await _park_on_auth_failure(exc)
        wait = flood_wait_delay(exc)
        if wait is not None:
            log.warning(
                "MTProto FloodWait for %d: retry in %ss.",
                target_id,
                int(wait.total_seconds()),
            )
        else:
            log.debug("MTProto resolve failed for %d: %s", target_id, exc)
        return None


async def resolve_user(target_id: int) -> tuple[str, str | None, str | None] | None:
    """Resolve (first_name, username, last_name) for a user ID via MTProto.

    Returns None when the client is not running (not started or stopped),
    when it drops mid-run, or when the peer is unknown, rate-limited, or nameless:
    every case just means "fall through to the next resolution source".
    Cancellation always propagates.
    """
    user = await _fetch_user(target_id)
    if user is None:
        return None
    fname: str = getattr(user, "first_name", "") or ""
    if not fname:
        return None
    return fname, getattr(user, "username", None), getattr(user, "last_name", None)


async def resolve_username(username: str) -> tuple[int, str, str | None] | None:
    """Resolve an @username to (user_id, first_name, username) via MTProto.

    Catches what Bot API username lookups miss (proven live: a username
    ``get_chat`` rejected resolved here). Exact match only, so moderation
    paths can trust it like any verified @username. Returns None when the
    client is down or the username is unknown/taken-down. Resolved peers
    stay in shared storage for later direct ID lookups.
    """
    c: Client | None = _client
    if _auth_dead or c is None or not c.is_connected:
        return None
    try:
        from pyrogram import raw  # noqa: PLC0415 (heavy extra; import only on use)

        async with asyncio.timeout(TELEGRAM_LOOKUP_TIMEOUT):
            resolved = await c.invoke(
                raw.functions.contacts.ResolveUsername(username=username.lstrip("@"))  # type: ignore[attr-defined]
            )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        await _park_on_auth_failure(exc)
        log.debug("MTProto username resolve failed for %s: %s", username, exc)
        return None
    for user in resolved.users:
        fname: str = getattr(user, "first_name", "") or ""
        if fname:
            return user.id, fname, getattr(user, "username", None)
    return None


async def deleted_user_ids(user_ids: Sequence[int]) -> set[int]:
    """Return the ids Telegram reports as deleted accounts for one batch.

    One ``get_users`` call covers the whole batch. The caller must treat a
    raised error as "nothing verified": an unknown answer must never be
    read as a live account, and the batch has to be retried later.
    """
    c: Client | None = _client
    if _auth_dead or c is None or not c.is_connected:
        raise RuntimeError("MTProto client is not connected.")
    ids = [int(uid) for uid in user_ids if uid > 0]
    if not ids:
        return set()
    async with asyncio.timeout(TELEGRAM_LOOKUP_TIMEOUT):
        users = await c.get_users(ids)
    deleted: set[int] = set()
    for user in users:
        if getattr(user, "is_deleted", False):
            deleted.add(int(getattr(user, "id", 0) or 0))
    return deleted


async def is_bot_user(target_id: int) -> bool | None:
    """Return is_bot for a user ID via MTProto, or None when unknowable.

    Uses the same peer lookup as resolve_user but surfaces the bot flag
    instead of the name triple. Promotion and transfer guards use it to
    refuse bot targets; client down, unknown peer, flood, a non-user peer
    (a group or channel id), and a nameless user all map to None (unknown,
    never False-as-fact).
    """
    user = await _fetch_user(target_id)
    if user is None or not getattr(user, "first_name", ""):
        return None
    is_bot = getattr(user, "is_bot", None)
    if is_bot is None:
        return None
    return bool(is_bot)
