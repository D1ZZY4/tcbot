# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Bounded concurrency dispatcher for multi-group Telegram and database work."""

from __future__ import annotations

import asyncio
import inspect
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pyrogram.errors import (
    OffsetPeerIdInvalid,
    ReplyMessageIdInvalid,
    UserIsBot,
)

from tcbot.modules.helper.pipelines.errors.exceptions import (
    TRANSPORT_TIMEOUT_ERRORS,
    UnresolvableTarget,
    is_api_refusal,
    is_bad_request,
    is_local_peer_miss_or_pagination,
)
from tcbot.utils import circuit_breaker as _cb
from tcbot.utils.logger import get_logger
from tcbot.utils.transport import TELEGRAM_ACTION_TIMEOUT

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Sequence

log = get_logger(__name__)

# * Telegram allows 30 msg/s globally; 10 concurrent is safe and fast.
_MAX_CONCURRENT: int = 10
# * The ceiling belongs to the process, not to one call: a command fan-out, the
# * enforcement worker, and the review-card sweep can run at the same time.
# * A semaphore is bound to the loop that first waits on it, so the gate is
# * kept per running loop; the suite runs each case on its own loop.
_telegram_gates: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()


def _telegram_gate() -> asyncio.Semaphore:
    """Return the process-wide Telegram admission gate for this event loop."""
    loop = asyncio.get_running_loop()
    gate = _telegram_gates.get(loop)
    if gate is None:
        gate = asyncio.Semaphore(_MAX_CONCURRENT)
        _telegram_gates[loop] = gate
    return gate


# * Database bursts need their own ceiling. The Telegram bucket above is sized
# * for the Telegram rate limit, not for a connection pool that defaults to
# * five connections plus five overflow slots. Share at most five of them and
# * keep one for interactive handlers.
_DB_BURST_CEILING: int = 5


def database_burst_limit() -> int:
    """Return the concurrent database-operation budget for this deployment.

    The limit is derived from the configured pool, not from the Telegram
    dispatcher constant. A pool of one still permits one operation; the
    budget never exceeds five, and it leaves at least one connection for a
    handler that arrives while a burst is running.
    """
    # * Local import keeps the configuration lazy: importing this module must
    # * not require bot credentials (tests and scripts import it).
    from tcbot import cfg  # noqa: PLC0415

    pool_ceiling = max(1, cfg.db_pool_size + cfg.db_max_overflow)
    return max(1, min(_DB_BURST_CEILING, pool_ceiling - 1))


# * Kurigram reports its own deadlines as RPCError subclasses, not as the
# * builtin TimeoutError. Both forms are transport stalls and must count
# * against the breaker; otherwise a HALF_OPEN probe that times out is
# * mistaken for a healthy service and closes the circuit prematurely.
_FANOUT_TIMEOUTS: tuple[type[BaseException], ...] = TRANSPORT_TIMEOUT_ERRORS

# * Substrings inside Telegram refusals that indicate the action had nothing
# * to do: the user was not in the target chat, the chat no longer exists, or
# * the target cannot be acted on. These are real Telegram API responses (not
# * exceptions we should retry), but they are not "failures" in the sense the
# * operator cares about. The list is intentionally conservative: only
# * patterns observed in production logs. Each entry is stored in upper-case;
# * the matcher in ``is_benign_telegram_error`` upper-cases the Telegram
# * message before substring search.
_BENIGN_BAD_REQUEST_SUBSTRINGS: tuple[str, ...] = (
    "USER_NOT_PARTICIPANT",  # user was not in the target group
    "USER_ID_INVALID",  # bad user id at protocol level
    "CHAT_NOT_FOUND",  # group was deleted
    "USER_NOT_FOUND",  # Telegram does not know the user
    "USER_IS_BOT",  # bot users cannot be banned/muted/etc.
    "USER_IS_ANONYMOUS",  # GroupAnonymousBot placeholder
    "PARTICIPANT_ID_INVALID",  # user not a participant of the chat
    "INPUT_USER_DEACTIVATED",  # the target account was deleted
)

