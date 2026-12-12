# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Fan-out failure classification and counting."""

from __future__ import annotations

import asyncio
import inspect

import pytest
from pyrogram.errors import (
    AuthKeyDuplicated,
    AuthKeyUnregistered,
    BadRequest,
    Forbidden,
    OffsetPeerIdInvalid,
    PeerIdInvalid,
    ReplyMessageIdInvalid,
    SessionRevoked,
    Timedout,
    Unauthorized,
    UserIsBot,
)
from pyrogram.raw.types import RpcError
from pyrogram.session.session import AuthKeyNotFound

from tcbot.modules.helper.menus.replies import applied_summary
from tcbot.utils import circuit_breaker as _cb
from tcbot.utils.dispatch import (
    count_transient_errors,
    database_burst_limit,
    fan_out,
    gather_bounded,
    is_benign_telegram_error,
    is_edit_target_gone_error,
    is_permanent_telegram_error,
)
from tcbot.utils.errors.classify import _classify
from tcbot.utils.errors.exceptions import (
    is_global_auth_death,
    matches_expected_refusal_token,
)


def test_benign_patterns_recognized() -> None:
    assert is_benign_telegram_error(BadRequest("USER_NOT_PARTICIPANT")) is True
    assert is_benign_telegram_error(BadRequest("CHAT_NOT_FOUND")) is True


def test_a_deleted_target_is_a_no_op() -> None:
    """A deactivated account cannot be banned again, so no retry can help."""
    assert is_benign_telegram_error(BadRequest("INPUT_USER_DEACTIVATED")) is True


def test_missing_admin_rights_is_not_benign() -> None:
    """A demoted bot did not enforce anything, so it is not a no-op."""
    assert is_benign_telegram_error(BadRequest("CHAT_ADMIN_REQUIRED")) is False
    assert is_permanent_telegram_error(BadRequest("CHAT_ADMIN_REQUIRED")) is True


def test_a_lost_membership_is_permanent() -> None:
    assert is_permanent_telegram_error(Forbidden("Bot was kicked from the group chat"))
    assert is_permanent_telegram_error(BadRequest("CHAT_WRITE_FORBIDDEN"))
    assert is_permanent_telegram_error(TimeoutError("slow")) is False
    assert is_permanent_telegram_error(BadRequest("USER_NOT_PARTICIPANT")) is False


def test_applied_summary_does_not_count_a_pending_group_as_done() -> None:
    """A run that has not answered yet is reported as progress, not success."""
    line = applied_summary(
        "en-US",
        "banning.applied",
        total=2,
        failed=0,
        pending=1,
        transient=(),
    )

    assert "1/2" in line
    assert "awaiting delivery" in line


def test_real_rpc_names_do_not_collide_with_benign_markers() -> None:
    """Normalized substrings must not turn a bad peer into a no-op."""
    assert is_benign_telegram_error(OffsetPeerIdInvalid()) is False
    assert is_benign_telegram_error(UserIsBot()) is True
    assert is_edit_target_gone_error(OffsetPeerIdInvalid()) is False
    assert is_edit_target_gone_error(ReplyMessageIdInvalid()) is False
    assert is_edit_target_gone_error(BadRequest("MESSAGE_EDIT_TIME_EXPIRED")) is True


def test_a_local_peer_resolution_failure_is_not_a_no_op() -> None:
    """A missing access hash means Telegram never received the action."""
    local = PeerIdInvalid()
    assert local.raw is None
    assert is_benign_telegram_error(local) is False


def test_terminal_edit_banned_refusals_are_permanent() -> None:
    """A target admin, lost channel, and invalid channel cannot recover."""
    for message in (
        "USER_ADMIN_INVALID",
        "CHANNEL_PRIVATE",
        "CHANNEL_INVALID",
    ):
        assert is_permanent_telegram_error(BadRequest(message)) is True, message


def test_pagination_and_local_miss_are_not_expected_refusals() -> None:
    """Only real server refusals are permanent operational outcomes."""
    offset = OffsetPeerIdInvalid()
    local = PeerIdInvalid()
    assert is_permanent_telegram_error(offset) is False
    assert is_permanent_telegram_error(local) is False
    assert matches_expected_refusal_token(str(offset)) is False
    assert is_benign_telegram_error(local) is False


