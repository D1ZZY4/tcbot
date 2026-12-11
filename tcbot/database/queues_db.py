# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Promotion request queue - manages promotion request queue for staff applications."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError

from tcbot import cfg
from tcbot.database import users_roles
from tcbot.database.base import promotion_requests
from tcbot.database.documents import PromotionRequestDoc, RequestStatus
from tcbot.database.engine import (
    constraint_name,
    db_call,
    fetch_all,
    fetch_count,
    fetch_one,
    run,
    run_transaction,
)
from tcbot.database.ownership_guards import lock_owner_transfer, owner_holds
from tcbot.database.types import UserId, make_short_id
from tcbot.database.users_cache import ensure_users
from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import utc_now

if TYPE_CHECKING:
    from datetime import datetime

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

log = get_logger(__name__)

# ──────────────────────────── Table ─────────────────────────────── #
# * The queue rows carry a surrogate id plus the request id as the natural
# * key, so a record holds every column and the row still has an identity.
_REQUEST_COLUMNS = [
    promotion_requests.c.request_id,
    promotion_requests.c.target_user_id,
    promotion_requests.c.requested_role_key,
    promotion_requests.c.requested_by_user_id,
    promotion_requests.c.status,
    promotion_requests.c.requested_at,
    promotion_requests.c.expires_at,
    promotion_requests.c.resolved_at,
    promotion_requests.c.resolved_by_user_id,
    promotion_requests.c.decision_note,
    promotion_requests.c.metadata,
]

# * Names of the two unique constraints that can reject an insert.
_CONSTRAINT_REQUEST_ID: str = "uq_promotion_requests_request_id"
_CONSTRAINT_PENDING: str = "uq_promotion_requests_pending_target"

# * Maximum number of rows the pending list returns. The list renders
# * one line per request, so an unbounded backlog would produce a
# * message the Telegram API refuses to send. The caller compares the
# * returned length with the real total and tells the operator that the
# * list is truncated.
_PENDING_PAGE_SIZE: int = 200

# * The role a request asks for when the caller does not name one.
_DEFAULT_REQUESTED_ROLE: str = "admin"

# ──────────────────────────── Errors ────────────────────────────── #
# * The driver reports every unique-constraint rejection as one error
# * type, so the two rejections the queue can hit are told apart by the
# * violated constraint name instead of by the error class.


class DuplicateKeyError(IntegrityError):
    """A unique-constraint rejection.

    Stands in for the driver error of the same name: it keeps the failed
    statement and the driver exception, so the violated constraint stays
    readable through ``constraint_name``.
    """


class AlreadyPendingError(DuplicateKeyError):
    """Target already has a pending promotion request.

    Subclasses DuplicateKeyError so callers checking for DuplicateKeyError
    keep working without changes.
    """


# ──────────────────────────── Mutations ─────────────────────────── #
# * Functions that create or modify promotion request records
# * Manages the queue's state for pending and resolved requests


def _is_pending_violation(exc: IntegrityError) -> bool:
    """Return True when exc came from the one-pending-per-user partial index.

    The partial unique index on target_user_id covers the pending rows only,
    while the random request id carries its own unique constraint, so the
    constraint name tells the two rejections apart.
    """
    return constraint_name(exc) == _CONSTRAINT_PENDING


def _is_request_id_violation(exc: IntegrityError) -> bool:
    """Return True when exc came from the unique request id constraint."""
    return constraint_name(exc) == _CONSTRAINT_REQUEST_ID


def _rebuild(exc: IntegrityError, kind: type[DuplicateKeyError]) -> DuplicateKeyError:
    """Rebuild a driver rejection as one of the queue's own error classes.

    The failed statement, the bound parameters, and the driver exception
    are carried over, so the violated constraint stays readable through
    ``constraint_name``.
    """
    return kind(exc.statement, exc.params, exc.orig or exc)


def _pending_in_force() -> ColumnElement[bool]:
    """Return the condition that a pending request has not expired.

    The database lifecycle trigger compares ``expires_at`` with the server
    clock. Reading it with the application clock could select a row the
    trigger then refuses to update, so the predicate uses the same clock.
    """
    return (promotion_requests.c.expires_at.is_(None)) | (
        promotion_requests.c.expires_at > func.now()
    )


def _compose(row: dict[str, Any]) -> PromotionRequestDoc:
    """Return the request document of one queue row."""
    metadata = row.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}
    return PromotionRequestDoc(
        request_id=cast("str", row["request_id"]),
        target_user_id=cast("UserId", int(row["target_user_id"])),
        username=cast("str | None", metadata.get("username")),
        first_name=cast("str", metadata.get("first_name") or ""),
        requested_role_key=cast("str", row["requested_role_key"]),
        requested_by_user_id=cast("UserId", int(row["requested_by_user_id"])),
        status=cast("RequestStatus", str(row["status"])),
        requested_at=cast("datetime", row["requested_at"]),
        expires_at=cast("datetime | None", row.get("expires_at")),
        resolved_at=cast("datetime | None", row.get("resolved_at")),
        resolved_by_user_id=cast("UserId | None", row.get("resolved_by_user_id")),
        decision_note=cast("str | None", row.get("decision_note")),
    )