# * Substrings that mean the action did not land and a retry cannot fix it:
# * the bot lost the rights or the chat, so an operator has to restore access.
# * These are permanent failures, distinct from a benign no-op and from a
# * transient timeout. The enforcement ledger records them as failed with no
# * retry deadline, so they stay visible instead of being counted as applied.
_PERMANENT_BAD_REQUEST_SUBSTRINGS: tuple[str, ...] = (
    "CHAT_ADMIN_REQUIRED",  # bot was demoted or lost its admin rights
    "CHAT_WRITE_FORBIDDEN",  # bot may not write in the chat
    "RIGHT_FORBIDDEN",  # Kurigram's exact 403 for a missing admin right
    "NOT_ENOUGH_RIGHTS",  # bot lacks the right the operation needs
    "BOT_WAS_KICKED",  # bot is no longer a member of the chat
    "BOT_IS_NOT_A_MEMBER",  # bot was removed from the chat
    "USER_ADMIN_INVALID",  # target admin cannot be restricted
    "CHANNEL_PRIVATE",  # bot is not a member of the channel
    "CHANNEL_INVALID",  # channel was deleted or is invalid
    # * A server peer refusal means Telegram cannot address the target at all.
    # * It is terminal, not a no-op: the action did not land anywhere. The
    # * local variant with no raw response is handled by UnresolvableTarget.
    "PEER_ID_INVALID",
)


def _normalize(s: str) -> str:
    """Strip every non-alphanumeric character for benign-match comparison."""
    return "".join(c for c in s if c.isalnum())


# * Precomputed once: the matchers below run per failure, and rebuilding
# * these strings on every error is pure waste.
_BENIGN_NORMALIZED: tuple[str, ...] = tuple(
    _normalize(s) for s in _BENIGN_BAD_REQUEST_SUBSTRINGS
)
_PERMANENT_NORMALIZED: tuple[str, ...] = tuple(
    _normalize(s) for s in _PERMANENT_BAD_REQUEST_SUBSTRINGS
)

# * A no-op edit is a success for the caller: the content it wanted is already
# * on Telegram. A missing target message is a benign loss, so the caller can
# * post a fresh panel instead of retrying a dead id. Kurigram names these in
# * RPC codes with underscores (MESSAGE_NOT_MODIFIED); older notices used
# * spaced prose. Normalizing both forms keeps one classifier for every path.
_EDIT_NOT_MODIFIED: tuple[str, ...] = (
    "MESSAGENOTMODIFIED",
    "MESSAGEISNOTMODIFIED",
    "MESSAGEWASNOTMODIFIED",
    "HASNTCHANGED",
)
_EDIT_TARGET_GONE: tuple[str, ...] = (
    "MESSAGETOEDITNOTFOUND",
    "MESSAGEIDINVALID",
    "MESSAGEEDITTIMEEXPIRED",
    "CHATNOTFOUND",
    "CHANNELINVALID",
    "PEERIDINVALID",
    "MESSAGETOOOLD",
    "MSGTOOOLD",
)
_EDIT_NOT_MODIFIED_NORMALIZED = tuple(_normalize(s) for s in _EDIT_NOT_MODIFIED)
_EDIT_TARGET_GONE_NORMALIZED = tuple(_normalize(s) for s in _EDIT_TARGET_GONE)


# ──────────────── Throttled Multi-Group Dispatcher ──────────────── #


