# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The send budget must not drop an incident report on a summary failure."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from tcbot.modules.helper.pipelines.errors import report as error_reporter
from tcbot.utils.errors import exceptions


class _FakeBot:
    """Record sends and fail the first one, like a summary hitting a stall."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fail_first = True

    async def send_rich_message(
        self, _chat_id: int, rich_message: Any, **_kwargs: Any
    ) -> None:
        text = rich_message.html
        self.calls.append(text)
        if self.fail_first and len(self.calls) == 1:
            self.fail_first = False
            raise RuntimeError("summary send stalled")
        return object()


@pytest.mark.asyncio
async def test_a_failed_summary_still_ships_the_current_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rollover summary failure does not consume the triggering report."""
    bot = _FakeBot()
    monkeypatch.setattr(error_reporter, "_bot", bot)
    monkeypatch.setattr(error_reporter, "_chat_id", -100)
    monkeypatch.setattr(error_reporter, "_thread_id", None)
    monkeypatch.setattr(error_reporter, "_send_window_start", 0.0)
    monkeypatch.setattr(error_reporter, "_sent_in_window", 0)
    monkeypatch.setattr(error_reporter, "_suppressed_in_window", 3)
    monkeypatch.setattr(error_reporter, "monotonic", lambda: 10_000.0)

    await error_reporter._ship_throttled({"html": "current incident"})

    assert len(bot.calls) == 2
    assert "suppressed" in bot.calls[0]
    assert bot.calls[1] == "current incident"


class _AlwaysFailingBot:
    """Telegram rejects every send, so no report actually ships."""

    def __init__(self) -> None:
        self.attempts = 0

    async def send_rich_message(
        self, _chat_id: int, _rich_message: Any, **_kwargs: Any
    ) -> None:
        self.attempts += 1
        raise RuntimeError("LOG_ERRORS unavailable")


@pytest.mark.asyncio
async def test_a_failed_report_neither_spends_budget_nor_vanishes_from_the_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dropped report must stay visible in the rollover count."""
    bot = _AlwaysFailingBot()
    monkeypatch.setattr(error_reporter, "_bot", bot)
    monkeypatch.setattr(error_reporter, "_chat_id", -100)
    monkeypatch.setattr(error_reporter, "_thread_id", None)
    monkeypatch.setattr(error_reporter, "_send_window_start", 10_000.0)
    monkeypatch.setattr(error_reporter, "_sent_in_window", 0)
    monkeypatch.setattr(error_reporter, "_suppressed_in_window", 0)
    monkeypatch.setattr(error_reporter, "monotonic", lambda: 10_001.0)

    await error_reporter._ship_throttled({"html": "first incident"})
    await error_reporter._ship_throttled({"html": "second incident"})

    assert bot.attempts == 2
    assert error_reporter._sent_in_window == 0
    assert error_reporter._suppressed_in_window == 2


class _FlakyOwnerBot:
    """Reject the first owner DMs, then accept delivery."""

    def __init__(self, fail_times: int) -> None:
        self.fail_times = fail_times
        self.attempts = 0
        self.delivered: list[Any] = []

    async def send_rich_message(
        self, _chat_id: int, rich_message: Any, **_kwargs: Any
    ) -> Any:
        self.attempts += 1
        if self.attempts <= self.fail_times:
            raise RuntimeError("owner DM unavailable")
        self.delivered.append(rich_message)
        return object()


@pytest.mark.asyncio
async def test_failed_owner_dms_do_not_burn_the_hourly_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An infra alert must still reach the owner after a transient DM outage."""
    bot = _FlakyOwnerBot(3)
    clock = [1000.0]
    monkeypatch.setattr(error_reporter, "_bot", bot)
    monkeypatch.setattr(error_reporter, "_owner_id", 42)
    # * An earlier test may have attached an error channel. With a channel set,
    # * a failed owner DM falls back to it and spends an extra attempt on this
    # * same bot double. Pin the absent channel so the budget assertion is about
    # * owner DMs only, independent of test order.
    monkeypatch.setattr(error_reporter, "_chat_id", 0)
    monkeypatch.setattr(error_reporter, "monotonic", lambda: clock[0])
    error_reporter._recent.clear()
    error_reporter._owner_sent.clear()
    exc = exceptions.PollingConflictError("another process is polling")
    fp = error_reporter._fingerprint_exc(exc)
    try:
        for _ in range(3):
            clock[0] += 31
            await error_reporter.report_exc(exc)
        assert bot.attempts == 3
        assert fp not in error_reporter._owner_sent

        clock[0] += 31
        await error_reporter.report_exc(exc)
        assert bot.attempts == 4
        assert len(bot.delivered) == 1
        assert error_reporter._owner_sent[fp][1] == 1

        for _ in range(2):
            clock[0] += 31
            await error_reporter.report_exc(exc)
        clock[0] += 31
        await error_reporter.report_exc(exc)
        assert bot.attempts == 6
        assert error_reporter._owner_sent[fp][1] == 3
    finally:
        error_reporter._recent.clear()
        error_reporter._owner_sent.clear()


