# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Bounded concurrency dispatcher for multi-group Telegram and database work."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import weakref
from typing import TYPE_CHECKING, Any

from pyrogram.errors import (
    FrozenMethodInvalid,
    OffsetPeerIdInvalid,
    ReplyMessageIdInvalid,
    UserIsBot,
)

from tcbot.utils import circuit_breaker as _cb
from tcbot.utils.errors.exceptions import (
    TRANSPORT_TIMEOUT_ERRORS,
    UnresolvableTarget,
    is_api_refusal,
    is_bad_request,
    is_global_auth_death,
    is_local_peer_miss_or_pagination,
    is_rate_limit,
    is_unauthorized,
)
from tcbot.utils.logger import get_logger
from tcbot.utils.transport import TELEGRAM_ACTION_TIMEOUT

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Iterable, Sequence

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


# * Same process-wide ownership as the Telegram gate: the per-call semaphore
# * alone let two panels each run a full burst against one connection pool.
_db_gates: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _db_gate() -> asyncio.Semaphore:
    """Return the process-wide database burst gate for this event loop."""
    loop = asyncio.get_running_loop()
    gate = _db_gates.get(loop)
    if gate is None:
        gate = asyncio.Semaphore(database_burst_limit())
        _db_gates[loop] = gate
    return gate


# * Marks a pool result slot that no worker has filled yet. A dedicated
# * sentinel is required because a slot may legitimately return None.
_UNSET: Any = object()


