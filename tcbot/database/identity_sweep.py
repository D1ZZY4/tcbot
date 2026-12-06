# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Resumable sweep that queues erasures for deleted Telegram accounts.

Stored identities are reference data kept permanently, so nothing prunes
them by age. This sweep re-checks them against Telegram in bounded batches
and queues the existing erasure flow only for accounts Telegram reports as
deleted, which anonymises the profile and releases its roles and decisions.
The cursor lives in ``mtproto_state`` like the member-harvest cursor, so a
restart resumes instead of rechecking the same rows.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import msgspec
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from tcbot import cfg
from tcbot.database import engine, erasure_db, mtproto, users_roles
from tcbot.database.base import mtproto_state, telegram_users
from tcbot.database.connection_options import advisory_scope
from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import utc_now

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

log = get_logger(__name__)

# * Ids per Telegram lookup. One get_users call covers the batch, so the
# * bound protects the RPC and the per-row erasure writes, not the scan.
SWEEP_BATCH: int = 100

_REASON: str = "the Telegram account was deleted"


def _cursor_id() -> str:
    """Return the durable state key of the sweep cursor."""
    return f"{cfg.mtproto_session}:identity_sweep:cursor"


async def _read_cursor(sess: AsyncSession) -> int:
    """Return the last checked user id (0 starts from the beginning)."""
    raw = await sess.scalar(
        select(mtproto_state.c.value).where(mtproto_state.c.id == _cursor_id())
    )
    if not isinstance(raw, bytes | bytearray):
        return 0
    try:
        payload = msgspec.json.decode(bytes(raw))
    except Exception:
        return 0
    cursor = payload.get("cursor") if isinstance(payload, dict) else None
    return int(cursor) if isinstance(cursor, int) and cursor > 0 else 0


async def _write_cursor(sess: AsyncSession, cursor: int) -> None:
    """Persist the sweep cursor inside the caller's transaction."""
    payload = msgspec.json.encode({"cursor": max(0, cursor)})
    await sess.execute(
        pg_insert(mtproto_state)
        .values(id=_cursor_id(), value=payload, updated_on=int(utc_now().timestamp()))
        .on_conflict_do_update(
            index_elements=["id"],
            set_={"value": payload, "updated_on": int(utc_now().timestamp())},
        )
    )


async def _next_batch(sess: AsyncSession, cursor: int) -> tuple[list[int], int]:
    """Return one batch of live stored ids and the cursor to store.

    Rows already erased are skipped: their identity was anonymised, and
    rechecking them would only queue a retained request forever.
    """
    rows = (
        await sess.execute(
            select(telegram_users.c.user_id)
            .where(
                telegram_users.c.user_id > cursor,
                telegram_users.c.erased_at.is_(None),
            )
            .order_by(telegram_users.c.user_id)
            .limit(SWEEP_BATCH)
        )
    ).scalars()
    ids = [int(uid) for uid in rows]
    if len(ids) < SWEEP_BATCH:
        # * The tail is reached: the next run restarts from the first id.
        return ids, 0
    return ids, ids[-1]


async def _read_batch() -> tuple[list[int], int]:
    """Read the cursor and the next batch inside one transaction."""

    async def _op(sess: AsyncSession) -> tuple[list[int], int]:
        cursor = await _read_cursor(sess)
        return await _next_batch(sess, cursor)

    return await engine.run_transaction(_op)


async def _sweep_batch() -> int:
    """Run one sweep under the cross-instance advisory lock.

    Two processes sharing one job store both fire this schedule, so the
    session lock is taken on a dedicated connection and held across the
    Telegram lookup: only one sweep reads the cursor, checks accounts,
    and queues erasures at a time.
    """
    scope = advisory_scope(cfg.db_schema, "tcbot:identity_sweep")
    async with engine.read_connection() as conn:
        locked = (
            await conn.execute(
                text("SELECT pg_try_advisory_lock(hashtextextended(:scope, 0))"),
                {"scope": scope},
            )
        ).scalar()
        if not locked:
            log.info("Identity sweep skipped: another instance holds the sweep lock.")
            return 0
        try:
            return await _sweep_batch_locked()
        finally:
            try:
                await conn.execute(
                    text("SELECT pg_advisory_unlock(hashtextextended(:scope, 0))"),
                    {"scope": scope},
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning(
                    "Identity sweep lock release failed; connection close releases it."
                )


async def _sweep_batch_locked() -> int:
    """Check one batch and queue erasures for the deleted accounts.

    Returns the number of queued erasures. The cursor advances only after
    the batch was fully processed: a Telegram failure, or any erasure
    request that could not be queued, leaves it untouched so the same rows
    are retried by the next run instead of being skipped until the cursor
    wraps the whole table.
    """
    ids, next_cursor = await _read_batch()
    if not ids:
        # * An exactly-full final batch stored the maximum id as the cursor;
        # * this empty tail read resets it, or a quiet federation would
        # * re-scan the empty tail forever and miss newly stored low ids.
        await engine.run_transaction(lambda sess: _write_cursor(sess, next_cursor))
        return 0
    try:
        owner_id = await users_roles.get_owner_id()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Identity sweep skipped: the Owner id could not be read.")
        return 0
    # * The Owner can never be erased; asking about it would only create a
    # * request the sweep then has to retain.
    candidates = [uid for uid in ids if uid != owner_id]
    try:
        deleted = await mtproto.deleted_user_ids(candidates)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # * An unknown answer is not a live account. Keep the cursor so the
        # * next run retries these rows instead of skipping them.
        log.warning("Identity sweep lookup failed; retrying next run: %s", exc)
        return 0
    queued = 0
    for user_id in sorted(deleted):
        try:
            await erasure_db.request_erasure(user_id, _REASON, source="sweep")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Erasure request failed for deleted user=%d", user_id)
            continue
        queued += 1
    if queued == len(deleted):
        await engine.run_transaction(lambda sess: _write_cursor(sess, next_cursor))
    else:
        log.warning(
            "Identity sweep kept its cursor: %d of %d erasure requests failed; "
            "the batch is rechecked next run.",
            len(deleted) - queued,
            len(deleted),
        )
    log.info(
        "Identity sweep checked %d stored account(s): %d deleted, %d queued.",
        len(ids),
        len(deleted),
        queued,
    )
    return queued


async def recheck_deleted_accounts() -> int:
    """Entry point for the scheduled job; returns the queued erasure count."""
    return await _sweep_batch()