async def fan_out[T](
    coros: Sequence[Awaitable[T]],
    *,
    max_concurrent: int = _MAX_CONCURRENT,
    probe_reserved: bool = False,
    admission_reserved: bool = False,
) -> list[T | BaseException]:
    """Run coros concurrently up to max_concurrent at once.

    Integrates the Telegram circuit breaker: slots that run while the circuit
    is OPEN are skipped immediately (returning a ``CircuitOpenError``) instead
    of firing a Telegram request that will time out. Builtin timeouts, network
    errors, and the client's own RPC timeout errors trip the circuit; API
    refusals (403, 400, etc.) are expected responses and do not affect it.

    Regular failures are returned as list elements instead of raising, but
    ``asyncio.CancelledError`` always propagates so task cancellation (for
    example during shutdown) is never coerced into per-group failure data.

    Tasks are admitted lazily through a per-call limit and one process-wide
    gate, so the number of in-flight Telegram calls stays bounded even when
    several fan-outs run at once. Callers may pass already-created coroutine
    objects; a coroutine skipped by the open circuit is explicitly closed.

    A caller that already reserved the single HALF_OPEN probe passes
    ``probe_reserved=True`` with exactly one coroutine. The slot then skips its
    own reservation because the caller holds it; the usual outcome handling
    still settles the breaker. Every other caller remains blocked while that
    probe is in flight.

    ``admission_reserved`` tells the slots that the caller checked admission
    before claiming work whose attempt counter starts at claim time. It must
    only be set after that check: it deliberately lets those calls through a
    circuit that opens while the claim was in flight, so a skipped slot cannot
    spend an attempt without ever reaching Telegram.
    """
    if not coros:
        if probe_reserved:
            # * No slot will settle a probe reserved for an empty fan-out.
            _cb.telegram.release_probe()
        return []

    if max_concurrent < 1:
        max_concurrent = 1

    sem = asyncio.Semaphore(max_concurrent)
    # * The per-call limit and the process-wide gate both apply, so the
    # * effective concurrency is the smaller of the two. Every slot acquires
    # * in the same order, so the two semaphores cannot deadlock.
    gate = _telegram_gate()
    # * Coroutine identities whose slot actually started the call. A slot
    # * still waiting on the semaphore never awaited its coroutine, so a
    # * cancellation of the whole fan-out must close those to avoid
    # * "coroutine was never awaited" leaks during shutdown.
    started: set[int] = set()

    async def _slot(
        thunk: Callable[[], Awaitable[T]], coro: Awaitable[T]
    ) -> T | BaseException:
        async with sem, gate:
            # * A caller that reserved the probe delegates its outcome here;
            # * an admission-reserved slot owns no probe at all.
            owns_probe = probe_reserved
            # * Only a slot that acquired the probe itself releases it on
            # * cancellation. A delegated probe stays with its caller, which
            # * settles it in its own finally when no slot completed an outcome.
            slot_acquired = False
            if not (probe_reserved or admission_reserved):
                # * Reading state first settles the OPEN -> HALF_OPEN transition,
                # * so the captured state names the probe this slot acquires.
                state = _cb.telegram.state
                if not _cb.telegram.try_acquire():
                    skipped = thunk()
                    if inspect.iscoroutine(skipped):
                        skipped.close()
                    return _cb.CircuitOpenError(
                        "Telegram circuit is OPEN; call skipped."
                    )
                owns_probe = state is _cb.CircuitState.HALF_OPEN
                slot_acquired = owns_probe
            started.add(id(coro))
            try:
                result = await thunk()
                _cb.telegram.record_success(owns_probe=owns_probe)
                return result
            except _FANOUT_TIMEOUTS as exc:
                # * Callers bound individual deliveries with asyncio.timeout,
                # * and the client raises its own deadline errors. Both are
                # * transport stalls and have to count against the circuit.
                _cb.telegram.record_failure(owns_probe=owns_probe)
                log.debug("fan_out: timeout (counted against circuit): %s", exc)
                return exc
            except OSError as exc:
                # ! CRITICAL: a 400 is an API refusal (user not in chat, chat
                # ! gone), never congestion. Kurigram reports refusals as
                # ! RPCError, not OSError, so none reach this branch. Counting
                # ! refusals tripped the breaker after five consecutive ones
                # ! and skipped the remaining groups unenforced.
                _cb.telegram.record_failure(owns_probe=owns_probe)
                log.debug("fan_out: network error (counted against circuit): %s", exc)
                return exc
            except asyncio.CancelledError:
                if slot_acquired:
                    # ! CRITICAL: only the acquirer may release the probe on
                    # * cancellation. A CLOSED slot owns no probe, and a
                    # * delegated one is settled by its caller.
                    _cb.telegram.release_probe()
                raise
            except Exception as exc:
                # * A refusal proves the service answered, so the transport is
                # * healthy and a HALF_OPEN probe closes instead of stranding
                # * the circuit. RPC timeouts were settled above.
                _cb.telegram.release_probe(reached_service=True, owns_probe=owns_probe)
                log.debug(
                    "fan_out: coroutine failed (not counted against circuit): %s", exc
                )
                return exc

    try:
        results = list(
            await asyncio.gather(
                *(_slot(lambda c=c: c, c) for c in coros),
                return_exceptions=True,
            )
        )
    except asyncio.CancelledError:
        for coro in coros:
            if id(coro) not in started and inspect.iscoroutine(coro):
                coro.close()
        raise
    # ! CRITICAL: gather(return_exceptions=True) captures per-slot
    # ! cancellation as data. A cancelled slot must propagate so shutdown
    # ! is never misreported as per-group failures by the counters below.
    throw_if_cancelled(results)
    # * One summary line per call instead of one warning per skipped slot:
    # * an open-circuit fan-out over N groups used to emit N identical lines.
    skipped = sum(isinstance(r, _cb.CircuitOpenError) for r in results)
    if skipped:
        log.warning(
            "fan_out: Telegram circuit OPEN; skipped %d slot(s) to avoid timeouts.",
            skipped,
        )
    return results


