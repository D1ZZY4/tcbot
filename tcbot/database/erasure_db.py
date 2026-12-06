# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Operator entry point for the Telegram account erasure queue."""

from __future__ import annotations

from sqlalchemy import text

from tcbot.database.engine import db_call, fetch_value, run_returning


async def request_erasure(
    user_id: int, reason: str, *, source: str = "operator"
) -> int:
    """Queue one account erasure and return its request id.

    The database function refuses an unknown user, an already erased user,
    and an empty reason, so the caller never has to duplicate those rules.
    *source* is the recorded provenance (``operator`` for a staff command,
    ``sweep`` for the automatic deleted-account recheck).
    """
    # * The function inserts the request and its audit event. Run it through
    # * the write boundary, not the autocommit read connection: a write must
    # * not depend on read_connection staying permissive.
    rows = await db_call(
        lambda: run_returning(
            text(
                "SELECT request_user_erasure(:user_id, :reason, :source) AS request_id"
            ).bindparams(user_id=user_id, reason=reason, source=source)
        )
    )
    value = rows[0]["request_id"] if rows else None
    return int(value) if value is not None else 0


async def has_pending_erasure(user_id: int) -> bool:
    """Return True when the account has an erasure request still pending."""
    statement = text(
        "SELECT EXISTS ("
        " SELECT 1 FROM telegram_user_erasures"
        " WHERE user_id = :user_id AND status = 'pending'"
        ")"
    ).bindparams(user_id=user_id)
    return bool(await db_call(lambda: fetch_value(statement)))
