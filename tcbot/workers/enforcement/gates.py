# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Pre-claim delivery gates and corrective-queue helpers.

The pure refusal checks and the corrective lift/re-apply queueing live
here so the delivery core can state its claim loop without carrying the
gate matrix. The inline gate sequence in ``_process_run`` (owner, rank,
demote, warn replay, fresh re-read) stays in the core, where its shared
mutable claim state lives.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from tcbot import database as db
from tcbot import telegram_actions
from tcbot.database import moderation_delivery, moderation_delivery_report
from tcbot.database.types import as_int
from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import to_utc

if TYPE_CHECKING:
    from collections.abc import Sequence

# * Logger name kept at the pre-split path so log filters and test capture
# * keyed on the worker module keep matching after the package split.
log = get_logger("tcbot.workers.enforcement")


def _delivery_refusal(
    action: dict[str, object], operation: str
) -> tuple[str, bool] | None:
    """Return the reason and expected flag when a run must not deliver."""
    action_status = str(action.get("action_status") or "")
    action_type = str(action.get("action_type") or "")
    supported = (
        (
            operation == "apply"
            and action_status == "active"
            and action_type in ("ban", "mute")
        )
        or (
            operation == "revoke"
            and action_status in ("expired", "revoked")
            and action_type in ("ban", "mute")
        )
        or (
            operation == "reconcile"
            and action_status in ("completed", "failed")
            and action_type == "kick"
        )
    )
    if not supported:
        return (
            f"unsupported {operation!r} run for "
            f"{action_type!r} action in {action_status!r} state",
            False,
        )
    if operation == "revoke" and bool(action.get("newer_active")):
        return (
            "a newer active decision of the same type supersedes this revoke",
            True,
        )
    if (
        operation == "apply"
        and action_type == "mute"
        and bool(action.get("active_ban"))
    ):
        # * A queued mute applied after a ban would replace the ban's complete
        # * ChatBannedRights with a mute. The ban wins.
        return ("an active federation ban supersedes this mute apply", True)
    if (
        operation == "revoke"
        and action_type == "mute"
        and bool(action.get("active_ban"))
    ):
        # * channels.editBanned replaces all rights. An unmute would clear an
        # * active federation ban while the ban record stays in force.
        return ("an active federation ban supersedes this mute revoke", True)
    if operation == "reconcile" and bool(action.get("active_ban")):
        return ("an active federation ban supersedes the kick repair", True)
    if (
        operation == "revoke"
        and action_type == "ban"
        and bool(action.get("active_mute"))
    ):
        # * channels.editBanned replaces all rights in both directions.
        # * Lifting a ban would clear an active federation mute while the
        # * mute record stays in force. The mute wins; the corrective
        # * re-apply path restores it in chats this run already lifted.
        return ("an active federation mute supersedes this ban revoke", True)
    if operation == "reconcile" and bool(action.get("active_mute")):
        # * The kick repair lifts the restriction the same way, so it must
        # * not clear an active mute either.
        return ("an active federation mute supersedes the kick repair", True)
    return None


def _delivery_expiry_refusal(
    action: dict[str, object], operation: str, action_type: str
) -> tuple[str, bool] | None:
    """Return the reason a timed apply is no longer enforceable."""
    if operation != "apply":
        return None
    expires_at = action.get("expires_at")
    if not isinstance(expires_at, datetime):
        return None
    server_now = action.get("server_now")
    if not isinstance(server_now, datetime):
        return ("the run carries no server clock", False)
    remaining = to_utc(expires_at) - to_utc(server_now)
    if remaining <= timedelta(0):
        return ("the decision expired before its delivery", True)
    if action_type == "mute" and not telegram_actions.mute_is_enforceable(
        until_date=expires_at, server_now=server_now
    ):
        return ("the mute would reach Telegram with too little time left", True)
    return None


async def _clear_landed_warns(user_id: int, chat_ids: list[int]) -> None:
    """Clear the warnings of chats where an automated ban actually landed."""
    if user_id <= 0 or not chat_ids:
        return
    try:
        await db.warns_db.clear_warns_for_chats(user_id, chat_ids)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Warn cleanup failed for user=%d after enforcement", user_id)


async def _corrective_lift_queued(
    run_id: int, action: dict[str, object], operation: str
) -> bool:
    """Queue lifts for chats an earlier chunk of this run already restricted.

    Returns True when the run may be cancelled (nothing landed, or the
    corrective lift is durable) and False when the lift could not be
    queued, meaning the run must be deferred instead of cancelled.
    """
    if operation != "apply":
        return True
    report = await moderation_delivery.run_report(run_id)
    landed = moderation_delivery_report.landed_report_chat_ids(report)
    if not landed:
        return True
    return await _queue_stale_apply_revoke(
        run_id, as_int(action.get("action_id")), landed
    )


async def _queue_stale_apply_revoke(
    run_id: int, action_id: int, chat_ids: Sequence[int]
) -> bool:
    """Queue a durable lift for chats a superseded apply already restricted.

    The apply and the revoke are separate runs, so a revoke that commits while
    a chunk is in flight can be overtaken by that chunk. This is the repair
    path for the chats the stale chunk reached; it is idempotent per apply run.
    Returns False when the lift could not be queued: the caller must defer
    the run instead of cancelling it, or the restricted chats would keep
    the stale restriction with no durable lift.
    """
    try:
        queued_id = await moderation_delivery.queue_stale_apply_revoke(
            action_id, chat_ids, token=str(run_id)
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception(
            "Could not queue a corrective revoke for run=%d action=%d",
            run_id,
            action_id,
        )
        return False
    return queued_id is not None


async def _queue_corrective_reapply(
    run_id: int,
    current: dict[str, object],
    operation: str,
    action_type: str,
    landed: list[int],
) -> bool:
    """Queue a durable re-apply for chats a stale lift already cleared.

    Returns True when the revoke run may be cancelled (nothing landed, or
    the corrective apply is durable) and False when the re-apply could
    not be queued, meaning the run must be deferred instead of cancelled.
    """
    if not landed:
        return True
    if operation == "reconcile":
        # * A kick repair refused by an active ban re-applies the ban; one
        # * refused by an active mute re-applies the mute.
        corrective_id = as_int(current.get("active_ban_action_id")) or as_int(
            current.get("active_mute_action_id")
        )
    elif action_type == "mute":
        corrective_id = as_int(current.get("active_ban_action_id"))
    elif operation == "revoke" and action_type == "ban":
        # * A ban revoke refused by an active mute re-applies the mute in
        # * the chats it already lifted.
        corrective_id = as_int(current.get("active_mute_action_id")) or as_int(
            current.get("newer_action_id")
        )
    else:
        corrective_id = as_int(current.get("newer_action_id"))
    if not corrective_id:
        corrective_id = as_int(current.get("active_ban_action_id")) or as_int(
            current.get("newer_action_id")
        )
    if not corrective_id:
        log.error(
            "Enforcement run=%d has no superseding decision to re-apply to "
            "%d landed chat(s)",
            run_id,
            len(landed),
        )
        return False
    try:
        queued_id = await moderation_delivery.queue_corrective_apply(
            corrective_id, landed, token=str(run_id)
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception(
            "Could not queue a corrective re-apply for run=%d action=%d",
            run_id,
            corrective_id,
        )
        return False
    return queued_id is not None


__all__ = [
    "_clear_landed_warns",
    "_corrective_lift_queued",
    "_delivery_expiry_refusal",
    "_delivery_refusal",
    "_queue_corrective_reapply",
    "_queue_stale_apply_revoke",
]