async def _run_pooled[T](
    coros: Sequence[Awaitable[T]],
    width: int,
    slot: Callable[[Awaitable[T]], Coroutine[Any, Any, T | BaseException]],
    started: set[int],
) -> list[T | BaseException]:
    """Run slots through a fixed worker pool pulling indices from ``coros``.

    A fixed pool (rather than awaited batches) keeps every slot busy: one
    slow call no longer idles the remaining slots until its batch finishes.
    Task creation stays bounded by ``width`` workers plus one child task per
    in-flight slot, never by the input size. Results are written by input
    index, so ordering is stable regardless of completion order.

    Cancellation contract: cancelling the pool cancels the in-flight slot,
    shield-joins its unwind, closes never-started coroutines, and then
    propagates. A slot that is cancelled on its own (its inner deadline)
    is recorded as result data and the pool keeps pulling, matching the
    per-slot ``CancelledError`` data contract the callers settle with
    :func:`throw_if_cancelled`.
    """
    results: list[Any] = [_UNSET] * len(coros)
    cursor = 0

    async def _worker() -> None:
        nonlocal cursor
        loop = asyncio.get_running_loop()
        while cursor < len(coros):
            # * No await between read and increment: the pull is atomic.
            index = cursor
            cursor += 1
            child = loop.create_task(slot(coros[index]))
            try:
                results[index] = await asyncio.shield(child)
            except asyncio.CancelledError as exc:
                # * A done child is not proof that the slot cancelled itself:
                # * the pool may be cancelled just after the child completed.
                # * Only a worker that was not cancelled may treat it as data,
                # * otherwise the swallowed cancellation lets the pool run the
                # * rest of the workload during shutdown.
                current = asyncio.current_task()
                if child.done() and not (current is not None and current.cancelling()):
                    # * The slot itself was cancelled; its outcome is data.
                    results[index] = exc
                    continue
                # * The pool task was cancelled while the slot runs: cancel
                # * the slot and shield-join its unwind before propagating.
                child.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.shield(asyncio.gather(child, return_exceptions=True))
                raise

    workers = [
        asyncio.get_running_loop().create_task(_worker())
        for _ in range(min(width, len(coros)))
    ]
    try:
        await asyncio.gather(*workers, return_exceptions=True)
    except asyncio.CancelledError:
        for worker in workers:
            worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.shield(asyncio.gather(*workers, return_exceptions=True))
        for coro in coros:
            if id(coro) not in started and inspect.iscoroutine(coro):
                coro.close()
        raise
    settled: list[T | BaseException] = []
    for result in results:
        if result is _UNSET:  # pragma: no cover - pool fills every index
            raise RuntimeError("dispatcher pool left a slot unsettled")
        settled.append(result)
    return settled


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
    "BANNED_RIGHTS_INVALID",  # the rights object itself is refused; retrying cannot fix it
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
    probe_token: int = 0,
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
    if probe_reserved and len(coros) > 1:
        # * A delegated probe may be settled by exactly one slot. Enforcing
        # * the contract here keeps a future caller from closing and
        # * reopening the circuit through several slots at once.
        raise ValueError("fan_out(probe_reserved=True) accepts exactly one coroutine")
    if not coros:
        if probe_reserved:
            # * No slot will settle a probe reserved for an empty fan-out.
            if probe_token:
                _cb.telegram.release_probe(probe_token=probe_token)
            else:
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
            # * an admission-reserved slot owns no probe at all. Ownership is
            # * the token minted at acquisition, never a boolean derived
            # * from a state read beside the acquisition.
            token = probe_token if probe_reserved else 0
            slot_acquired = False
            if not (probe_reserved or admission_reserved):
                admitted, token = _cb.telegram.try_acquire_owned()
                if not admitted:
                    skipped = thunk()
                    if inspect.iscoroutine(skipped):
                        skipped.close()
                    return _cb.CircuitOpenError(
                        "Telegram circuit is OPEN; call skipped."
                    )
                slot_acquired = token != 0
            started.add(id(coro))
            # * A delegated probe reserved through the legacy boolean path
            # * (no token) settles through the active token; token callers
            # * settle only their own.
            legacy_delegated = probe_reserved and token == 0
            try:
                result = await thunk()
                _cb.telegram.record_success(
                    probe_token=token, owns_probe=legacy_delegated
                )
                return result
            except _FANOUT_TIMEOUTS as exc:
                # * Callers bound individual deliveries with asyncio.timeout,
                # * and the client raises its own deadline errors. Both are
                # * transport stalls and have to count against the circuit.
                _cb.telegram.record_failure(
                    exc, probe_token=token, owns_probe=legacy_delegated
                )
                log.debug("fan_out: timeout (counted against circuit): %s", exc)
                return exc
            except OSError as exc:
                # ! CRITICAL: a 400 is an API refusal (user not in chat, chat
                # ! gone), never congestion. Kurigram reports refusals as
                # ! RPCError, not OSError, so none reach this branch. Counting
                # ! refusals tripped the breaker after five consecutive ones
                # ! and skipped the remaining groups unenforced.
                _cb.telegram.record_failure(
                    exc, probe_token=token, owns_probe=legacy_delegated
                )
                log.debug("fan_out: network error (counted against circuit): %s", exc)
                return exc
            except asyncio.CancelledError:
                if slot_acquired and token:
                    # ! CRITICAL: only the acquirer may release the probe on
                    # * cancellation. A delegated one stays with its caller,
                    # * which settles it in its own finally.
                    _cb.telegram.release_probe(probe_token=token)
                raise
            except Exception as exc:
                # * Only a real API refusal proves the service answered, so
                # * only it may close a HALF_OPEN probe. Flood answers and
                # * local programming errors release the probe without
                # * declaring the transport healthy.
                _cb.telegram.release_probe(
                    reached_service=is_api_refusal(exc)
                    and not is_rate_limit(exc)
                    and not is_global_auth_death(exc)
                    and not is_local_peer_miss_or_pagination(exc),
                    probe_token=token if token else None,
                    owns_probe=legacy_delegated,
                )
                log.debug(
                    "fan_out: coroutine failed (not counted against circuit): %s", exc
                )
                return exc

    # * Slots run through a fixed worker pool: task count follows the
    # * concurrency budget, and a slow slot no longer idles the free ones
    # * until a whole batch finishes.
    results = await _run_pooled(
        coros,
        max_concurrent,
        lambda c: _slot(lambda: c, c),
        started,
    )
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

    ! CRITICAL: slots must not call ``gather_bounded`` recursively. The
    process-wide gate they hold would starve the inner burst until the
    outer slots finish, which can never happen.
    """
    if not coros:
        return []

    if max_concurrent is None:
        max_concurrent = database_burst_limit()
    if max_concurrent < 1:
        max_concurrent = 1

    sem = asyncio.Semaphore(max_concurrent)
    gate = _db_gate()
    # * Coroutine identities whose slot actually started the call. A slot
    # * still waiting on the semaphore never awaited its coroutine, so a
    # * cancellation of the whole burst must close those to avoid
    # * "coroutine was never awaited" leaks.
    started: set[int] = set()

    async def _slot(coro: Awaitable[T]) -> T | BaseException:
        async with sem, gate:
            started.add(id(coro))
            try:
                return await coro
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return exc

    results = await _run_pooled(coros, max_concurrent, _slot, started)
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
    # ! CRITICAL: a local peer miss never reached Telegram and must stay a
    # ! reportable defect, exactly as the benign/permanent classifiers treat
    # ! it. One owner decides local misses for every classifier.
    if is_local_peer_miss_or_pagination(exc):
        return False
    # * These two RPC names contain a gone-target marker as a substring but
    # * describe a bad reply-to id or an invalid pagination peer, not a dead
    # * edit target. Type checks beat normalized text for those exact classes.
    # * CHANNEL_INVALID deliberately stays gone here while enforcement
    # * records it as a permanent failure: an edit target that no longer
    # * exists is benign for the edit caller, a visible terminal outcome for
    # * the delivery ledger.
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
    # * Global auth death is never a permanent delivery failure: the worker
    # * parks the shared session and defers, so attempts survive for the
    # * restart that re-logs in. Checked before is_unauthorized, whose 401
    # * family it subsumes.
    if is_global_auth_death(exc):
        return False
    # * A revoked token or a frozen account cannot recover by retrying the
    # * same call: both are terminal configuration/account states.
    if is_unauthorized(exc) or isinstance(exc, FrozenMethodInvalid):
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
