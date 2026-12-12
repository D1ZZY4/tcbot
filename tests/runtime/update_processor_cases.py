# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The keyed update processor keeps one conversation ordered.

A conversation handler "heavily relies on
incoming updates being processed one by one", yet the stock
``concurrent_updates=True`` starts every update immediately with no ordering
guarantee. Two taps on the same button could therefore interleave inside a
conversation and lose a state transition.

``KeyedUpdateProcessor`` serialises the updates of one (chat, user) pair and
leaves the rest of the federation concurrent, which is exactly the
granularity the registered conversations use.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

import pytest

from tcbot import cfg
from tcbot.utils.update_processor import KeyedUpdateProcessor, conversation_key


class _FakeChat:
    def __init__(self, chat_id: int) -> None:
        self.id = chat_id


class _FakeUser:
    def __init__(self, user_id: int) -> None:
        self.id = user_id


class _FakeUpdate:
    """Minimal update double carrying only an effective chat and user."""

    def __init__(self, chat_id: int, user_id: int) -> None:
        self._chat = _FakeChat(chat_id)
        self._user = _FakeUser(user_id)

    @property
    def effective_chat(self) -> Any:
        return self._chat

    @property
    def effective_user(self) -> Any:
        return self._user


def test_the_default_cap_follows_the_database_pool() -> None:
    """Sixty-four handlers against a small pool only queue at acquisition."""
    pool = cfg.db_pool_size + cfg.db_max_overflow
    expected = min(64, max(8, 2 * pool))

    assert KeyedUpdateProcessor().max_concurrent_updates == expected
    assert KeyedUpdateProcessor(max_concurrent_updates=3).max_concurrent_updates == 3


def test_the_conversation_key_is_the_chat_and_user_pair() -> None:
    """The key must match the per_chat + per_user conversations."""
    assert conversation_key(_FakeUpdate(100, 42)) == (100, 42)  # type: ignore[arg-type]


def test_updates_of_one_key_run_in_order() -> None:
    """Two updates of the same conversation must not overlap."""
    order: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def _first() -> None:
        order.append("first-start")
        started.set()
        await release.wait()
        order.append("first-end")

    async def _second() -> None:
        order.append("second-start")
        order.append("second-end")

    async def _scenario() -> None:
        processor = KeyedUpdateProcessor()
        update = _FakeUpdate(100, 42)
        first = asyncio.create_task(processor.process_update(update, _first()))
        await started.wait()
        second = asyncio.create_task(processor.process_update(update, _second()))
        await asyncio.sleep(0)
        # * The second update is queued behind the first one.
        assert order == ["first-start"]
        release.set()
        await asyncio.gather(first, second)

    asyncio.run(_scenario())
    assert order == ["first-start", "first-end", "second-start", "second-end"]


def test_updates_of_different_keys_run_concurrently() -> None:
    """Two conversations must still run in parallel."""
    both_started = asyncio.Event()
    started = 0

    async def _handler() -> None:
        nonlocal started
        started += 1
        if started == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=1)

    async def _scenario() -> None:
        processor = KeyedUpdateProcessor()
        await asyncio.gather(
            processor.process_update(_FakeUpdate(100, 42), _handler()),
            processor.process_update(_FakeUpdate(200, 42), _handler()),
        )

    asyncio.run(_scenario())


def test_the_lock_map_does_not_grow() -> None:
    """Finished conversations must release their lock."""
    processor = KeyedUpdateProcessor()

    async def _noop() -> None:
        return None

    async def _scenario() -> None:
        await processor.process_update(_FakeUpdate(100, 42), _noop())
        await processor.process_update(_FakeUpdate(200, 42), _noop())

    asyncio.run(_scenario())
    assert processor.tracked_keys == 0


def test_an_update_without_a_chat_is_processed_directly() -> None:
    """An update outside a conversation must not be blocked or dropped."""
    processor = KeyedUpdateProcessor()
    ran = False

    async def _handler() -> None:
        nonlocal ran
        ran = True

    async def _scenario() -> None:
        await processor.process_update(object(), _handler())

    asyncio.run(_scenario())
    assert ran


def test_a_failing_update_releases_its_lock() -> None:
    """A raising handler must not strand the conversation lock."""
    processor = KeyedUpdateProcessor()

    async def _boom() -> None:
        raise RuntimeError("handler failed")

    async def _scenario() -> None:
        with pytest.raises(RuntimeError):
            await processor.process_update(_FakeUpdate(100, 42), _boom())

    asyncio.run(_scenario())
    assert processor.tracked_keys == 0


def test_a_queued_update_closes_its_coroutine_on_cancellation() -> None:
    """Shutdown must not leave a never-awaited handler coroutine behind."""
    processor = KeyedUpdateProcessor(max_concurrent_updates=1)
    release = asyncio.Event()

    async def _hold() -> None:
        await release.wait()

    queued = _hold()

    async def _scenario() -> None:
        first = asyncio.create_task(
            processor.process_update(_FakeUpdate(100, 42), _hold())
        )
        second = asyncio.create_task(
            processor.process_update(_FakeUpdate(100, 42), queued)
        )
        await asyncio.sleep(0)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        release.set()
        await first

    asyncio.run(_scenario())
    assert inspect.getcoroutinestate(queued) == inspect.CORO_CLOSED


def test_a_burst_on_one_conversation_does_not_starve_the_others() -> None:
    """Updates queued on one conversation must not occupy the global slots.

    A global concurrency slot taken before the per-key lock would make every
    update waiting on a busy
    conversation used to hold a slot. A burst large enough to fill the cap
    then starved every other chat in the federation. The processor takes
    the key lock first, so the cap bounds the handlers that run.
    """
    processor = KeyedUpdateProcessor(max_concurrent_updates=2)
    release = asyncio.Event()
    running = 0
    peak = 0

    async def _slow() -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await release.wait()
        running -= 1

    async def _scenario() -> None:
        busy = _FakeUpdate(100, 42)
        other = _FakeUpdate(200, 99)

        # * Two updates of the busy conversation: the first holds the key
        # * lock, the second waits for it.
        first = asyncio.create_task(processor.process_update(busy, _slow()))
        await asyncio.sleep(0)
        second = asyncio.create_task(processor.process_update(busy, _slow()))
        await asyncio.sleep(0)

        # * An unrelated conversation must still reach its handler while the
        # * busy one is saturated.
        ran = asyncio.Event()

        async def _other_handler() -> None:
            ran.set()

        await asyncio.wait_for(
            processor.process_update(other, _other_handler()), timeout=1
        )
        assert ran.is_set()

        release.set()
        await asyncio.gather(first, second)

    asyncio.run(_scenario())
    assert peak == 1
