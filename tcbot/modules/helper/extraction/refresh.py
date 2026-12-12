# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Live identity verification and background refresh."""

from __future__ import annotations

import asyncio
import weakref
from datetime import datetime
from typing import TYPE_CHECKING

from pyrogram import Client

from tcbot import database as db
from tcbot.database.cache import user_mention_cache
from tcbot.database.engine import try_db_call
from tcbot.modules.helper.extraction.resolve import GET_CHAT_TIMEOUT
from tcbot.utils.logger import get_logger
from tcbot.utils.tasks import TaskTracker
from tcbot.utils.time_and_date import to_utc, utc_now

if TYPE_CHECKING:
    from collections.abc import Mapping


log = get_logger(__name__)

# * Overall deadline for the per-group get_chat_member sweep in
# * _fetch_live_identity: bounds latency on large federations.
_RESOLVE_SWEEP_TIMEOUT = 15.0
# * Process-wide bound for identity probes (get_users plus sweep members).
# * Matches the fan_out Telegram cap. One gate for the whole process, not
# * one per sweep: 20 background refreshes or several inline detail views
# * must not multiply the ceiling into hundreds of concurrent RPCs. Probes
# * never touch the Telegram circuit breaker: a timeout here is only an
# * identity miss, not congestion evidence. The shared MTProto
# * resolve_user call stays outside the gate: it is one sequential call
# * per sweep on a separate session path.
_RESOLVE_SWEEP_CONCURRENCY = 10

# * One probe gate per event loop, following greeting._join_gate: a
# * semaphore is bound to the loop that first waits on it.
_probe_gates: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()


def _probe_gate() -> asyncio.Semaphore:
    """Return the process-wide identity-probe gate for this event loop."""
    loop = asyncio.get_running_loop()
    gate = _probe_gates.get(loop)
    if gate is None:
        gate = asyncio.Semaphore(_RESOLVE_SWEEP_CONCURRENCY)
        _probe_gates[loop] = gate
    return gate


# * Maximum age of a cached identity before detail views re-verify it
# * live. Harvest writes on every observed message keep active users far
# * below this; it only bites for silent users (banned, lurkers).
_SYNC_MAX_AGE_S = 7 * 24 * 3600

# * Owner of the in-flight background identity refreshes.
identity_refresh_tasks = TaskTracker("identity refresh")

# * A refresh is a display hint, not a moderation gate. Bound the fan-out so a
# * burst of detail views cannot saturate Telegram and the database pool.
_IDENTITY_REFRESH_MAX_CONCURRENT: int = 20
_IDENTITY_REFRESH_DROP_REPORT_EVERY: int = 100
_identity_refresh_drops: int = 0
# * Repeated views of one profile share a single in-flight refresh.
_identity_refresh_inflight: set[int] = set()