async def enqueue(
    user_id: int,
    username: str | None,
    first_name: str,
    promoted_by: int,
    *,
    role_key: str = _DEFAULT_REQUESTED_ROLE,
) -> str:
    """Add a new promotion request to the queue.

    Retries once with a fresh ID only for genuine request_id collisions
    (mirrors ``bans_db.create_ban``). A partial-unique pending rejection
    raises AlreadyPendingError at once without burning the retry.
    """
    now = utc_now()
    expires_at = (
        now + timedelta(days=cfg.promotion_request_ttl_days)
        if cfg.promotion_request_ttl_days > 0
        else None
    )

    async def _insert(request_id: str) -> None:
        async def _work(sess: AsyncSession) -> None:
            # * Both accounts are foreign keys of the request. The member
            # * cache may not have seen either one yet, so the identity rows
            # * are created with the request in one transaction.
            await ensure_users(sess, user_id, promoted_by)
            await sess.execute(
                pg_insert(promotion_requests).values(
                    request_id=request_id,
                    target_user_id=user_id,
                    requested_role_key=role_key,
                    requested_by_user_id=promoted_by,
                    status="pending",
                    requested_at=now,
                    expires_at=expires_at,
                    resolved_at=None,
                    resolved_by_user_id=None,
                    metadata={"username": username, "first_name": first_name},
                )
            )

        await run_transaction(_work)

    # * A stale pending row still occupies the one-pending-per-target index.
    # * Expire it before the insert so a new request is not blocked by a
    # * request nobody decided within the TTL.
    await expire_stale_requests()
    request_id = make_short_id()
    try:
        await _insert(request_id)
    except IntegrityError as exc:
        if _is_pending_violation(exc):
            raise _rebuild(exc, AlreadyPendingError) from exc
        if not _is_request_id_violation(exc):
            # * Only the random request id may collide. Any other
            # * integrity error is a real defect and must not be
            # * swallowed here.
            raise
        # * A 10-char random id collision is vanishingly rare but
        # * possible under concurrent requests: retry once with a fresh
        # * id instead of failing the promotion request.
        log.warning("Promotion request id %s collided; retrying", request_id)
        request_id = make_short_id()
        try:
            await _insert(request_id)
        except IntegrityError as retry_exc:
            if _is_pending_violation(retry_exc):
                raise _rebuild(retry_exc, AlreadyPendingError) from retry_exc
            if _is_request_id_violation(retry_exc):
                raise _rebuild(retry_exc, DuplicateKeyError) from retry_exc
            raise
    return request_id


# ───────────────────────────── Queries ──────────────────────────── #
# * Functions to retrieve promotion request data from the database
# * Includes lookups by ID, user, and counts of pending requests


async def expire_stale_requests() -> int:
    """Mark pending requests whose TTL has passed as expired.

    The status change frees the one-pending-per-target index and makes the
    old card visibly terminal. The request history stays readable; the
    decision note records that the queue expired it.
    """
    return await db_call(
        lambda: run(
            promotion_requests.update()
            .where(
                promotion_requests.c.status == "pending",
                promotion_requests.c.expires_at.isnot(None),
                promotion_requests.c.expires_at <= func.now(),
            )
            .values(
                status="expired",
                resolved_at=func.now(),
                decision_note="Expired without a decision",
            )
        )
    )


async def get_request_by_id(request_id: str) -> PromotionRequestDoc | None:
    """Get a promotion request by its unique request ID."""
    row = await db_call(
        lambda: fetch_one(
            select(*_REQUEST_COLUMNS).where(
                promotion_requests.c.request_id == request_id
            )
        )
    )
    return _compose(row) if row else None


async def get_request(user_id: int) -> PromotionRequestDoc | None:
    """Get the pending request for a specific user."""
    row = await db_call(
        lambda: fetch_one(
            select(*_REQUEST_COLUMNS).where(
                promotion_requests.c.target_user_id == user_id,
                promotion_requests.c.status == "pending",
                _pending_in_force(),
            )
        )
    )
    return _compose(row) if row else None


async def all_pending() -> list[PromotionRequestDoc]:
    """Get the currently pending promotion requests, oldest first.

    The list is capped at :data:`_PENDING_PAGE_SIZE` rows so the reply
    stays within the message size the Telegram API accepts. The caller
    compares the returned length with :func:`pending_count` and tells the
    operator that the list is truncated.
    """
    rows = await db_call(
        lambda: fetch_all(
            # * _compose reads the full document shape, so the list uses the
            # * same projection as the single-row readers instead of a second
            # * column list that can drift behind it.
            select(*_REQUEST_COLUMNS)
            .where(
                promotion_requests.c.status == "pending",
                _pending_in_force(),
            )
            .order_by(promotion_requests.c.requested_at.asc())
            .limit(_PENDING_PAGE_SIZE)
        )
    )
    return [_compose(row) for row in rows]


