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

from typing import TYPE_CHECKING

import msgspec
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from tcbot import cfg
from tcbot.database import engine, erasure_db, mtproto, users_roles
from tcbot.database.base import mtproto_state, telegram_users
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


async def _sweep_batch() -> int:
    """Check one batch and queue erasures for the deleted accounts.

    Returns the number of queued erasures. The cursor advances only after
    the batch was processed, and a Telegram failure leaves it untouched so
    the same rows are retried by the next run.
    """
    async with engine.session() as sess:
        cursor = await _read_cursor(sess)
        ids, next_cursor = await _next_batch(sess, cursor)
    if not ids:
        return 0
    try:
        owner_id = await users_roles.get_owner_id()
    except Exception:
        log.exception("Identity sweep skipped: the Owner id could not be read.")
        return 0
    # * The Owner can never be erased; asking about it would only create a
    # * request the sweep then has to retain.
    candidates = [uid for uid in ids if uid != owner_id]
    try:
        deleted = await mtproto.deleted_user_ids(candidates)
    except Exception as exc:
        # * An unknown answer is not a live account. Keep the cursor so the
        # * next run retries these rows instead of skipping them.
        log.warning("Identity sweep lookup failed; retrying next run: %s", exc)
        return 0
    queued = 0
    for user_id in sorted(deleted):
        try:
            await erasure_db.request_erasure(user_id, _REASON, source="sweep")
        except Exception:
            log.exception("Erasure request failed for deleted user=%d", user_id)
            continue
        queued += 1
    async with engine.session() as sess:
        await _write_cursor(sess, next_cursor)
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
