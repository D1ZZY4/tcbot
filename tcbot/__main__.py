# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Bot entry point: Kurigram polling lifecycle, errors, and startup."""

from __future__ import annotations

import asyncio
import contextlib
import sys
import traceback
from typing import TYPE_CHECKING

from pyrogram import ContinuePropagation, idle
from pyrogram.handlers import (
    CallbackQueryHandler,
    ChatJoinRequestHandler,
    ChatMemberUpdatedHandler,
    ErrorHandler,
    MessageHandler,
)
from pyrogram.types import CallbackQuery, ChatJoinRequest, ChatMemberUpdated, Message

from tcbot import cfg
from tcbot import database as db
from tcbot.alive import run_health_probe, set_polling_active, start_keepalive
from tcbot.database import mtproto as mtproto_mod
from tcbot.database import pg_cron, redis_client
from tcbot.database import scheduler as sched_mod
from tcbot.database.cache import drain_redis_mutations
from tcbot.database.engine import close as close_database
from tcbot.database.engine import connect
from tcbot.modules import get_handlers, handler_group
from tcbot.modules.helper.context import bot_identity
from tcbot.modules.helper.extraction import refresh as identity_refresh
from tcbot.modules.helper.handlers import (
    context_snapshot,
    current_ctx,
    error_context,
    shutdown_dispatcher,
)
from tcbot.modules.helper.pipelines import connect_common
from tcbot.modules.helper.pipelines.ban_session import drain_proof_sessions
from tcbot.modules.helper.pipelines.errors import report
from tcbot.modules.helper.rich.edit_msg import answer_ack
from tcbot.utils.circuit_breaker import CircuitOpenError
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.errors import classify
from tcbot.utils.errors.exceptions import (
    PollingConflictError,
    is_connection_error,
    is_pool_timeout,
)
from tcbot.utils.errors.redaction import scrub_sentry_event, scrub_text
from tcbot.utils.i18n import ensure_loaded
from tcbot.utils.logger import ERROR_LEVEL, get_logger, set_text_scrubber
from tcbot.utils.logger import setup as setup_logging
from tcbot.utils.tasks import TaskTracker
from tcbot.utils.transport import TELEGRAM_STARTUP_LOOKUP_TIMEOUT
from tcbot.workers.enforcement.core import configure as configure_enforcement
from tcbot.workers.enforcement.core import run as run_enforcement
from tcbot.workers.enforcement.releases import (
    drain_claim_releases as drain_enforcement_releases,
)
from tcbot.workers.review_cards import configure as configure_review_cards
from tcbot.workers.review_cards import (
    drain_claim_releases as drain_review_card_releases,
)
from tcbot.workers.review_cards import run as run_review_cards

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from pyrogram import Client
    from pyrogram.types import Chat

try:  # Optional performance extra: uvloop replaces the asyncio loop on Linux.
    import uvloop  # type: ignore[reportMissingImports]
except ImportError:
    uvloop = None  # type: ignore[assignment]

try:  # Optional observability extra: error monitoring.
    import sentry_sdk  # type: ignore[reportMissingImports]
    from sentry_sdk.integrations.loguru import LoguruIntegration  # type: ignore[reportMissingImports]
except ImportError:
    sentry_sdk = None  # type: ignore[assignment]
    LoguruIntegration = None  # type: ignore[assignment, misc]

log = get_logger(__name__)

# ─────────────────────────────── Constants ─────────────────────────────── #

# * The catch-all cache handler must run before module handlers. Kurigram
# * stops at the first handler that consumes an update, so a later group would
# * never see commands and callbacks. It passes the update on so the module
# * handlers still own it.
_HANDLER_GROUP_CACHE: int = -1
# * Last responder: flows release callbacks they do not own with
# * ContinuePropagation. This group acknowledges a tap nobody claimed so no
# * client spinner is left hanging. Handler groups are parallel layers, not
# * fallbacks: this runs after every group-0 callback too, so a second answer
# * is expected and fails benignly (Telegram accepts one answer per query).
_HANDLER_GROUP_UNOWNED: int = 20
_FATAL_BORDER_WIDTH: int = 70
_FATAL_RED: str = "\033[38;5;203m"
_FATAL_RESET: str = "\033[0m"
_ERROR_CONTEXT_TEXT_LEN: int = 120
_MEMBER_CACHE_MAX_CONCURRENT: int = 20
_MEMBER_CACHE_DROP_REPORT_EVERY: int = 100
# * A cold bot pays the MTProto peer resolution and its PostgreSQL write on
# * the first get_chat. Two attempts keep a transient database stall from
# * aborting every restart while still failing a genuinely broken MAIN_GROUP.
_PRIMARY_LOOKUP_ATTEMPTS: int = 2
_PRIMARY_LOOKUP_RETRY_DELAY_S: float = 2.0