async def gather_bounded[T](
    coros: Sequence[Awaitable[T]],
    *,
    max_concurrent: int | None = None,
) -> list[T | BaseException]:
    """Run coros with bounded concurrency, without the Telegram circuit breaker.

    Same result contract as :func:`fan_out` (order preserved, regular
    failures returned as list elements, ``asyncio.CancelledError`` always
    propagated) but with no circuit interaction. Use it for pure database
    bursts where tripping or reading the Telegram breaker would be wrong,
    such as bulk deactivations during cleanup. Without an explicit limit the
    burst uses :func:`database_burst_limit`, so it cannot claim more than the
    configured pool can sustain.
    """
    if not coros:
        return []

    if max_concurrent is None:
        max_concurrent = database_burst_limit()
    if max_concurrent < 1:
        max_concurrent = 1

    sem = asyncio.Semaphore(max_concurrent)
    # * Coroutine identities whose slot actually started the call. A slot
    # * still waiting on the semaphore never awaited its coroutine, so a
    # * cancellation of the whole burst must close those to avoid
    # * "coroutine was never awaited" leaks.
    started: set[int] = set()

    async def _slot(coro: Awaitable[T]) -> T | BaseException:
        async with sem:
            started.add(id(coro))
            try:
                return await coro
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return exc

    try:
        results = list(
            await asyncio.gather(*(_slot(c) for c in coros), return_exceptions=True)
        )
    except asyncio.CancelledError:
        for coro in coros:
            if id(coro) not in started and inspect.iscoroutine(coro):
                coro.close()
        raise
    # ! CRITICAL: same cancellation contract as fan_out: a cancelled slot
    # ! must propagate so shutdown is never misreported as per-item failures.
    throw_if_cancelled(results)
    return results


async def with_telegram_deadline[T](
    factory: Callable[..., Awaitable[T]], *args: Any, **kwargs: Any
) -> T:
    """Bound one Telegram call so a stalled RPC cannot hold a fan-out slot.

    ``fan_out`` waits for every admitted slot, so a call with no client-side
    deadline can block the handler and never produce the builtin timeout the
    breaker classifies as a transport failure. Callers pass the callable and
    its arguments, never an already-created coroutine: a slot skipped by an
    open circuit closes the wrapper before it starts, and no Telegram
    coroutine should exist to leak in that case.
    """
    async with asyncio.timeout(TELEGRAM_ACTION_TIMEOUT):
        return await factory(*args, **kwargs)


def throw_if_cancelled(results: Iterable[object]) -> None:
    """Re-raise the first ``asyncio.CancelledError`` in gather results.

    Every ``asyncio.gather(..., return_exceptions=True)`` site that must not
    coerce shutdown into data repeats this loop; centralising it keeps
    cancellation semantics identical everywhere. Regular exceptions are left
    untouched for the caller to inspect.
    """
    for result in results:
        if isinstance(result, asyncio.CancelledError):
            raise result