def test_a_marker_in_unrelated_prose_is_not_an_expected_refusal() -> None:
    """A code bug that merely mentions a marker must stay reportable."""
    assert matches_expected_refusal_token("USER_NOT_FOUND: config key missing") is False
    assert (
        matches_expected_refusal_token(
            "Telegram says: [400 CHAT_WRITE_FORBIDDEN] - no posting rights"
        )
        is True
    )


def test_a_server_peer_refusal_is_a_terminal_failure() -> None:
    """Telegram cannot address the target, so the action did not land."""
    server = PeerIdInvalid(
        raw_error=RpcError(error_code=400, error_message="PEER_ID_INVALID")
    )
    assert server.raw is not None
    assert is_benign_telegram_error(server) is False
    assert is_permanent_telegram_error(server) is True


def test_an_expected_refusal_detail_is_recognized_for_report_severity() -> None:
    """Stored Telegram outcomes are expected, not code incidents."""
    assert (
        matches_expected_refusal_token(
            "Telegram says: [400 PEER_ID_INVALID] - the peer is invalid"
        )
        is True
    )
    assert (
        matches_expected_refusal_token(
            "Telegram says: [400 CHAT_ADMIN_REQUIRED] - not an admin"
        )
        is True
    )
    assert matches_expected_refusal_token("unexpected database failure") is False
    assert matches_expected_refusal_token(None) is False


def test_human_readable_refusal_recognized() -> None:
    assert is_benign_telegram_error(BadRequest("User not participant")) is True


def test_unknown_and_non_request_errors_not_benign() -> None:
    assert is_benign_telegram_error(BadRequest("something else entirely")) is False
    assert is_benign_telegram_error(TimeoutError("slow")) is False
    assert is_benign_telegram_error(Forbidden("denied")) is False
    assert is_benign_telegram_error(ValueError("x")) is False


def test_count_transient_errors_excludes_benign_refusals() -> None:
    results = [
        BadRequest("USER_NOT_PARTICIPANT"),
        1,
        BadRequest("other"),
        TimeoutError("t"),
    ]
    assert count_transient_errors(results) == 2


def test_fan_out_returns_regular_errors_as_data() -> None:
    async def _ok() -> str:
        return "ok"

    async def _fail() -> str:
        raise BadRequest("other")

    results = asyncio.run(fan_out([_ok(), _fail()]))
    assert results[0] == "ok"
    assert isinstance(results[1], BadRequest)


def test_fan_out_propagates_cancellation() -> None:
    async def _cancelled() -> str:
        raise asyncio.CancelledError

    async def _main() -> None:
        await fan_out([_cancelled()])

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_main())


def test_a_cancelled_slot_does_not_release_another_callers_probe() -> None:
    """A slot admitted before the claim owns no recovery probe to release.

    HALF_OPEN admits one probe at a time. A cancelled slot says nothing about
    Telegram health, so clearing the flag would let a second probe run beside
    the caller that actually reserved it.
    """

    async def _pending() -> str:
        await asyncio.sleep(5)
        return "ok"

    async def _main() -> None:
        task = asyncio.create_task(fan_out([_pending()], admission_reserved=True))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    _cb.telegram.reset()
    _cb.telegram._state = _cb.CircuitState.HALF_OPEN
    try:
        assert _cb.telegram.try_acquire() is True
        asyncio.run(_main())
        assert _cb.telegram._half_open_probe_in_flight is True
    finally:
        _cb.telegram.reset()


def test_fan_out_counts_a_wrapper_timeout_against_the_circuit() -> None:
    """A caller-side timeout is a transport stall, not a service response."""

    async def _timeout() -> str:
        raise TimeoutError("delivery exceeded its bound")

    _cb.telegram.reset()
    before = _cb.telegram._failure_count
    try:
        results = asyncio.run(fan_out([_timeout()]))
        assert isinstance(results[0], TimeoutError)
        assert _cb.telegram._failure_count == before + 1
    finally:
        _cb.telegram.reset()


