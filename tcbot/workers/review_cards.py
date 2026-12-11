# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Retry the review-card edits that Telegram refused in the handler."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from pyrogram import Client

from tcbot import database as db
from tcbot.database.types import as_int
from tcbot.modules.helper.rich.block import text_message
from tcbot.modules.helper.rich.edit_msg import edit_rich
from tcbot.utils import circuit_breaker as _cb
from tcbot.utils.circuit_breaker import CircuitState
from tcbot.utils.dispatch import (
    is_edit_not_modified_error,
    is_edit_target_gone_error,
    is_permanent_telegram_error,
    throw_if_cancelled,
)
from tcbot.utils.errors.exceptions import (
    TRANSPORT_TIMEOUT_ERRORS,
    flood_wait_delay,
    is_api_refusal,
    is_bad_request,
    is_forbidden,
    is_invalid_button_user,
    is_local_peer_miss_or_pagination,
    is_rate_limit,
)
from tcbot.utils.i18n import resolve_locale, t
from tcbot.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Coroutine

log = get_logger(__name__)

_BOT: Client | None = None
_MAX_TASKS_PER_TICK: int = 10
_MAX_ATTEMPTS: int = 5
_RETRY_DELAY = timedelta(minutes=5)
# * Shutdown bound for draining detached claim releases before the
# * database closes; a release that outlives it is cancelled and observed.
_CLAIM_RELEASE_DRAIN_TIMEOUT_S: float = 10.0

# * Strong references to shielded claim releases. A second cancellation
# * detaches the shielded task from its caller; the registry keeps it owned
# * (and observable) until it finishes instead of leaving its exception
# * unretrieved on the loop.
_claim_release_tasks: set[asyncio.Task[None]] = set()


def _observe_claim_release(task: asyncio.Task[None]) -> None:
    """Drop and report a compensation that outlived its cancelled caller."""
    _claim_release_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Review-card claim release failed: %s", exc, exc_info=exc)