class _GatedBot:
    """Hold the first send open so a second report reaches the budget gate."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def send_rich_message(
        self, _chat_id: int, _rich_message: Any, **_kwargs: Any
    ) -> None:
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        return object()


@pytest.mark.asyncio
async def test_concurrent_reports_reserve_one_slot_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two overlapping senders cannot both claim the last free budget slot."""
    bot = _GatedBot()
    monkeypatch.setattr(error_reporter, "_bot", bot)
    monkeypatch.setattr(error_reporter, "_chat_id", -100)
    monkeypatch.setattr(error_reporter, "_thread_id", None)
    monkeypatch.setattr(error_reporter, "_send_window_start", 10_000.0)
    monkeypatch.setattr(error_reporter, "_sent_in_window", 19)
    monkeypatch.setattr(error_reporter, "_suppressed_in_window", 0)
    monkeypatch.setattr(error_reporter, "monotonic", lambda: 10_001.0)

    first = asyncio.create_task(error_reporter._ship_throttled({"html": "first"}))
    await asyncio.wait_for(bot.entered.wait(), timeout=1)
    second = asyncio.create_task(error_reporter._ship_throttled({"html": "second"}))
    for _ in range(10):
        await asyncio.sleep(0)
    assert bot.calls == 1

    bot.release.set()
    await asyncio.gather(first, second)
    assert bot.calls == 1
    assert error_reporter._sent_in_window == 20
    assert error_reporter._suppressed_in_window == 1


@pytest.mark.asyncio
async def test_failed_summary_restores_its_suppressed_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed rollover send keeps the incident count it was reporting."""
    bot = _FakeBot()
    monkeypatch.setattr(error_reporter, "_bot", bot)
    monkeypatch.setattr(error_reporter, "_chat_id", -100)
    monkeypatch.setattr(error_reporter, "_thread_id", None)
    monkeypatch.setattr(error_reporter, "_send_window_start", 0.0)
    monkeypatch.setattr(error_reporter, "_sent_in_window", 0)
    monkeypatch.setattr(error_reporter, "_suppressed_in_window", 3)
    monkeypatch.setattr(error_reporter, "monotonic", lambda: 10_000.0)

    await error_reporter._ship_throttled({"html": "current incident"})

    assert len(bot.calls) == 2
    assert bot.calls[1] == "current incident"
    assert error_reporter._sent_in_window == 1
    assert error_reporter._suppressed_in_window == 3


class _StallingBot:
    """Fail the first send only after a second window has already started."""

    def __init__(self) -> None:
        self.first_started = asyncio.Event()
        self.release_first = asyncio.Event()
        self.calls = 0

    async def send_rich_message(
        self, _chat_id: int, _rich_message: Any, **_kwargs: Any
    ) -> Any:
        self.calls += 1
        if self.calls == 1:
            self.first_started.set()
            await self.release_first.wait()
            raise RuntimeError("send failed after rollover")
        return object()


@pytest.mark.asyncio
async def test_a_failed_send_does_not_refund_the_next_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late failure must not decrement a different window's counter."""
    bot = _StallingBot()
    clock = [10_001.0]
    monkeypatch.setattr(error_reporter, "_bot", bot)
    monkeypatch.setattr(error_reporter, "_chat_id", -100)
    monkeypatch.setattr(error_reporter, "_thread_id", None)
    monkeypatch.setattr(error_reporter, "_send_window_start", 10_000.0)
    monkeypatch.setattr(error_reporter, "_sent_in_window", 0)
    monkeypatch.setattr(error_reporter, "_suppressed_in_window", 0)
    monkeypatch.setattr(error_reporter, "monotonic", lambda: clock[0])

    first = asyncio.create_task(error_reporter._ship_throttled({"html": "first"}))
    await asyncio.wait_for(bot.first_started.wait(), timeout=1)
    clock[0] = 10_070.0
    await error_reporter._ship_throttled({"html": "second"})
    bot.release_first.set()
    await first

    assert bot.calls == 2
    assert error_reporter._sent_in_window == 1
    assert error_reporter._suppressed_in_window == 1


def test_a_record_during_loop_shutdown_is_counted_not_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker-thread record with no usable loop must reach the rollover count."""
    monkeypatch.setattr(error_reporter, "_bot", object())
    monkeypatch.setattr(error_reporter, "_loop", None)
    monkeypatch.setattr(error_reporter, "_suppressed_in_window", 0)
    error_reporter._recent.clear()
    record = logging.LogRecord(
        "test", logging.ERROR, "x.py", 1, "late failure", (), None
    )

    error_reporter._schedule_record(record)

    assert error_reporter._suppressed_in_window == 1
    assert error_reporter._recent == {}