def test_fan_out_counts_a_client_rpc_timeout_against_the_circuit() -> None:
    """Kurigram deadlines are transport stalls, not service answers.

    The client raises Timedout as an RPCError rather than a builtin
    TimeoutError. Treating it as an answer would close a HALF_OPEN probe and
    admit a fresh flood while Telegram is still stalling.
    """

    async def _timeout() -> str:
        raise Timedout("telemetry.timeout")

    _cb.telegram.reset()
    _cb.telegram._state = _cb.CircuitState.HALF_OPEN
    try:
        assert _cb.telegram.try_acquire() is True
        results = asyncio.run(fan_out([_timeout()], probe_reserved=True))
        assert isinstance(results[0], Timedout)
        assert _cb.telegram.state is _cb.CircuitState.OPEN
        assert _cb.telegram._failure_count == 1
    finally:
        _cb.telegram.reset()


def test_fan_out_counts_a_network_error_but_not_a_service_refusal() -> None:
    """Only a transport failure counts against the breaker; a 403 does not."""

    async def _network() -> str:
        raise OSError("connection reset")

    async def _forbidden() -> str:
        raise Forbidden("denied")

    _cb.telegram.reset()
    before = _cb.telegram._failure_count
    try:
        results = asyncio.run(fan_out([_network(), _forbidden()]))
        assert isinstance(results[0], OSError)
        assert isinstance(results[1], Forbidden)
        assert _cb.telegram._failure_count == before + 1
        assert _cb.telegram.state is _cb.CircuitState.CLOSED
    finally:
        _cb.telegram.reset()


def test_a_reserved_probe_lets_its_call_through_and_blocks_others() -> None:
    """A reserved HALF_OPEN probe must not be rejected by its own fan-out."""

    async def _work() -> str:
        return "ok"

    async def _other() -> str:
        raise AssertionError("a second probe must not run")

    _cb.telegram.reset()
    _cb.telegram._state = _cb.CircuitState.HALF_OPEN
    try:
        assert _cb.telegram.try_acquire() is True
        blocked = asyncio.run(fan_out([_other()]))
        assert isinstance(blocked[0], _cb.CircuitOpenError)
        results = asyncio.run(fan_out([_work()], probe_reserved=True))
        assert results == ["ok"]
        assert _cb.telegram.state is _cb.CircuitState.CLOSED
    finally:
        _cb.telegram.reset()


def test_gather_bounded_empty_input() -> None:
    assert asyncio.run(gather_bounded([])) == []


def test_gather_bounded_returns_errors_as_data_in_order() -> None:
    async def _ok(v: int) -> int:
        return v

    async def _fail() -> int:
        raise ValueError("boom")

    results = asyncio.run(gather_bounded([_ok(1), _fail(), _ok(3)]))
    assert results[0] == 1
    assert isinstance(results[1], ValueError)
    assert results[2] == 3


def test_gather_bounded_propagates_cancellation() -> None:
    async def _cancelled() -> int:
        raise asyncio.CancelledError

    async def _main() -> None:
        await gather_bounded([_cancelled()])

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_main())


def test_gather_bounded_closes_coroutines_that_never_started() -> None:
    """A cancelled burst must not leak the coroutines still waiting for a slot.

    The global cap admits one slot at a time, so the coroutines behind it
    were never awaited. Leaving them open holds whatever they captured and
    prints "coroutine was never awaited" at collection time.
    """

    async def _slow() -> int:
        await asyncio.sleep(5)
        return 1

    coros = [_slow(), _slow(), _slow()]

    async def _main() -> None:
        task = asyncio.create_task(gather_bounded(coros, max_concurrent=1))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_main())

    assert [inspect.getcoroutinestate(coro) for coro in coros] == [
        inspect.CORO_CLOSED,
        inspect.CORO_CLOSED,
        inspect.CORO_CLOSED,
    ]


def test_a_cancelled_pool_stops_instead_of_running_the_rest() -> None:
    """A pool cancellation that races a slot completion still stops the pool.

    The worker used to treat a done child as "the slot cancelled itself" even
    when the worker itself was cancelled, swallowing the cancellation and
    running every remaining coroutine during shutdown.
    """

    async def _main() -> None:
        started = asyncio.Event()
        gate = asyncio.Event()
        ran: list[int] = []

        async def _first() -> int:
            started.set()
            await gate.wait()
            return 1

        async def _second() -> int:
            ran.append(2)
            return 2

        pool = asyncio.create_task(
            gather_bounded([_first(), _second()], max_concurrent=1)
        )
        await started.wait()
        # * Wake the child first, then cancel the pool: the child completes in
        # * the same iteration the cancellation is delivered.
        gate.set()
        pool.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pool
        assert ran == []

    asyncio.run(_main())