def is_edit_not_modified_error(exc: BaseException) -> bool:
    """Return True when Telegram refused an edit because nothing changed."""
    text = _normalize(str(exc).upper())
    return any(marker in text for marker in _EDIT_NOT_MODIFIED_NORMALIZED)


def is_edit_target_gone_error(exc: BaseException) -> bool:
    """Return True when the message or chat an edit targets no longer exists."""
    # * These two RPC names contain a gone-target marker as a substring but
    # * describe a bad reply-to id or an invalid pagination peer, not a dead
    # * edit target. Type checks beat normalized text for those exact classes.
    if isinstance(exc, (ReplyMessageIdInvalid, OffsetPeerIdInvalid)):
        return False
    text = _normalize(str(exc).upper())
    return any(marker in text for marker in _EDIT_TARGET_GONE_NORMALIZED)


def is_benign_telegram_error(exc: BaseException) -> bool:
    """Return True if the exception is a known-benign Telegram API refusal.

    A "benign" refusal is one where there was nothing to do: the user was
    never in the chat, the chat was deleted, or the target cannot be acted
    on. These are real Telegram responses (the API call did fail), but they
    are not "failures" in the moderation sense.

    Matching uses a "normalized" form where non-alphanumeric characters are
    stripped (so the API code ``USER_NOT_PARTICIPANT`` matches the
    human-readable ``User not participant`` a Telegram client may return).
    A missing
    permission is not benign; see :func:`is_permanent_telegram_error`.
    """
    # ! CRITICAL: a pagination error or a local peer miss never reached Telegram
    # ! and must stay a reportable failure. One owner decides both classifiers.
    if is_local_peer_miss_or_pagination(exc):
        return False
    if isinstance(exc, UserIsBot):
        return True
    if is_bad_request(exc):
        normalized = _normalize(str(exc).upper())
        for target in _BENIGN_NORMALIZED:
            if target in normalized:
                return True
    return False


def is_permanent_telegram_error(exc: BaseException) -> bool:
    """Return True when a Telegram refusal cannot succeed on retry.

    The bot lost the rights or the membership the operation needs. The
    action did not land, and retrying cannot change that, so the caller
    records a terminal failure instead of scheduling another attempt. An
    operator has to restore the bot's access before the delivery can work.
    """
    if isinstance(exc, UnresolvableTarget):
        return True
    # ! CRITICAL: pagination errors and raw-free local misses never reached
    # ! Telegram and must stay reportable. One owner decides both classifiers.
    if is_local_peer_miss_or_pagination(exc):
        return False
    if is_api_refusal(exc):
        normalized = _normalize(str(exc).upper())
        for target in _PERMANENT_NORMALIZED:
            if target in normalized:
                return True
    return False


def is_circuit_skip(exc: BaseException) -> bool:
    """Return True when a fan-out slot was skipped without a Telegram call.

    A skip is neither a delivery nor a Telegram refusal. Counting it as a
    transient failure would describe an outage as a failed group and attach a
    circuit error to operator summaries.
    """
    return isinstance(exc, _cb.CircuitOpenError)


def count_transient_errors(results: Sequence[object]) -> int:
    """Count fan_out results that represent real (non-benign) failures.

    Benign Telegram API refusals (see ``is_benign_telegram_error``) are
    excluded from the count, so a "user was not in this chat" response
    does not count as a failed group in operator-facing success/failure
    summaries.
    """
    return sum(
        1
        for r in results
        if isinstance(r, BaseException)
        and not is_benign_telegram_error(r)
        and not is_circuit_skip(r)
    )


def failed_groups(
    groups: Sequence[dict[str, Any]],
    results: Sequence[object],
) -> list[tuple[dict[str, Any], BaseException]]:
    """Return every group whose action raised, with the exception.

    Single owner for the "which groups did not get the action" shape, so
    every federation executor reports its failures the same way.
    """
    return [
        (grp, r)
        for grp, r in zip(groups, results, strict=True)
        if isinstance(r, BaseException)
    ]