async def _fetch_live_identity(
    bot: Client, target_id: int
) -> tuple[str, str | None, str | None] | None:
    """Fetch a fresh (first_name, username, last_name) triple from Telegram.

    Tries one bounded MTProto ``get_users`` call, then one shared MTProto
    lookup, then walks the connected groups with ``get_chat_member``
    (which returns full ``User`` objects even for kicked users). Every
    Bot API probe runs behind the process-wide probe gate
    (``_probe_gate``), and the first hit in group order wins; every probe
    returns the same Telegram user triple, so parallelism only changes
    latency, not the result. Returns ``None`` when nothing resolves.
    The sweep is bounded by ``_RESOLVE_SWEEP_TIMEOUT``.

    Honest limitation: enumeration exists (``get_chat_members`` feeds the
    harvest), but resolving one unknown user still walks the joined groups
    per ID after the direct lookups miss; a user who appears in no joined
    group and is unknown to the MTProto lookup stays unresolved.
    """
    fname: str = ""
    uname: str | None = None
    lname: str | None = None
    # * users.getUsers is the authoritative MTProto lookup: unlike the Bot API
    # * getChat it still returns a full User for a restricted or silent account.
    # * Kurigram exposes it to bot sessions as get_users.
    try:
        async with _probe_gate():
            user = await asyncio.wait_for(
                bot.get_users(target_id), timeout=GET_CHAT_TIMEOUT
            )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("get_users(%s) failed: %s", target_id, exc)
        user = None
    if user is not None:
        fname = getattr(user, "first_name", "") or ""
        uname = getattr(user, "username", None)
        lname = getattr(user, "last_name", None)

    if not fname:
        # * MTProto fallback before the group sweep: one peer lookup instead
        # * of up to N group probes. Silent None when unconfigured, so the
        # * sweep below runs exactly as before.
        mt_hit = await db.mtproto.resolve_user(target_id)
        if mt_hit is not None:
            return mt_hit

    if not fname:
        groups = await db.groups_db.active_groups()

        async def _probe(
            grp: Mapping[str, object],
        ) -> tuple[str, str | None, str | None] | BaseException | None:
            raw_id = grp.get("chat_id")
            if not isinstance(raw_id, int) or not raw_id:
                return None
            chat_id: int = raw_id
            try:
                async with _probe_gate():
                    member = await asyncio.wait_for(
                        bot.get_chat_member(chat_id, target_id),
                        timeout=GET_CHAT_TIMEOUT,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug(
                    "get_chat_member(%s, %s) failed: %s",
                    chat_id,
                    target_id,
                    exc,
                )
                return None
            user = getattr(member, "user", None)
            if user is None:
                return None
            if user.is_bot or not user.first_name:
                return None
            return user.first_name, user.username, user.last_name

        try:
            async with asyncio.timeout(_RESOLVE_SWEEP_TIMEOUT):
                # * Chunked gather bounds pending coroutines per sweep, and
                # * the process-wide probe gate bounds the RPCs themselves
                # * across concurrent sweeps. First hit in group order
                # * wins; every probe returns the same user triple, so an
                # * early exit preserves the result while skipping the
                # * remaining chunks.
                for start in range(0, len(groups), _RESOLVE_SWEEP_CONCURRENCY):
                    chunk = groups[start : start + _RESOLVE_SWEEP_CONCURRENCY]
                    results = await asyncio.gather(
                        *(_probe(grp) for grp in chunk),
                        return_exceptions=True,
                    )
                    for result in results:
                        if isinstance(result, asyncio.CancelledError):
                            raise result
                        if not isinstance(result, BaseException) and result is not None:
                            return result
        except TimeoutError:
            log.debug(
                "get_chat_member sweep timed out for target=%d after %ds",
                target_id,
                _RESOLVE_SWEEP_TIMEOUT,
            )
            return None

    if not fname:
        return None
    return fname, uname, lname


async def sync_user_identity(
    bot: Client,
    target_id: int,
    *,
    max_age_seconds: float = _SYNC_MAX_AGE_S,
    background: bool = False,
) -> tuple[str, str | None, str | None]:
    """Verify the cached identity against live Telegram and ctx on mismatch.

    The full sync protocol for explicit detail views (``/check`` profile,
    ``/tcstats`` user card):

    1. Read the cached document (fast path, one indexed read).
    2. Return it untouched when complete (first name + username) and
       fresher than ``max_age_seconds``.
    3. Otherwise fetch live via :func:`_fetch_live_identity`.
    4. If live is unreachable, return the cached values (stale beats absent).
    5. Persist the live triple (bumping ``updated_at`` even when equal,
       so the next view skips re-verification for another full window)
       and return it.

    A live ``None`` means "absent on Telegram" (definitive for ``User``
    objects), so missing fields clear stale values via explicit ``""``.
    Callers holding only partial data must keep using ``upsert_user`` with
    ``None`` (unknown, preserve).

    With *background*, the cache read and the persist write go through
    the best-effort database lane: a saturated lane drops the refresh
    quietly (the next view retries) instead of queueing against
    interactive handlers. Inline detail-view callers keep the normal
    admission path.
    """
    if background:
        acquired, cached = await try_db_call(lambda: db.users_cache.get_user(target_id))
        if not acquired:
            return "", None, None
    else:
        cached = await db.users_cache.get_user(target_id)
    if cached and cached.get("erased_at") is not None:
        # * Erasure is permanent. A detail view must not fetch the account's
        # * live name and mirror it back into the mention cache: the database
        # * guard would refuse the write, but the cache would still show it.
        user_mention_cache.invalidate(target_id)
        return "", None, None
    if cached:
        have: tuple[str, str | None, str | None] = (
            cached.get("first_name") or "",
            (cached.get("username") or None),
            (cached.get("last_name") or None),
        )
    else:
        have = ("", None, None)

    if have[0] and not db.users_cache.is_placeholder_name(have[0]) and have[1]:
        age: float | None = None
        try:
            updated_at = cached.get("updated_at") if cached else None
            if updated_at is not None:
                age = (utc_now() - to_utc(updated_at)).total_seconds()
        except Exception as exc:
            log.debug("sync age check failed for %d: %s", target_id, exc)
        if age is not None and age <= max_age_seconds:
            return have

    # * An erasure or profile write during the live lookup invalidates the
    # * cache revision. Publishing after that would restore a value the
    # * invalidation deliberately removed.
    revision = user_mention_cache.revision()
    live = await _fetch_live_identity(bot, target_id)
    if live is None:
        if have[0] and not db.users_cache.is_placeholder_name(have[0]):
            return have
        if user_mention_cache.revision() == revision:
            db.users_cache.remember_identity(target_id, None, None, None)
        return str(target_id), None, None

    fname, uname, lname = live
    refused = False
    try:
        if background:
            acquired, written = await try_db_call(
                lambda: db.users_cache.upsert_user(
                    target_id,
                    uname if uname is not None else "",
                    fname,
                    lname if lname is not None else "",
                )
            )
            # * A lane drop counts as refused here: nothing persisted, so
            # * the caller keeps the cached values and publishes nothing.
            refused = acquired is False or not written
        else:
            refused = not await db.users_cache.upsert_user(
                target_id,
                uname if uname is not None else "",
                fname,
                lname if lname is not None else "",
            )
    except Exception as exc:
        log.debug("users_cache upsert after sync failed for %d: %s", target_id, exc)
    if not refused and user_mention_cache.revision() == revision:
        db.users_cache.remember_identity(target_id, fname, uname, lname)
    if refused:
        # * The database stayed erased; never display or cache the live name.
        return have
    return fname, uname, lname


def identity_needs_refresh(doc: Mapping[str, object] | None) -> bool:
    """Return True when a cached doc should be re-verified in background.

    Missing docs, sparse docs (no username), and complete docs older than
    ``_SYNC_MAX_AGE_S`` all need a refresh; fresh complete docs do not.
    Pure predicate over an already-fetched document: never touches I/O.
    """
    if not doc:
        return True
    fname = str(doc.get("first_name") or "")
    uname = doc.get("username") or None
    # * A stored numeric placeholder is not a verified name: the next view
    # * must refresh it even when the row is fresh and carries a username.
    if not (fname and uname) or db.users_cache.is_placeholder_name(fname):
        return True
    try:
        updated_at = doc.get("updated_at")
        if not isinstance(updated_at, datetime):
            return True
        age = (utc_now() - to_utc(updated_at)).total_seconds()
    except Exception as exc:
        log.debug("identity age check failed: %s", exc)
        return True
    return age > _SYNC_MAX_AGE_S


async def resolve_live_identity(
    bot: Client, target_id: int
) -> tuple[str, str | None] | None:
    """Return the live ``(first_name, username)`` of a target, or ``None``.

    One bounded resolution for surfaces that must name a user they did not
    receive a profile for, such as a federation ban filed against a numeric
    ID. It reuses the same lookup chain as :func:`sync_user_identity`
    (``get_users``, then the shared MTProto lookup, then the connected-group
    sweep) but does not touch the profile cache: the caller decides whether
    the resolved name is worth storing.
    """
    live = await _fetch_live_identity(bot, target_id)
    if live is None:
        return None
    fname, username, _last_name = live
    return fname, username


async def _refresh_identity(bot: Client, target_id: int) -> None:
    """Run :func:`sync_user_identity` and swallow failures at debug level."""
    try:
        await sync_user_identity(bot, target_id, background=True)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("background identity refresh failed for %d: %s", target_id, exc)


async def _tracked_refresh(bot: Client, target_id: int) -> None:
    """Run one refresh and release the target's single-flight slot."""
    try:
        await _refresh_identity(bot, target_id)
    finally:
        _identity_refresh_inflight.discard(target_id)


def launch_identity_refresh(bot: Client, target_id: int) -> None:
    """Fire-and-forget identity sync for detail views (zero added latency).

    The view renders instantly from cache; this refreshes the stored
    identity in the background so the *next* view is current. Callers
    holding the document should gate with :func:`identity_needs_refresh`
    so fresh profiles cost nothing. One refresh per target is in flight at
    a time, and the total is capped so a burst of detail views cannot turn
    into unbounded Telegram and database work.
    """
    global _identity_refresh_drops
    if target_id in _identity_refresh_inflight:
        return
    if identity_refresh_tasks.pending >= _IDENTITY_REFRESH_MAX_CONCURRENT:
        _identity_refresh_drops += 1
        if _identity_refresh_drops % _IDENTITY_REFRESH_DROP_REPORT_EVERY == 0:
            log.warning(
                "Identity refresh saturated (%d in flight): %d refreshes "
                "dropped since startup.",
                _IDENTITY_REFRESH_MAX_CONCURRENT,
                _identity_refresh_drops,
            )
        return
    _identity_refresh_inflight.add(target_id)
    if not identity_refresh_tasks.spawn(_tracked_refresh(bot, target_id)):
        _identity_refresh_inflight.discard(target_id)