# * Total pending count for list headers. Kept byte-identical to
# * all_pending's status filter so "shown vs total" arithmetic in the
# * promote-list header stays meaningful.
async def pending_count() -> int:
    """Count all currently pending promotion requests."""
    return await db_call(
        lambda: fetch_count(
            select(func.count())
            .select_from(promotion_requests)
            .where(
                promotion_requests.c.status == "pending",
                _pending_in_force(),
            )
        )
    )


async def cancel_pending_for_user(user_id: int, resolved_by: int) -> int:
    """Cancel the pending promotion request of *user_id*; return rows closed.

    An ownership transfer makes a queued promotion moot: the new owner
    already holds the Owner role, and approving the stale request would
    overwrite that role. The request is closed as ``cancelled`` so the
    history keeps the submission without leaving a card that can still be
    approved.
    """
    return await db_call(
        lambda: run(
            promotion_requests.update()
            .where(
                promotion_requests.c.target_user_id == user_id,
                promotion_requests.c.status == "pending",
            )
            .values(
                status="cancelled",
                resolved_at=func.now(),
                resolved_by_user_id=resolved_by,
            )
        )
    )


async def resolve_and_reject(request_id: str, resolved_by: int) -> bool:
    """Claim a pending request as rejected under the ownership lock.

    Mirror of :func:`resolve_and_grant_admin` for the reject side: the
    ownership re-check happens inside the same transaction that claims
    the request, so a reviewer demoted by a transfer that lands after
    the callback pre-check cannot terminally reject the request. The
    caller disambiguates a ``False`` result (lost ownership keeps the
    request pending; an already-resolved request does not) by re-reading
    the row, exactly as the approve path does.
    """

    async def _work(sess: AsyncSession) -> bool:
        await lock_owner_transfer(sess)
        if not await owner_holds(sess, resolved_by):
            return False
        result = cast(
            "CursorResult[Any]",
            await sess.execute(
                promotion_requests.update()
                .where(
                    promotion_requests.c.request_id == request_id,
                    promotion_requests.c.status == "pending",
                    _pending_in_force(),
                )
                .values(
                    status="rejected",
                    resolved_at=func.now(),
                    resolved_by_user_id=resolved_by,
                )
            ),
        )
        return result.rowcount == 1

    return await run_transaction(_work)


async def resolve(request_id: str, status: RequestStatus, resolved_by: int) -> bool:
    """Mark a pending promotion request as resolved.

    The ``pending`` filter makes the claim atomic: concurrent decisions on
    the same request resolve exactly once, and late taps get ``False``.
    Production decisions go through :func:`resolve_and_grant_admin` and
    :func:`resolve_and_reject`, which re-check ownership under the
    transfer lock; this primitive remains for tests and seeding.
    """
    # ! Only terminal states may be stored: an arbitrary string here would
    # ! break the pending filters every other helper relies on.
    if status not in ("approved", "rejected"):
        raise ValueError(f"Refusing to resolve promotion request to {status!r}")
    affected = await db_call(
        lambda: run(
            promotion_requests.update()
            .where(
                promotion_requests.c.request_id == request_id,
                promotion_requests.c.status == "pending",
                _pending_in_force(),
            )
            .values(
                status=status,
                resolved_at=func.now(),
                resolved_by_user_id=resolved_by,
            )
        )
    )
    return affected > 0


async def resolve_and_grant_admin(
    request_id: str,
    target_id: int,
    resolved_by: int,
    *,
    expected_role: str | None = None,
    expect_no_role: bool = False,
) -> bool:
    """Claim a pending request and grant Admin in one transaction.

    The approval used to commit the terminal claim first and grant the role
    in a second transaction. A failed grant left an approved request with no
    role and no way to retry it. Both writes now share a transaction, so a
    failed grant rolls the claim back and a concurrent decision still wins
    exactly once.
    """

    async def _work(sess: AsyncSession) -> bool:
        # * The Owner check at the callback entry can go stale across the
        # * awaits before this transaction. Re-check it under the same
        # * advisory lock the ownership transfer takes, so an account that
        # * lost ownership meanwhile cannot still grant the Admin tier.
        await lock_owner_transfer(sess)
        if not await owner_holds(sess, resolved_by):
            return False
        result = cast(
            "CursorResult[Any]",
            await sess.execute(
                promotion_requests.update()
                .where(
                    promotion_requests.c.request_id == request_id,
                    promotion_requests.c.status == "pending",
                    _pending_in_force(),
                )
                .values(
                    status="approved",
                    resolved_at=func.now(),
                    resolved_by_user_id=resolved_by,
                )
            ),
        )
        if result.rowcount != 1:
            return False
        await users_roles.assign_admin_in_session(
            sess,
            target_id,
            resolved_by,
            expected_role=expected_role,
            expect_no_role=expect_no_role,
        )
        return True

    granted = await run_transaction(_work)
    if granted:
        users_roles.invalidate_role_cache(target_id)
    return granted
