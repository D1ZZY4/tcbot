# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Delivery outcome recording and partial-failure reporting."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from tcbot import database as db
from tcbot.database import moderation_delivery
from tcbot.database.types import as_int
from tcbot.utils.dispatch import (
    is_benign_telegram_error,
    is_permanent_telegram_error,
)
from tcbot.utils.errors.exceptions import (
    flood_wait_delay,
    is_global_auth_death,
    matches_expected_refusal_token,
)
from tcbot.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

# * Logger name kept at the pre-split path so log filters and test capture
# * keyed on the worker module keep matching after the package split.
log = get_logger("tcbot.workers.enforcement")

_MAX_ATTEMPTS: int = moderation_delivery.MAX_ATTEMPTS
_RETRY_DELAY = timedelta(minutes=5)


def report_partial_failure(
    *,
    action: str,
    target_id: int,
    failed: int,
    total: int,
    run_id: int,
    failed_targets: Sequence[Mapping[str, object]],
) -> None:
    """Surface an incomplete durable delivery at the right severity.

    The ledger's stored classification is authoritative: a target the
    delivery path marked ``permanent`` cannot recover on retry, so it is an
    expected operational outcome and must not page operators. Details are
    consulted only for rows without that classification, which keeps a
    flattened local peer miss from being re-read as a server refusal. One
    unexpected target still reaches the error channel, so a genuine bug
    beside an ordinary rights loss is never downgraded.
    """

    def _detail(target: Mapping[str, object]) -> str:
        return str(target.get("last_error_detail") or "")

    def _expected(target: Mapping[str, object]) -> bool:
        # * "permanent" comes from a Telegram refusal the delivery path proved
        # * unrecoverable. "expected_cancel" is a terminal decision outcome.
        # * A bare "cancelled" is an internal defect and stays reportable.
        if str(target.get("last_error_kind") or "") in (
            "permanent",
            "expected_cancel",
        ):
            return True
        return matches_expected_refusal_token(_detail(target))

    if failed <= 0:
        return
    if failed_targets and all(_expected(target) for target in failed_targets):
        log.warning(
            "%s enforcement for user=%d left %d/%d group(s) refused (run %s): %s",
            action,
            target_id,
            failed,
            total,
            run_id,
            _detail(failed_targets[0]),
        )
        return
    unexpected = next(
        (_detail(target) for target in failed_targets if not _expected(target)), ""
    )
    log.error(
        "%s enforcement for user=%d left %d/%d group(s) failed (run %s)",
        action,
        target_id,
        failed,
        total,
        run_id,
        exc_info=RuntimeError(unexpected) if unexpected else None,
    )


def report_join_enforcement_failure(
    *,
    action: str,
    user_id: int,
    chat_id: int,
    exc: BaseException,
) -> bool:
    """Log one join-time enforcement refusal and return True when it is benign.

    The severity decision belongs with the other enforcement outcomes so a
    rights loss or an unaddressable target is never shipped as a code incident.
    Call this from inside the ``except`` block: unexpected failures keep
    their live traceback through ``log.exception``. A benign refusal needs
    no repair; a permanent refusal stays visible in the ledger's durable
    record.
    """
    if is_benign_telegram_error(exc):
        log.debug(
            "%s on join was benign for uid=%d in chat=%d: %s",
            action,
            user_id,
            chat_id,
            exc,
        )
        return True
    if is_permanent_telegram_error(exc):
        log.warning(
            "%s on join refused for uid=%d in chat=%d: %s",
            action,
            user_id,
            chat_id,
            exc,
        )
        return False
    log.exception(
        "%s on join failed for uid=%d in chat=%d",
        action,
        user_id,
        chat_id,
    )
    return False


async def _record_target(target: dict[str, object], result: object) -> bool:
    """Persist one target result and schedule a bounded retry on failure.

    Returns ``True`` when the outcome was recorded for this claim. A stale
    worker whose attempt was replaced gets ``False`` and must not treat the
    target as delivered.
    """
    target_id = as_int(target.get("id"))
    attempts = as_int(target.get("attempt_count"))
    if target_id <= 0:
        return False
    if result is None:
        return await moderation_delivery.complete_target(
            target_id,
            expected_attempt=attempts,
            status="succeeded",
            outcome="succeeded",
        )
    if isinstance(result, BaseException) and is_global_auth_death(result):
        # * Park once and raise so gather_bounded captures the result as
        # * data and the core keeps this claim in flight for the refund
        # * release. Settling here would insert an attempt row and burn
        # * budget on a delivery that never reached Telegram.
        await db.mtproto.note_auth_failure(result)
        raise result
    if isinstance(result, BaseException) and is_permanent_telegram_error(result):
        # * A missing right or a lost membership cannot recover on its own.
        # * The target is terminal so the failure stays visible to an
        # * operator; retrying it would only repeat the same refusal.
        return await moderation_delivery.complete_target(
            target_id,
            expected_attempt=attempts,
            status="failed",
            outcome="failed",
            error_kind="permanent",
            error_detail=str(result),
        )
    if isinstance(result, BaseException) and is_benign_telegram_error(result):
        return await moderation_delivery.complete_target(
            target_id,
            expected_attempt=attempts,
            status="skipped",
            outcome="skipped",
            error_kind=type(result).__name__,
            error_detail=str(result),
        )
    detail = str(result)
    retry = attempts < _MAX_ATTEMPTS
    # * Retry at the deadline Telegram asked for. A fixed five-minute wait can
    # * spend the whole attempt budget before a long flood cooldown expires.
    delay = (
        flood_wait_delay(result) if isinstance(result, BaseException) else None
    ) or _RETRY_DELAY
    # * The target trigger only accepts in_progress -> succeeded|skipped|failed.
    # * A retry is a failed attempt with a due deadline, not a return to
    # * pending; writing pending here aborts the attempt insert and strands
    # * the target in_progress, which keeps its run running forever.
    return await moderation_delivery.complete_target(
        target_id,
        expected_attempt=attempts,
        status="failed",
        outcome="failed",
        error_kind=type(result).__name__ if isinstance(result, BaseException) else None,
        error_detail=detail,
        retry_after=delay if retry else None,
    )


__all__ = [
    "_record_target",
    "report_join_enforcement_failure",
    "report_partial_failure",
]