def transient_groups(
    groups: Sequence[dict[str, Any]],
    results: Sequence[object],
) -> list[tuple[dict[str, Any], BaseException]]:
    """Return the groups whose action failed for a non-benign reason.

    Benign refusals (the user was never in the chat, the chat is gone)
    are dropped: they are not enforcement failures the operator must act
    on. The shape matches :func:`failed_groups` so both can feed the
    shared applied-summary renderer.
    """
    return [
        (grp, exc)
        for grp, exc in failed_groups(groups, results)
        if not is_benign_telegram_error(exc) and not is_circuit_skip(exc)
    ]


def first_transient_error(results: Sequence[object]) -> BaseException | None:
    """Return the first failure that is neither benign nor permanent, or None.

    Used to attach a representative exception as ``exc_info`` to the
    error-level fan-out summary so the error reporter classifies the
    record by its real type and shows a traceback instead of the
    misleading "[?] Unknown / Needs a code fix" label. Expected Telegram
    refusals (missing rights, unaddressable target, absent participant)
    are real failures for counting, but they are not code incidents and
    must not reach the operator error channel.
    """
    for r in results:
        if (
            isinstance(r, BaseException)
            and not is_benign_telegram_error(r)
            and not is_permanent_telegram_error(r)
            and not is_circuit_skip(r)
        ):
            return r
    return None


def log_fanout_error(
    results: Sequence[object],
    *,
    action: str,
    total: int,
    target_id: int,
) -> int:
    """Log the transient-failure summary and return the transient count.

    Single owner for the error-level fan-out line every federation
    executor emits, so the reporter classifies partial failures by their
    real Telegram type. The per-group warning lines and the applied
    summary stay at each call site because their wording differs per
    action; only this error line is shared. Returns the count from
    :func:`count_transient_errors` for the caller's applied arithmetic.
    """
    failed = count_transient_errors(results)
    if failed:
        reportable = first_transient_error(results)
        if reportable is None:
            # * Missing rights and unaddressable targets are expected group
            # * outcomes. They stay visible in the per-group warnings and the
            # * applied summary, but they are not code incidents.
            log.warning(
                "%s fan-out had %d/%d expected refusals for target=%d",
                action,
                failed,
                total,
                target_id,
            )
        else:
            log.error(
                "%s fan-out had %d/%d transient failures for target=%d",
                action,
                failed,
                total,
                target_id,
                exc_info=reportable,
            )
    return failed


# ─────────────────── Federation enforcement outcome ────────────────── #


@dataclass(frozen=True)
class FanoutOutcome:
    """How one federation-wide enforcement action landed.

    ``applied`` counts the groups that accepted the action. A benign
    Telegram refusal (the user was never in the chat, the chat is gone)
    counts as applied: there was nothing to enforce there. Only a
    transient failure counts against the action, and those groups are
    listed in ``transient`` so the operator can name them.
    """

    total: int
    applied: int
    transient: tuple[tuple[dict[str, Any], BaseException], ...]

    @property
    def failed(self) -> int:
        """The number of groups that did not accept the action."""
        return self.total - self.applied


def summarize_fanout(
    groups: Sequence[dict[str, Any]],
    results: Sequence[object],
    *,
    action: str,
    target_id: int,
) -> FanoutOutcome:
    """Report one federation fan-out and return its outcome.

    Single owner for the reporting every federation executor repeats:
    the per-group warning line, the error-level summary that reaches
    ``LOGS_ERRORS``, and the applied/failed arithmetic the user-facing
    summary is built from. The wording of the user-facing summary stays
    with each action, because every action renders it differently.
    """
    skipped = sum(is_circuit_skip(r) for r in results if isinstance(r, BaseException))
    for grp, exc in failed_groups(groups, results):
        if is_circuit_skip(exc):
            continue
        log.warning(
            "%s enforcement failed for user=%d in group=%s (%d): %s",
            action,
            target_id,
            grp.get("title", ""),
            grp["chat_id"],
            exc,
        )
    transient = transient_groups(groups, results)
    failed = log_fanout_error(
        results, action=action, total=len(groups), target_id=target_id
    )
    return FanoutOutcome(
        total=len(groups),
        # * A slot skipped by an open circuit never reached Telegram, so it is
        # * neither applied nor a failed group.
        applied=len(groups) - failed - skipped,
        transient=tuple(transient),
    )