def test_gather_bounded_caps_concurrency() -> None:
    in_flight = 0
    peak = 0

    async def _work() -> int:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return 1

    async def _main() -> list[int | BaseException]:
        return await gather_bounded([_work() for _ in range(20)], max_concurrent=3)

    assert asyncio.run(_main()) == [1] * 20
    assert peak == 3


def test_gather_bounded_does_not_idle_behind_a_slow_slot() -> None:
    """A free worker pulls the next slot instead of waiting out the batch.

    Slot 2 must finish before the slow slot 0: with awaited batches it
    could only start after slot 0 ended, wasting the idle slot.
    """
    finished: list[int] = []

    async def _slow() -> int:
        await asyncio.sleep(0.3)
        finished.append(0)
        return 0

    async def _fast(index: int) -> int:
        await asyncio.sleep(0.01)
        finished.append(index)
        return index

    coros = [_slow(), *[_fast(i) for i in range(1, 6)]]
    results = asyncio.run(gather_bounded(coros, max_concurrent=2))

    assert results == list(range(6))
    assert finished.index(2) < finished.index(0)


def test_database_burst_limit_stays_inside_the_pool() -> None:
    """The database budget is derived from the pool, not the Telegram cap."""
    limit = database_burst_limit()
    assert 1 <= limit <= 5


def test_gather_bounded_defaults_to_the_database_budget() -> None:
    """A caller that supplies no limit must still not oversubscribe the pool."""
    in_flight = 0
    peak = 0
    expected = database_burst_limit()

    async def _work() -> int:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.005)
        in_flight -= 1
        return 1

    async def _main() -> list[int | BaseException]:
        return await gather_bounded([_work() for _ in range(20)])

    assert asyncio.run(_main()) == [1] * 20
    assert peak == min(20, expected)


def test_fan_out_caps_concurrency_and_keeps_order() -> None:
    in_flight = 0
    peak = 0

    async def _work(index: int) -> int:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return index

    async def _main() -> list[int | BaseException]:
        return await fan_out([_work(i) for i in range(20)], max_concurrent=3)

    assert asyncio.run(_main()) == list(range(20))
    assert peak == 3


def test_fan_out_shares_one_process_wide_gate_across_calls() -> None:
    """Two concurrent fan-outs must not each admit the full Telegram ceiling."""
    in_flight = 0
    peak = 0

    async def _work() -> int:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1
        return 1

    async def _main() -> None:
        await asyncio.gather(
            fan_out([_work() for _ in range(20)]),
            fan_out([_work() for _ in range(20)]),
        )

    asyncio.run(_main())
    assert peak == 10


def test_gather_bounded_shares_one_process_wide_gate_across_calls() -> None:
    """Two concurrent bursts must not each admit the full database budget."""
    in_flight = 0
    peak = 0
    expected = database_burst_limit()

    async def _work() -> int:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1
        return 1

    async def _main() -> None:
        await asyncio.gather(
            gather_bounded([_work() for _ in range(20)]),
            gather_bounded([_work() for _ in range(20)]),
        )

    asyncio.run(_main())
    assert peak == expected


def test_fan_out_rejects_multi_slot_probe_delegation() -> None:
    """A delegated probe may be settled by exactly one slot, and only one."""

    async def _work() -> int:
        return 1

    coros = [_work(), _work()]
    try:
        with pytest.raises(ValueError, match="exactly one coroutine"):
            asyncio.run(fan_out(coros, probe_reserved=True))
    finally:
        for coro in coros:
            coro.close()


def test_global_auth_death_is_never_a_permanent_failure() -> None:
    """A dead shared session parks and defers; it must not burn attempts."""
    deaths: list[BaseException] = [
        AuthKeyDuplicated("x"),
        AuthKeyUnregistered("x"),
        SessionRevoked("x"),
        Unauthorized("x"),
        AuthKeyNotFound("x"),
    ]
    for exc in deaths:
        assert is_global_auth_death(exc) is True, exc
        assert is_permanent_telegram_error(exc) is False, exc
        assert is_benign_telegram_error(exc) is False, exc
    assert is_global_auth_death(BadRequest("PEER_ID_INVALID")) is False
    assert _classify(Unauthorized("x")).startswith("[~] MTProto Auth")
