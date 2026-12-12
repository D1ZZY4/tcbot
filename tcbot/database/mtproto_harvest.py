# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Resumable MTProto member harvest into the identity cache."""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass

import msgspec
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

import tcbot.database.mtproto as _mtproto
from tcbot import cfg
from tcbot.database.base import mtproto_state
from tcbot.database.engine import db_call, fetch_one, run
from tcbot.utils.dispatch import gather_bounded
from tcbot.utils.errors.exceptions import flood_wait_delay
from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import monotonic, utc_now

log = get_logger(__name__)

# * Wall-clock cap for one harvest_group_members scan: the loop is up to
# * ``limit`` sequential DB writes on the event loop, so an unbounded scan
# * of a mega-group would stall moderation traffic behind a backfill.
_HARVEST_BUDGET_S: float = 25.0


@dataclass(frozen=True)
class HarvestResult:
    """Outcome of one resumable member-harvest slice."""

    harvested: int
    scanned: int
    complete: bool
    next_offset: int


def _harvest_state_id(chat_id: int) -> str:
    """Return the durable state key of one group's harvest cursor."""
    return f"{cfg.mtproto_session}:harvest:{chat_id}"


async def _load_harvest_offset(chat_id: int) -> int:
    """Return the member position where the last slice stopped.

    The cursor read is a normal database call, so it runs through the
    shared circuit and call budget like every other read: a stalled
    database must fail this slice quickly instead of holding the harvest
    for the driver's socket timeout.
    """
    try:
        row = await db_call(
            lambda: fetch_one(
                select(mtproto_state.c.value).where(
                    mtproto_state.c.id == _harvest_state_id(chat_id)
                )
            )
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("Member harvest state read failed for %d: %s", chat_id, exc)
        return 0
    raw = row.get("value") if row else None
    if not isinstance(raw, bytes | bytearray):
        return 0
    try:
        payload = msgspec.json.decode(bytes(raw))
    except Exception:
        return 0
    if not isinstance(payload, dict) or payload.get("complete") is True:
        return 0
    offset = payload.get("offset")
    return int(offset) if isinstance(offset, int) and offset > 0 else 0


async def _save_harvest_state(chat_id: int, offset: int, *, complete: bool) -> None:
    """Persist the harvest cursor; a failed write only loses resume progress."""
    payload = msgspec.json.encode({"offset": max(0, offset), "complete": complete})
    try:
        await db_call(
            lambda: run(
                pg_insert(mtproto_state)
                .values(
                    id=_harvest_state_id(chat_id),
                    value=payload,
                    updated_on=int(utc_now().timestamp()),
                )
                .on_conflict_do_update(
                    index_elements=["id"],
                    set_={
                        "value": payload,
                        "updated_on": int(utc_now().timestamp()),
                    },
                )
            )
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("Member harvest state write failed for %d: %s", chat_id, exc)


async def harvest_group_members_result(
    chat_id: int, *, limit: int = 1000
) -> HarvestResult:
    """Cache a resumable slice of *chat_id*'s members.

    The scan resumes at the offset the previous slice stored, so a group
    larger than one time budget is covered by successive runs instead of
    always restarting at the first member. A slice that reaches the end of
    the member list resets the cursor; a slice that stops on the budget or
    a flood wait keeps it for the next run.
    """
    from tcbot.database import users_cache  # noqa: PLC0415 (avoid import cycle)

    c = _mtproto._client
    if _mtproto._auth_dead:
        raise RuntimeError("MTProto session invalidated; refusing to harvest.")
    if c is None or not c.is_connected:
        raise RuntimeError("MTProto client is not connected.")
    offset = await _load_harvest_offset(chat_id)
    requested_limit = offset + limit
    if offset:
        log.info("Member harvest for %d resumes at position %d.", chat_id, offset)
    deadline = monotonic() + _HARVEST_BUDGET_S
    _HARVEST_BATCH: int = 50
    pending: list = []
    count = 0
    position = 0
    scanned = 0

    async def _flush() -> None:
        nonlocal count
        if not pending:
            return
        batch = list(pending)
        try:
            results = await gather_bounded(batch)
        finally:
            for coro in batch:
                if inspect.getcoroutinestate(coro) == inspect.CORO_CREATED:
                    coro.close()
            pending.clear()
        for result in results:
            if isinstance(result, BaseException):
                log.debug("Member harvest write failed: %s", result)
            else:
                count += 1

    async def _harvest_member(
        group_id: int,
        user_id: int,
        username: str | None,
        first_name: str,
        last_name: str | None,
    ) -> bool:
        """Write the identity and its group membership in one batch item."""
        harvested = await users_cache.harvest_user_identity(
            user_id, username, first_name, last_name, background=True
        )
        try:
            await users_cache.touch_chat_member(group_id, user_id)
        except Exception as exc:
            log.debug("Membership harvest write failed for %d: %s", user_id, exc)
        return harvested

    try:
        async for member in c.get_chat_members(chat_id, limit=requested_limit):
            position += 1
            if position <= offset:
                continue
            if monotonic() >= deadline:
                await _flush()
                await _save_harvest_state(chat_id, position - 1, complete=False)
                log.warning(
                    "Member harvest stopped on timeslice in %d at position %d "
                    "(%ds budget); the next run resumes there.",
                    chat_id,
                    position - 1,
                    int(_HARVEST_BUDGET_S),
                )
                return HarvestResult(
                    count, scanned, complete=False, next_offset=position - 1
                )
            user = getattr(member, "user", None)
            fname = getattr(user, "first_name", None) if user is not None else None
            if user is None or getattr(user, "is_bot", False) or not fname:
                continue
            scanned += 1
            pending.append(
                _harvest_member(
                    chat_id,
                    user.id,
                    getattr(user, "username", None),
                    fname,
                    getattr(user, "last_name", None),
                )
            )
            if len(pending) >= _HARVEST_BATCH:
                await _flush()
                await _save_harvest_state(chat_id, position, complete=False)
        await _flush()
        # * A full requested slice may have more members behind it. Only a
        # * short slice proves the end of the list.
        if position < requested_limit:
            await _save_harvest_state(chat_id, 0, complete=True)
            return HarvestResult(count, scanned, complete=True, next_offset=0)
        await _save_harvest_state(chat_id, position, complete=False)
        return HarvestResult(count, scanned, complete=False, next_offset=position)
    except Exception as exc:
        if flood_wait_delay(exc) is not None:
            log.warning("Member harvest stopped early in %d: %s", chat_id, exc)
            try:
                await _flush()
            except asyncio.CancelledError:
                raise
            except Exception as flush_exc:
                log.debug("Member harvest partial flush failed: %s", flush_exc)
            await _save_harvest_state(chat_id, position, complete=False)
            return HarvestResult(count, scanned, complete=False, next_offset=position)
        await _save_harvest_state(chat_id, position, complete=False)
        await _mtproto._park_on_auth_failure(exc)
        raise
    finally:
        for coro in pending:
            if inspect.getcoroutinestate(coro) == inspect.CORO_CREATED:
                coro.close()


async def harvest_group_members(chat_id: int, *, limit: int = 1000) -> int:
    """Cache one member-harvest slice and return the identities harvested."""
    result = await harvest_group_members_result(chat_id, limit=limit)
    return result.harvested