def _start_claim_release(coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
    """Own a shielded compensation so a second cancellation cannot strand it."""
    task = asyncio.get_running_loop().create_task(
        coro, name="tcbot-review-claim-release"
    )
    _claim_release_tasks.add(task)
    task.add_done_callback(_observe_claim_release)
    return task


async def drain_claim_releases() -> None:
    """Await detached claim releases within a bounded shutdown window.

    A second cancellation can detach a shielded release from its caller;
    the registry keeps it owned until it finishes. Both phases wait with
    ``asyncio.wait`` against a remaining budget, so a task that never
    finishes (or suppresses one cancellation) cannot hold the join past
    the deadline the way an unbounded gather could. Survivors are
    cancelled, joined within a second bounded window, and reported at
    warning level if they still outlive it; the done callbacks still
    observe their outcomes.
    """
    if not _claim_release_tasks:
        return
    loop = asyncio.get_running_loop()
    cancelled: asyncio.CancelledError | None = None

    async def _wait_until(bound: float) -> None:
        nonlocal cancelled
        while _claim_release_tasks:
            live = [task for task in list(_claim_release_tasks) if not task.done()]
            if not live:
                return
            remaining = bound - loop.time()
            if remaining <= 0:
                return
            try:
                await asyncio.shield(asyncio.wait(live, timeout=remaining))
            except asyncio.CancelledError as exc:
                if cancelled is None:
                    cancelled = exc

    await _wait_until(loop.time() + _CLAIM_RELEASE_DRAIN_TIMEOUT_S)
    if _claim_release_tasks:
        for task in list(_claim_release_tasks):
            task.cancel()
        await _wait_until(loop.time() + _CLAIM_RELEASE_DRAIN_TIMEOUT_S)
        if _claim_release_tasks:
            log.warning(
                "Review-card claim releases survived cancellation at shutdown; "
                "leaving %d task(s).",
                len(_claim_release_tasks),
            )
    if cancelled is not None:
        raise cancelled


def configure(bot: Client) -> None:
    """Attach the live bot the scheduled job must use."""
    global _BOT
    _BOT = bot


async def run() -> None:
    """APScheduler entry point: drain due review-card edits once."""
    if _BOT is None:
        log.debug("Notification worker skipped: no bot is attached.")
        return
    try:
        await run_once(_BOT)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Notification worker tick failed.")
        # * Re-raise so the scheduler records the failed tick instead of a
        # * silent success, matching the maintenance jobs in
        # * tcbot/database/scheduler/jobs.py.
        raise


async def run_once(bot: Client) -> None:
    """Claim and process the due card edits."""
    # * A card edit skipped by an open circuit never reached Telegram.
    # * Leaving the tasks unclaimed preserves their retry budget for the
    # * next tick after the circuit recovers.
    state = _cb.telegram.state
    if state is CircuitState.OPEN:
        log.warning(
            "Notification worker paused: Telegram circuit is OPEN; "
            "queued card edits stay pending for the next tick."
        )
        return
    # * HALF_OPEN admits one probe. When CLOSED, claim no more edits than the
    # * breaker can still admit: a mid-batch opening would skip the remaining
    # * tasks after their attempt counters were already consumed at claim time.
    probe_token = 0
    if state is CircuitState.HALF_OPEN:
        # * Claiming increments the retry counter. Reserve the single probe
        # * before that write: a later rejection would otherwise spend an
        # * attempt without any Telegram call and can terminalize a decided
        # * card after a few ticks of probe contention.
        admitted, probe_token = _cb.telegram.try_acquire_owned()
        if not admitted:
            log.warning(
                "Notification worker paused: Telegram recovery probe is in flight; "
                "queued card edits keep their retry budget."
            )
            return
        limit = 1
    else:
        limit = min(_MAX_TASKS_PER_TICK, max(1, _cb.telegram.admission_headroom))
    try:
        tasks = await db.notifications_db.claim_due_tasks(
            limit, retry_after=_RETRY_DELAY, max_attempts=_MAX_ATTEMPTS
        )
        unprocessed = list(tasks)
        try:
            for task in tasks:
                unprocessed.pop(0)
                try:
                    await _process_task(bot, task, probe_token=probe_token)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.exception(
                        "Notification task %s failed; leaving it for the next tick.",
                        task.get("id"),
                    )
                    # * A failure before the retry decision (the task/action read)
                    # * used to leave the row pending forever while the claim kept
                    # * advancing its attempt count. Enforce the same ceiling here so
                    # * the row reaches a terminal state and stops consuming a slot.
                    task_id = as_int(task.get("id"))
                    if task_id > 0 and as_int(task.get("attempts")) >= _MAX_ATTEMPTS:
                        try:
                            await db.notifications_db.complete_task(
                                task_id,
                                state="failed",
                                error=f"worker error: {exc}",
                                expected_attempts=as_int(task.get("attempts")),
                                expected_message_id=as_int(task.get("message_id")),
                                expected_next_retry_at=task.get("next_retry_at"),
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            log.exception(
                                "Notification task %s could not be marked failed.",
                                task_id,
                            )
        finally:
            # * Every exit that attempted no edit for these tasks (cancellation
            # * or an unexpected loop error) hands their charged attempts back.
            # * The shielded writes re-raise a cancellation only after all of
            # * them were released.
            if unprocessed:
                await _release_unprocessed(unprocessed)
    finally:
        # * An empty claim, a skipped card, or a worker error must not strand
        # * the reserved probe for every other circuit participant.
        if probe_token:
            _cb.telegram.release_probe(probe_token=probe_token)


async def _release_unprocessed(tasks: list[dict[str, object]]) -> None:
    """Return claims that a shutdown reached before their Telegram edit."""
    cancellation: asyncio.CancelledError | None = None
    for task in tasks:
        task_id = as_int(task.get("id"))
        if task_id <= 0:
            continue
        try:
            # * A second cancellation during shutdown must not abort the
            # * remaining releases or undo the database write already in flight.
            await asyncio.shield(
                _start_claim_release(
                    db.notifications_db.release_claim(
                        task_id,
                        expected_attempts=as_int(task.get("attempts")),
                        expected_message_id=as_int(task.get("message_id")),
                        expected_next_retry_at=task.get("next_retry_at"),
                    )
                )
            )
        except asyncio.CancelledError as exc:
            cancellation = exc
        except Exception:
            log.exception("Review-card claim release failed for task=%s", task_id)
    if cancellation is not None:
        raise cancellation


def _card_is_still_decidable(action: dict[str, object], message_id: int) -> bool:
    """Return True when the card still belongs to a live review.

    A queued edit is normally written after a decision, so the card must be
    closed. The one exception is a card that is still the live review of an
    active decision with a pending appeal: closing it would remove the only
    way to decide that appeal.
    """
    return (
        str(action.get("status") or "") == "active"
        and action.get("has_pending_appeal") is True
        and as_int(action.get("review_message_id")) == message_id
    )


async def _group_locale(chat_id: int) -> str:
    """Resolve the locale of the card destination.

    The group preference and the community fallback are independent reads;
    both are required by the shared resolver, so they run together instead
    of paying two sequential cache/DB round trips per card.
    """
    group_r, community_r = await asyncio.gather(
        db.groups_db.get_group_locale(chat_id),
        db.settings_db.get_community_locale(),
        return_exceptions=True,
    )
    throw_if_cancelled((group_r, community_r))
    if isinstance(group_r, BaseException):
        log.debug("Notification locale read failed for %d: %s", chat_id, group_r)
        group_r = None
    if isinstance(community_r, BaseException):
        log.debug("Community locale read failed: %s", community_r)
        community_r = None
    return resolve_locale(
        chat_type="supergroup",
        group_locale=group_r if isinstance(group_r, str) else None,
        community_locale=community_r if isinstance(community_r, str) else None,
    )


async def _process_task(
    bot: Client, task: dict[str, object], *, probe_token: int = 0
) -> None:
    """Edit one card, or record why the retry cannot succeed."""
    task_id = as_int(task.get("id"))
    action_id = as_int(task.get("action_id"))
    chat_id = as_int(task.get("chat_id"))
    message_id = as_int(task.get("message_id"))
    attempts = as_int(task.get("attempts"))
    next_retry_at = task.get("next_retry_at")

    async def _release_claim() -> None:
        """Return the claim when no Telegram edit has been confirmed."""
        try:
            await db.notifications_db.release_claim(
                task_id,
                expected_attempts=attempts,
                expected_message_id=message_id,
                expected_next_retry_at=next_retry_at,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Review-card claim release failed for task=%s", task_id)

    async def _complete(**kwargs: Any) -> None:
        """Settle only the claim that started this edit."""
        await db.notifications_db.complete_task(
            task_id,
            expected_message_id=message_id,
            expected_next_retry_at=next_retry_at,
            **kwargs,
        )

    if task_id <= 0:
        return
    # * The claim is charged before this function starts. Every exit, including
    # * cancellation during either database read below, must settle or return it.
    probe_acquired = False
    outcome_token = probe_token
    edit_confirmed = False
    try:
        if action_id <= 0 or chat_id == 0 or message_id <= 0:
            # * A row with a missing identifier can never succeed, and leaving
            # * it pending makes the claim advance its attempt count forever.
            # * Record the terminal state so it stops consuming a worker slot.
            await _complete(
                state="failed",
                error="the task carries an invalid action, chat, or message id",
                expected_attempts=attempts,
            )
            return
        action = await db.notifications_db.load_task_action(task_id)
        if action is None or _card_is_still_decidable(action, message_id):
            await _complete(state="skipped", expected_attempts=attempts)
            return
        locale = await _group_locale(chat_id)
        text = t("appeals.review.card_closed", locale, plain=True)
        # * In HALF_OPEN run_once reserves the sole probe before claiming, because
        # * the claim itself already consumes a retry attempt. A reserved slot must
        # * not reject itself here. In CLOSED a second worker could otherwise issue
        # * a concurrent probe, so the call site still admits each edit.
        # * Ownership is the token minted at acquisition. A delegated token
        # * settles through this task's outcome; a self-acquired one does
        # * the same. A CLOSED admission owns nothing (token 0).
        outcome_token = probe_token
        if not probe_token:
            admitted, outcome_token = _cb.telegram.try_acquire_owned()
            if not admitted:
                log.warning(
                    "Review-card edit for action=%d skipped: Telegram circuit is not "
                    "admitting calls.",
                    action_id,
                )
                # * The claim already charged an attempt. Without releasing it, a
                # * card skipped during an outage reaches the attempt ceiling and is
                # * recorded as failed even though Telegram never saw an edit.
                await _release_claim()
                return
        probe_acquired = outcome_token != 0 and probe_token == 0
        try:
            # * No outer timeout here: edit_rich's transport owns the
            # * per-attempt deadline, and a duplicated outer budget would
            # * cancel the mention-degrade retry mid-flight.
            await edit_rich(
                bot,
                chat_id,
                message_id,
                text_message(text),
                # * An explicit empty keyboard is required to strip the
                # * Approve/Reject buttons from a decided card.
                clear_markup=True,
            )
        except Exception as exc:
            # * Match fan_out: only a transport failure trips the breaker. A
            # * service answer, including RetryAfter and BadRequest, does not;
            # * otherwise five rate-limit replies would stall every fan-out.
            if isinstance(exc, TRANSPORT_TIMEOUT_ERRORS) or (
                isinstance(exc, OSError) and not is_bad_request(exc)
            ):
                _cb.telegram.record_failure(exc, probe_token=outcome_token)
            else:
                _cb.telegram.release_probe(
                    reached_service=is_api_refusal(exc)
                    and not is_rate_limit(exc)
                    and not is_local_peer_miss_or_pagination(exc),
                    probe_token=outcome_token,
                )
            # * Gone edit targets and not-modified settle below as skipped/sent
            # * even when their markers also appear on the permanent list:
            # * for an edit caller a vanished card is benign (the dispatcher
            # * documents the same split), while enforcement stays permanent.
            if (
                is_permanent_telegram_error(exc)
                and not is_edit_target_gone_error(exc)
                and not (is_bad_request(exc) and is_edit_not_modified_error(exc))
            ):
                # * Missing rights or lost membership cannot recover on retry.
                # * Terminalize the card so an operator can see why it stayed
                # * closed instead of spending five more edits on the same refusal.
                log.exception(
                    "Review-card edit permanently refused for action=%d chat=%d "
                    "message=%d (attempt %d/%d)",
                    action_id,
                    chat_id,
                    message_id,
                    attempts,
                    _MAX_ATTEMPTS,
                )
                await _complete(
                    state="failed",
                    error=str(exc),
                    expected_attempts=attempts,
                )
                return
            if (
                is_forbidden(exc)
                or is_invalid_button_user(exc)
                or is_edit_target_gone_error(exc)
            ):
                await _complete(
                    state="skipped",
                    error=str(exc),
                    expected_attempts=attempts,
                )
                return
            if is_bad_request(exc) and is_edit_not_modified_error(exc):
                # * Telegram already has the closed text, so the edit landed from
                # * the operator's point of view. A failed settlement must not
                # * fall through to run_once's ceiling handler, which would mark
                # * a delivered card as failed.
                edit_confirmed = True
                try:
                    await _complete(state="sent", expected_attempts=attempts)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception(
                        "Review-card edit was already current for action=%d but its "
                        "settlement write failed; leaving the task pending.",
                        action_id,
                    )
                return
            retry = attempts < _MAX_ATTEMPTS
            # * Telegram's flood wait is the deadline for the next attempt.
            # * A fixed five-minute retry would exhaust the budget before the
            # * requested cooldown ends and turn a rate limit into a failure.
            delay = flood_wait_delay(exc) or _RETRY_DELAY
            log.warning(
                "Review-card edit failed for action=%d chat=%d message=%d "
                "(attempt %d/%d): %s",
                action_id,
                chat_id,
                message_id,
                attempts,
                _MAX_ATTEMPTS,
                exc,
            )
            await _complete(
                state="failed" if not retry else "pending",
                error=str(exc),
                retry_after=delay if retry else None,
                expected_attempts=attempts,
            )
            return
        _cb.telegram.record_success(probe_token=outcome_token)
        # * The Telegram edit has landed. From here on, cancellation belongs to
        # * the settlement write, not to the claim: releasing it would grant a
        # * sixth attempt and re-edit an already-closed card.
        edit_confirmed = True
        try:
            await _complete(state="sent", expected_attempts=attempts)
        except asyncio.CancelledError:
            raise
        except Exception:
            # * The edit already landed. A failed settlement must not reach
            # * run_once's ceiling handler, which would record a delivered card
            # * as failed. Leave the claim pending for the next tick.
            log.exception(
                "Review-card edit landed for action=%d but its settlement write "
                "failed; leaving the task pending for retry.",
                action_id,
            )
    except asyncio.CancelledError:
        # * Only a cancellation before Telegram confirmed the edit returns the
        # * claim. Once the edit landed, its settlement may still be retried;
        # * releasing the claim would restore a spent attempt and re-edit a
        # * card the operator already sees as closed. A probe reserved by
        # * run_once stays owned by run_once; only a probe taken here is released.
        if not edit_confirmed:
            # * Shield the compensating write: a second cancellation during a
            # * shutdown would otherwise abort the claim release, leave the
            # * attempt charged without an edit, and strand this task's probe.
            try:
                await asyncio.shield(_start_claim_release(_release_claim()))
            finally:
                if probe_acquired:
                    _cb.telegram.release_probe(probe_token=outcome_token)
        raise


__all__ = ["configure", "drain_claim_releases", "run", "run_once"]