_member_cache_tasks = TaskTracker("member cache")
_startup_tasks = TaskTracker("startup warm-up")
_asyncio_report_tasks = TaskTracker("async error reports")
_health_probe_tasks = TaskTracker("health probe")
_member_cache_drops: int = 0


# ───────────────────────────── Member cache ────────────────────────────── #


async def _cache_identity(client: Client, user: object) -> None:
    """Cache the acting user of every update; skip bots and empty names."""
    global _member_cache_drops
    uid = getattr(user, "id", None)
    if not uid or getattr(user, "is_bot", False) or not getattr(user, "first_name", ""):
        return

    async def _do_cache() -> None:
        try:
            await db.users_cache.harvest_user_identity(
                uid,
                getattr(user, "username", None),
                str(getattr(user, "first_name", "") or ""),
                getattr(user, "last_name", None),
                # * Per-update harvest is background work: lane-bound so a
                # * burst of new names cannot queue against interactive
                # * handlers at the admission gate.
                background=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("Member cache update failed for %d: %s", uid, exc)

    if _member_cache_tasks.pending >= _MEMBER_CACHE_MAX_CONCURRENT:
        _member_cache_drops += 1
        if _member_cache_drops % _MEMBER_CACHE_DROP_REPORT_EVERY == 0:
            log.warning(
                "Member cache harvest saturated (%d in flight): %d identity "
                "updates dropped since startup.",
                _MEMBER_CACHE_MAX_CONCURRENT,
                _member_cache_drops,
            )
        return
    _member_cache_tasks.spawn(_do_cache())


async def _on_any_update(client: Client, update: object) -> None:
    """Cache identity from a typed Kurigram update that carries a user."""
    if isinstance(update, (Message, CallbackQuery, ChatMemberUpdated, ChatJoinRequest)):
        user = update.from_user
        if user is not None:
            await _cache_identity(client, user)
    # * Caching must not consume the update: module handlers own commands and
    # * callbacks. Reaching the last-responder group is then possible only for
    # * callbacks no module claimed.
    raise ContinuePropagation()


async def _answer_unowned_callback(_client: Client, query: CallbackQuery) -> None:
    """Acknowledge a callback that no flow claimed, without touching state."""
    await answer_ack(query)


# ─────────────────────────────── Error layers ───────────────────────────── #


async def _error_handler(
    client: object,
    exc: BaseException,
    handler: object,
    update: object,
    users: object,
    chats: object,
) -> None:
    """Report unhandled Kurigram handler exceptions to LOG_ERRORS."""
    # * A handler that died before answering leaves the tapper's spinner
    # * running until the client timeout, including on the suppressed
    # * branches below. Acknowledge first; the helper swallows every
    # * non-cancellation failure, so a handler that already answered
    # * degrades to a debug log here.
    if isinstance(update, CallbackQuery):
        await answer_ack(update)
    if is_connection_error(exc) or isinstance(exc, CircuitOpenError):
        log.warning("Handler aborted: %s", exc)
        return
    if is_pool_timeout(exc):
        log.warning("Database pool saturated (not reported): %s", exc)
        return
    if isinstance(exc, (TimeoutError, ConnectionError)):
        log.warning("Transient network error (not reported): %s", exc)
        return
    if isinstance(exc, PollingConflictError):
        # * Another instance is polling this bot. It is an operator situation,
        # * not a defect: keep the traceback out of the log and route one
        # * actionable report to the owner.
        log.warning(
            "Telegram refused the poll: another instance is polling this "
            "bot. Stop the other instance or give each one its own token."
        )
        # * Best effort like the main path below: a reporting failure must
        # * not escape the Kurigram error handler and mask the conflict.
        try:
            await report.report_exc(exc)
        except Exception as report_exc:
            log.warning("Error report failed: %s", report_exc)
        return
    if classify._is_benign(exc):
        return
    snapshot = error_context(exc)
    if snapshot is None:
        ctx = current_ctx()
        snapshot = context_snapshot(ctx) if ctx is not None else None
    context_parts: list[str] = []
    # * Fail closed: an unknown chat type is treated as private, so message
    # * text and callback data stay out of the shipped context.
    is_private = str((snapshot or {}).get("chat_type") or "") not in (
        "group",
        "supergroup",
        "channel",
        "forum",
    )
    if snapshot:
        name = snapshot.get("user_name")
        user_id = snapshot.get("user_id")
        if name:
            context_parts.append(
                f"User: {name}" if is_private else f"User: {name} ({user_id})"
            )
        chat_id = snapshot.get("chat_id")
        if chat_id:
            context_parts.append(
                "Chat: DM"
                if is_private
                else f"Chat: {snapshot.get('chat_title') or 'group'} ({chat_id})"
            )
        text = snapshot.get("text")
        if text and not is_private:
            context_parts.append(f"Text: {str(text)[:_ERROR_CONTEXT_TEXT_LEN]}")
        # * Private chats get the same minimization for callback data as
        # * for message text above: identifiers stay in the conversation.
        callback_data = snapshot.get("callback_data")
        if callback_data and not is_private:
            context_parts.append(f"CBQ data: {callback_data}")
    context_str = scrub_text(" | ".join(context_parts)) if context_parts else None
    # * Reporting is best effort: a failure inside it must not hide the
    # * original exception's console traceback below.
    try:
        await report.report_exc(exc, context=context_str)
    except Exception as report_exc:
        log.warning("Error report failed: %s", report_exc)
    # * The console path scrubs the exception text the same way the
    # * shipped report is scrubbed, so a token-shaped string in an
    # * exception message cannot reach the operator's terminal.
    log.error(
        "Unhandled exception for update %s%s%s",
        getattr(update, "id", "?"),
        f" | {context_str}" if context_str else "",
        f" | {scrub_text(repr(exc))}",
        exc_info=exc,
    )


def _make_asyncio_exc_handler() -> Callable[[asyncio.AbstractEventLoop, dict], None]:
    """Return an asyncio exception handler mirroring errors to the reporter."""

    def handler(_loop: asyncio.AbstractEventLoop, context: dict) -> None:
        """Forward asyncio exceptions to the error reporter."""
        exc = context.get("exception")
        msg = context.get("message", "Unhandled asyncio exception")
        future = context.get("future") or context.get("task")
        if exc is None and future is not None:
            try:
                if future.done() and not future.cancelled():
                    with contextlib.suppress(
                        asyncio.CancelledError, asyncio.InvalidStateError
                    ):
                        exc = future.exception()
            except Exception:
                exc = None
        detail = scrub_text(
            f"{msg} | Exception: {exc!r} | Task: {future!r}"
            if exc is not None and future is not None
            else (f"{msg} | Task: {future!r}" if future else msg)
        )
        if isinstance(exc, (TimeoutError, ConnectionError)):
            log.debug("[asyncio] transient (not reported): %s", exc)
            return
        if exc is not None and (
            is_connection_error(exc) or isinstance(exc, CircuitOpenError)
        ):
            log.debug("[asyncio] transient (not reported): %s", exc)
            return
        if exc is not None and is_pool_timeout(exc):
            log.debug("[asyncio] pool saturated (not reported): %s", exc)
            return
        if classify._is_benign(exc):
            log.debug("[asyncio] benign (not reported): %s", exc)
            return
        # * Detail is scrubbed once here so both the console line and the
        # * shipped report carry the same safe text.
        log.error(
            "[asyncio] %s%s",
            detail,
            f" - {scrub_text(str(exc))}" if exc else "",
            exc_info=exc,
        )
        if exc is not None and (
            mtproto_mod.is_auth_key_duplicated(exc)
            or mtproto_mod.is_auth_key_not_found(exc)
            or mtproto_mod.is_session_revoked(exc)
        ):
            if mtproto_mod.is_auth_dead():
                return
            _asyncio_report_tasks.spawn(mtproto_mod.handle_auth_failure())
        if exc is not None:
            _asyncio_report_tasks.spawn(report.report_exc(exc, context=detail))

    return handler


# ─────────────────────────────── Lifecycle ─────────────────────────────── #


def loop_factory() -> Callable[[], asyncio.AbstractEventLoop] | None:
    """Return the uvloop loop factory, or None when the package is absent."""
    return None if uvloop is None else uvloop.new_event_loop


async def _warm_hot_caches() -> None:
    """Pre-warm the caches the first command and callback taps always read.

    A cold locale cache makes the first `/start` pay the Redis and database
    miss chain inside the handler. Warming it at boot moves that latency out
    of the user-visible path.
    """
    try:
        owner_id_r, groups_r, community_r = await asyncio.gather(
            db.users_roles.get_owner_id(),
            db.groups_db.active_groups(),
            db.settings_db.get_community_locale(),
            return_exceptions=True,
        )
        throw_if_cancelled((owner_id_r, groups_r, community_r))
        if isinstance(groups_r, BaseException):
            log.debug("Cache warm-up: active_groups failed (non-fatal): %s", groups_r)
        if isinstance(community_r, BaseException):
            log.debug(
                "Cache warm-up: community locale failed (non-fatal): %s", community_r
            )
        if isinstance(owner_id_r, int):
            role_r, locale_r = await asyncio.gather(
                db.users_roles.get_effective_role(owner_id_r),
                db.settings_db.get_user_locale(owner_id_r),
                return_exceptions=True,
            )
            throw_if_cancelled((role_r, locale_r))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("Cache warm-up failed (non-fatal): %s", exc)


async def _read_primary_group(client: Client) -> Chat:
    """Read the configured primary group with the startup lookup budget.

    Kurigram's ``get_chat`` resolves the peer through the PostgreSQL-backed
    storage and writes the fetched peer back, so a cold process pays two
    database round trips inside the call. The readiness check only needs the
    chat type, so ``force_full=False`` skips the full-channel parse and its
    extra lookups. A transient stall is retried once instead of aborting the
    boot, while a chat Telegram never returns still fails the startup gate.
    """
    last_exc: Exception | None = None
    for attempt in range(1, _PRIMARY_LOOKUP_ATTEMPTS + 1):
        try:
            async with asyncio.timeout(TELEGRAM_STARTUP_LOOKUP_TIMEOUT):
                chat = await client.get_chat(cfg.main_group, force_full=False)
            if chat is None:
                raise LookupError("Telegram returned no chat for MAIN_GROUP")
            return chat
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            last_exc = exc
            if attempt == _PRIMARY_LOOKUP_ATTEMPTS:
                break
            log.warning(
                "MAIN_GROUP lookup attempt %d/%d failed (%s); retrying in %.0fs.",
                attempt,
                _PRIMARY_LOOKUP_ATTEMPTS,
                type(exc).__name__,
                _PRIMARY_LOOKUP_RETRY_DELAY_S,
            )
            await asyncio.sleep(_PRIMARY_LOOKUP_RETRY_DELAY_S)
    raise RuntimeError(
        "MAIN_GROUP could not be read; the bot needs access to the "
        "configured primary group before it starts"
    ) from last_exc


async def _validate_primary_group(client: Client) -> None:
    """Refuse a MAIN_GROUP that cannot enforce per-user restrictions.

    A basic group has no per-user ban or mute primitive, and a channel has no
    member list. The connect flow already refuses both; the configured primary
    group must pass the same bar before it joins every federation fan-out.
    """
    if not cfg.main_group:
        return
    chat = await _read_primary_group(client)
    kind = getattr(getattr(chat, "type", None), "value", None)
    if kind not in ("supergroup", "forum"):
        raise RuntimeError(
            "MAIN_GROUP must be a supergroup or forum group; a basic group "
            "or channel cannot be the federation primary group"
        )


async def _error_report_owner() -> int:
    """Return the live Owner for infra-only error DMs.

    The configured ``OWNER_ID`` is only the seed for a community that has no
    Owner yet. After an ownership transfer, that configured id can name a
    person who no longer holds the role, so the reporter must target the
    stored Owner. A failed read keeps the configured seed rather than
    disabling owner-only alerts.
    """
    try:
        owner_id = await db.users_roles.get_owner_id(fresh=True)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("Live owner read failed; using the configured seed: %s", exc)
        return cfg.initial_owner_id
    return owner_id or cfg.initial_owner_id


async def init_shared_subsystems(client: Client) -> None:
    """Connect PostgreSQL/Redis, start MTProto, and attach the error reporter."""
    # * Catalog loading is synchronous file I/O; keep it off the event loop so
    # * startup latency does not stall the loop before polling begins.
    await asyncio.to_thread(ensure_loaded)
    log.info("Connecting to PostgreSQL...")
    await connect()
    log.info("Running parallel setup (owner seed, Redis, MTProto)...")
    destinations_r, owner_r, primary_r, redis_r = await asyncio.gather(
        db.groups_db.ensure_destinations(
            (
                (cfg.proofs[0], cfg.proofs[1] is not None),
                (cfg.logs[0], cfg.logs[1] is not None),
                (cfg.logs_errors[0], cfg.logs_errors[1] is not None),
                (cfg.appeals[0], cfg.appeals[1] is not None),
                (cfg.main_channel, False),
                *((chat_id, False) for chat_id in cfg.extra_infra_chats),
            )
        ),
        db.users_roles.ensure_initial_owner(cfg.initial_owner_id),
        db.groups_db.ensure_primary_group(cfg.main_group),
        redis_client.connect_if_configured(),
        return_exceptions=True,
    )
    throw_if_cancelled((destinations_r, owner_r, primary_r, redis_r))
    if isinstance(destinations_r, BaseException):
        log.warning("Destination registration failed (non-fatal): %s", destinations_r)
    if isinstance(owner_r, BaseException):
        if cfg.initial_owner_id > 0:
            # ! CRITICAL: booting ownerless leaves a leaderless federation
            # * (owner-only gates fail closed, error DMs fall back to the
            # * seed) until the next restart. The seed is idempotent, so a
            # * supervisor restart is the safe retry; a configured seed
            # * that cannot land is fatal, like the primary group below.
            raise owner_r
        log.warning("ensure_initial_owner failed (non-fatal): %s", owner_r)
    if isinstance(primary_r, BaseException):
        if cfg.main_group:
            # ! CRITICAL: Python delivery binds cfg.main_group while the SQL
            # * functions read community_settings.primary_chat_id. Booting
            # * with the two diverged would queue zero targets for the
            # * primary in one layer and insert them in the other, silently.
            # * A configured primary that cannot register is fatal; an
            # * unconfigured one (0) keeps the non-fatal path.
            raise primary_r
        log.warning("Primary group registration failed (non-fatal): %s", primary_r)
    # * Handlers attach before the client connects: Kurigram's dispatcher
    # * workers go live inside Client.start(), and an update consumed with
    # * zero handlers registered is dropped silently and permanently. The
    # * catalog preload and DB connect above are the only registration-time
    # * prerequisites; everything that finishes later is dispatch-time only
    # * and tolerated (workers skip unconfigured ticks, runs queue durably).
    register_handlers(client)
    if not await mtproto_mod.start():
        # * Kurigram is the only transport now: without its session this
        # * process cannot receive updates at all, so fail loudly instead of
        # * exiting 0 and looking healthy to a supervisor.
        raise RuntimeError(
            "MTProto session is unavailable (duplicate instance or dead session). "
            "Stop the other instance or repair the session before starting again."
        )
    # * Attach before the startup lookups: polling has begun, so a handler
    # * error in this window would otherwise be logged but never shipped.
    # * The configured seed is used until the live Owner read below refreshes
    # * it, and owner-only routing stays enabled meanwhile.
    lec, let = cfg.logs_errors
    report.attach(client, lec, let, owner_id=cfg.initial_owner_id)
    # * The primary-group gate, the live Owner read, and the bot identity
    # * cache are independent lookups; run them together instead of stacking
    # * three network waits at boot.
    primary_r, owner_r, identity_r = await asyncio.gather(
        _validate_primary_group(client),
        _error_report_owner(),
        # * Cache the bot's own identity once, so display names, links, and
        # * self-target checks never pay for a lookup inside an update handler.
        bot_identity(client),
        return_exceptions=True,
    )
    throw_if_cancelled((primary_r, owner_r, identity_r))
    if isinstance(primary_r, BaseException):
        raise primary_r
    if isinstance(owner_r, BaseException):
        raise owner_r
    if isinstance(identity_r, BaseException):
        raise identity_r
    # * The reporter is already attached; only the live Owner may have moved
    # * since the seed (an ownership transfer before this boot).
    report.set_owner(owner_r if isinstance(owner_r, int) else cfg.initial_owner_id)


def register_handlers(client: Client) -> None:
    """Attach the cache harvester, module handlers, and the error handler."""
    for factory in (
        MessageHandler,
        CallbackQueryHandler,
        ChatMemberUpdatedHandler,
        ChatJoinRequestHandler,
    ):
        client.add_handler(factory(_on_any_update), _HANDLER_GROUP_CACHE)
    for handler in get_handlers():
        client.add_handler(handler, handler_group(handler))
    client.add_handler(
        CallbackQueryHandler(_answer_unowned_callback), _HANDLER_GROUP_UNOWNED
    )
    client.add_handler(ErrorHandler(_error_handler))


async def _shutdown_speedtest() -> None:
    """Release the netspeed module's dedicated measurement worker."""
    # * Only when discovery actually loaded the module: a filtered-out
    # * netspeed was never imported, and importing it here would execute
    # * its module body purely to shut down an executor that never ran.
    module = sys.modules.get("tcbot.modules.netspeed")
    if module is None:
        return
    await module.shutdown_speedtest()


async def _drain_health_probe() -> None:
    """Stop the /health probe loop before the clients it pings go away."""
    await _health_probe_tasks.drain(timeout=0.5)


async def _shutdown_step(
    label: str, step: Callable[[], Awaitable[None]]
) -> BaseException | None:
    """Run one teardown step, returning a fatal signal instead of ending teardown."""
    try:
        await step()
    except asyncio.CancelledError as exc:
        log.debug("Shutdown step %s cancelled; continuing teardown.", label)
        return exc
    except Exception as exc:
        log.warning("Shutdown step %s failed (non-fatal): %s", label, exc)
    except BaseException as exc:
        # * A second SIGINT or SIGTERM surfaces as KeyboardInterrupt or
        # * SystemExit. The remaining drains and the database close must still
        # * run; the first signal is re-raised once teardown is complete.
        log.warning("Shutdown step %s interrupted; continuing teardown.", label)
        return exc
    return None


async def _shutdown_subsystems() -> None:
    """Stop background work and close every external client."""
    # ! CRITICAL: a second cancellation during an early drain used to jump
    # ! straight to client disposal, abandoning the remaining drains. Every
    # ! step now runs; the first cancellation is re-raised only at the end.
    # * Drain proof sessions first: a flush calls execute_ban, which needs the
    # * connected client for the proof upload and enforcement. Stopping the
    # * client first would make the drain unable to finish a pending ban. The
    # * lease stays held during this bounded drain and is released only after
    # * the client disconnects.
    cancelled: BaseException | None = None
    steps: tuple[tuple[str, Callable[[], Awaitable[None]]], ...] = (
        ("proof sessions", drain_proof_sessions),
        # * Stop producing scheduled work before the client disconnects; a
        # * tick that starts after the client stops only burns retry attempts.
        ("scheduler", sched_mod.stop),
        # * Stop pinging before the drains below: the probe loop is
        # * infinite, so drain it with a short budget and let the tracker
        # * cancel the sleeping loop instead of waiting out its interval.
        ("health probe", _drain_health_probe),
        # * Telegram-dependent drains run while the client is still
        # * connected: error reports, identity refreshes, harvests, and
        # * pending deliveries all send through it.
        ("error reports", _asyncio_report_tasks.drain),
        ("identity refresh", identity_refresh.identity_refresh_tasks.drain),
        ("member harvest", connect_common.harvest_tasks.drain),
        ("pending reports", report.drain_pending),
        # * Detached claim releases write only to the database, which closes
        # * last; drain them before the client stops so no release writes
        # * against a closing pool.
        ("enforcement claim releases", drain_enforcement_releases),
        ("review-card claim releases", drain_review_card_releases),
        ("MTProto lease", mtproto_mod.stop),
        ("dispatcher", shutdown_dispatcher),
        ("MTProto park tasks", mtproto_mod.drain_park_tasks),
        ("speedtest", _shutdown_speedtest),
        ("member cache", _member_cache_tasks.drain),
        ("startup warm-up", _startup_tasks.drain),
        ("Redis mutations", drain_redis_mutations),
    )
    for label, step in steps:
        outcome = await _shutdown_step(label, step)
        if outcome is not None and cancelled is None:
            cancelled = outcome
    # ! CRITICAL: close the database last, even when an earlier step or the
    # ! Redis disposal was cancelled, so no pool is left open on exit.
    for label, step in (("Redis", redis_client.close), ("database", close_database)):
        outcome = await _shutdown_step(label, step)
        if outcome is not None and cancelled is None:
            cancelled = outcome
    if cancelled is not None:
        raise cancelled


async def _run_polling() -> None:
    """Run the single Kurigram client through start, idle and shutdown."""
    client = mtproto_mod.client()
    asyncio.get_running_loop().set_exception_handler(_make_asyncio_exc_handler())
    try:
        await init_shared_subsystems(client)
        configure_enforcement(client)
        configure_review_cards(client)
        pg_cron_active = await pg_cron.sync_schedules()
        await sched_mod.start(
            cfg.database_url,
            database_jobs_in_pg_cron=pg_cron_active,
            enforcement_job=run_enforcement,
            notification_job=run_review_cards,
        )
        _startup_tasks.spawn(_warm_hot_caches())
        # * Refresh the /health live-probe snapshot off the request path:
        # * the Flask thread only reads it, so health polls never queue on
        # * the database pool or the MTProto session.
        _health_probe_tasks.spawn(run_health_probe())
        # * A dropped connection after init would otherwise skip idle(),
        # * return normally and exit 0 while receiving no updates. A
        # * supervisor that restarts on failure would leave the bot down.
        if not client.is_connected:
            raise RuntimeError(
                "Kurigram client disconnected before the polling loop; "
                "refusing to exit successfully without receiving updates."
            )
        # * Handlers attached inside init_shared_subsystems, before the
        # * client connected, so no dispatch window runs handlerless.
        log.info("Bot initialised. Running Kurigram polling loop...")
        set_polling_active(active=True)
        idle_task = asyncio.create_task(idle(), name="tcbot-polling-idle")
        fatal_task = asyncio.create_task(
            mtproto_mod.wait_for_fatal_shutdown(), name="tcbot-mtproto-fatal"
        )
        sched_fatal_task = asyncio.create_task(
            sched_mod.wait_for_fatal(), name="tcbot-scheduler-fatal"
        )
        try:
            done, _pending = await asyncio.wait(
                {idle_task, fatal_task, sched_fatal_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if idle_task in done:
                fatal_task.cancel()
                sched_fatal_task.cancel()
                await asyncio.gather(
                    fatal_task, sched_fatal_task, return_exceptions=True
                )
                if idle_task.cancelled():
                    raise asyncio.CancelledError
                error = idle_task.exception()
                if error is not None:
                    raise error
            else:
                # * A fatal task that ended cancelled or carrying an
                # * exception must not mask the real failure behind a
                # * second exception from .result().
                failed_task = fatal_task if fatal_task in done else sched_fatal_task
                label = (
                    "MTProto polling stopped"
                    if failed_task is fatal_task
                    else "Scheduler stopped"
                )
                if failed_task.cancelled():
                    reason = "the fatal-shutdown signal was cancelled"
                else:
                    failed_exc = failed_task.exception()
                    reason = (
                        failed_task.result()
                        if failed_exc is None
                        else f"the fatal-shutdown signal failed: {failed_exc}"
                    )
                for task in (idle_task, fatal_task, sched_fatal_task):
                    if task is not failed_task and not task.done():
                        task.cancel()
                await asyncio.gather(
                    idle_task, fatal_task, sched_fatal_task, return_exceptions=True
                )
                # * The process must exit non-zero: supervisors restart an
                # * exited process, not one that stays alive without polling.
                raise RuntimeError(f"{label}: {reason}")
        finally:
            for task in (idle_task, fatal_task, sched_fatal_task):
                if not task.done():
                    task.cancel()
            # * Shielded: a second cancellation must not abandon the join
            # * and leak the polling tasks into loop teardown.
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(
                    asyncio.gather(
                        idle_task,
                        fatal_task,
                        sched_fatal_task,
                        return_exceptions=True,
                    )
                )
    except asyncio.CancelledError:
        log.info("Polling cancelled.")
        raise
    finally:
        # * Clear before any await so a cancellation during shutdown cannot
        # * leave /health green after polling has already stopped.
        set_polling_active(active=False)
        await _shutdown_subsystems()
        log.info("Bot shutdown complete.")


def _print_fatal(stage: str, exc: BaseException) -> None:
    """Print a fatal startup error with traceback to stderr."""
    border = "=" * _FATAL_BORDER_WIDTH
    detail = scrub_text(f"{type(exc).__name__}: {exc}")
    print(f"\n{_FATAL_RED}{border}", file=sys.stderr)
    print(f" FATAL STARTUP ERROR in stage: {stage}", file=sys.stderr)
    print(f" {detail}", file=sys.stderr)
    print(f"{border}", file=sys.stderr)
    tb_text = scrub_text(
        "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    )
    print(f"{_FATAL_RED}{tb_text}{_FATAL_RESET}", file=sys.stderr, end="")
    print(f"{border}{_FATAL_RESET}", file=sys.stderr)


def main() -> None:
    """Configure and run the Kurigram polling application."""
    # * Reading the configuration can itself fail on a required setting, so it
    # * needs its own stage before logging setup owns the label.
    stage = "configuration"
    try:
        level = cfg.log_level
        stage = "logging setup"
        setup_logging(level=level)
        # * Shape redaction has been active since logger import; register the
        # * exact configured values now. attach() only ships records to Telegram.
        set_text_scrubber(scrub_text)
        _init_sentry()
        log.info("Starting %s bot (Kurigram polling)...", cfg.community_name)
        stage = "credentials"
        if not cfg.mtproto_enabled:
            raise RuntimeError(
                "API_ID/API_HASH are required for the Kurigram client; refusing to boot."
            )
        stage = "keepalive server"
        start_keepalive()
        stage = "polling"
        # * asyncio.run ignores a loop installed with set_event_loop; the
        # * factory must be passed so uvloop actually owns the event loop.
        asyncio.run(_run_polling(), loop_factory=loop_factory())
    except KeyboardInterrupt:
        log.info("Shutdown requested (KeyboardInterrupt).")
    except BaseException as exc:
        _print_fatal(stage, exc)
        raise SystemExit(1) from exc


def _init_sentry() -> None:
    """Initialise Sentry when a DSN is configured and the extra is installed."""
    if not cfg.sentry_dsn or sentry_sdk is None or LoguruIntegration is None:
        return
    try:
        sentry_sdk.init(
            dsn=cfg.sentry_dsn,
            integrations=[LoguruIntegration(event_level=ERROR_LEVEL)],
            traces_sample_rate=0.0,
            send_default_pii=False,
            before_send=scrub_sentry_event,
        )
    except Exception as exc:
        log.warning("Sentry initialisation failed (non-fatal): %s", exc)


__all__ = [
    "_answer_unowned_callback",
    "_error_handler",
    "_init_sentry",
    "_make_asyncio_exc_handler",
    "_on_any_update",
    "_print_fatal",
    "_run_polling",
    "_shutdown_subsystems",
    "init_shared_subsystems",
    "log",
    "loop_factory",
    "main",
    "register_handlers",
]

if __name__ == "__main__":
    main()
