# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The measured workloads: service-free hot paths of the application.

Only in-process work is measured: rich payload assembly, catalog rendering,
text width, the in-memory cache layer, the bounded dispatchers, and the
database admission boundary with a trivial operation. No case contacts
Telegram, PostgreSQL, or Redis: the package initializer installs hermetic
environment defaults before ``tcbot`` is imported, so a run cannot reach a
configured deployment even when ``config.env`` holds real credentials.
"""

from __future__ import annotations

import asyncio
import itertools

from benchmarks.measure import AsyncCase, SyncCase
from tcbot import cfg
from tcbot.database.cache.twolevel import TwoLevelCache
from tcbot.database.engine import db_call, try_db_call
from tcbot.modules.helper.rich.block import blocks, text_message
from tcbot.modules.helper.rich.button import mention_button
from tcbot.modules.helper.rich.formats import code, paragraph
from tcbot.modules.helper.rich.table import TableCell, table, table_cell
from tcbot.utils.dispatch import database_burst_limit, fan_out, gather_bounded
from tcbot.utils.i18n import ensure_loaded, t
from tcbot.utils.text import display_width, truncate


def _fragment() -> str:
    """Return a representative multiline rendered fragment.

    The shape mirrors a help section and a moderation notice: a title, a
    paragraph, a bullet run, a numbered run, and command code spans.
    """
    lines = [
        "Moderation overview",
        "A federation-wide action applies to every connected group.",
        f"Run {code('/tcban')} {code('/tcb')} from the main group.",
    ]
    lines.extend(f"- connected group {index}" for index in range(1, 8))
    lines.extend(f"{index}. step {index}" for index in range(1, 8))
    lines.append(paragraph("Done."))
    return "\n".join(lines)


def _table_rows() -> list[list[str | TableCell]]:
    """Return a compact eight-row table with mixed cell kinds."""
    return [
        [
            table_cell(f"User {index}", raw=True),
            table_cell(f"<code>{1000 + index}</code>", raw=True),
            f"reason {index}",
            f"2026-12-{index:02d}",
        ]
        for index in range(1, 9)
    ]


async def _immediate() -> int:
    """Return at once, so the database case measures only our own boundary."""
    return 1


async def _noop() -> None:
    """Return at once, so the fan-out case measures only scheduling."""


def sync_cases() -> list[SyncCase]:
    """Build the synchronous cases against real application helpers."""
    ensure_loaded()
    fragment = _fragment()
    headers = ["User", "ID", "Reason", "Date"]
    rows = _table_rows()
    cache: TwoLevelCache[str] = TwoLevelCache(
        memory_ttl=60.0, redis_ttl=90.0, redis_prefix="bench"
    )
    # * L1 only: the cache case must not enqueue a Redis write outside a loop.
    cache.put_local(7, "admin")
    wide = "漢字かな交じり文🙂" * 40
    ascii_text = "the quick brown fox jumps over the lazy dog " * 5
    return [
        SyncCase("rich: blocks() over a 20-line fragment", lambda: blocks(fragment)),
        SyncCase("rich: text_message() payload", lambda: text_message(fragment)),
        SyncCase(
            "rich: table() 8 rows x 4 columns",
            lambda: table(headers, rows, compact=True, striped=True),
        ),
        SyncCase(
            "rich: mention_button()",
            lambda: mention_button(42, "Ann", username="ann"),
        ),
        SyncCase("i18n: t() render en-US", lambda: t("banning.help.overview", "en-US")),
        SyncCase("text: display_width() ASCII", lambda: display_width(ascii_text)),
        SyncCase("text: truncate() ASCII", lambda: truncate(ascii_text, 80)),
        SyncCase("text: display_width() CJK+emoji", lambda: display_width(wide)),
        SyncCase("text: truncate() CJK+emoji", lambda: truncate(wide, 80)),
        SyncCase("cache: L1 hit", lambda: cache.get(7)),
    ]


def async_cases() -> list[AsyncCase]:
    """Build the asynchronous cases against real application helpers.

    The contended cases are bursts, not single calls: one op creates fresh
    Events and tasks, runs the contention to completion, and tears down in
    ``finally`` so no task survives into the next sample. Reported times
    are per burst divided by the iteration count, so they read as burst
    rates next to the uncontended cases, never as per-call tail latency.
    Assertions inside an op fail the run loudly when a gate invariant
    breaks instead of producing a plausible number.
    """
    cache: TwoLevelCache[str] = TwoLevelCache(
        memory_ttl=60.0, redis_ttl=90.0, redis_prefix="bench-async"
    )
    keys = itertools.count()

    async def _fan() -> list[object]:
        return await fan_out([_noop() for _ in range(20)])

    async def _db() -> int:
        return await db_call(_immediate)

    async def _db_contended() -> int:
        gate_size = max(1, cfg.db_pool_size + cfg.db_max_overflow)
        release = asyncio.Event()
        admitted = 0
        all_admitted = asyncio.Event()

        async def _hold() -> int:
            nonlocal admitted
            admitted += 1
            if admitted == gate_size:
                all_admitted.set()
            await release.wait()
            return 1

        # * Sibling tasks copy the depth-0 context, so each holder acquires
        # * the engine gate independently like a gathered handler read.
        holders = [asyncio.create_task(db_call(_hold)) for _ in range(gate_size)]
        try:
            await all_admitted.wait()
            foreground = asyncio.create_task(db_call(_immediate))
            # * One yield lets the foreground task reach the gate queue; it
            # * registers there only once it suspends in acquire().
            await asyncio.sleep(0)
            release.set()
            return await foreground
        finally:
            release.set()
            await asyncio.gather(*holders, return_exceptions=True)

    async def _gather_contended() -> int:
        budget = database_burst_limit()
        release = asyncio.Event()
        admitted = 0
        at_budget = asyncio.Event()

        async def _hold() -> int:
            nonlocal admitted
            admitted += 1
            if admitted == budget:
                at_budget.set()
            await release.wait()
            return 1

        async def _burst() -> list[object]:
            first, second = await asyncio.gather(
                gather_bounded([_hold() for _ in range(10)]),
                gather_bounded([_hold() for _ in range(10)]),
            )
            return [*first, *second]

        burst: asyncio.Task[list[object]] | None = asyncio.create_task(_burst())
        try:
            await at_budget.wait()
            release.set()
            await burst
            assert admitted == 20
            return admitted
        finally:
            release.set()
            await asyncio.gather(burst, return_exceptions=True)

    async def _fan_slow_slot() -> int:
        slow_release = asyncio.Event()
        fast_done = asyncio.Event()
        finished: list[int] = []
        fast_count = 0

        async def _slow() -> int:
            await slow_release.wait()
            finished.append(0)
            return 0

        async def _fast(index: int) -> int:
            nonlocal fast_count
            fast_count += 1
            finished.append(index)
            if fast_count == 19:
                fast_done.set()
            return index

        fan: asyncio.Task[list[object]] | None = asyncio.create_task(
            fan_out([_slow(), *[_fast(i) for i in range(1, 20)]])
        )
        try:
            await fast_done.wait()
            slow_release.set()
            results = await fan
            # * A free worker pulls the next slot instead of idling behind
            # * the slow first slot.
            assert 2 in finished and finished.index(2) < finished.index(0)
            assert results == list(range(20))
            return len(results)
        finally:
            slow_release.set()
            await asyncio.gather(fan, return_exceptions=True)

    async def _lane_contended() -> int:
        lane_size = max(1, (cfg.db_pool_size + cfg.db_max_overflow) // 5)
        release = asyncio.Event()
        admitted = 0
        all_admitted = asyncio.Event()

        async def _hold() -> int:
            nonlocal admitted
            admitted += 1
            if admitted == lane_size:
                all_admitted.set()
            await release.wait()
            return 1

        holders = [
            asyncio.create_task(try_db_call(_hold, lane_timeout_s=5.0))
            for _ in range(lane_size)
        ]
        droppers: list[asyncio.Task[tuple[bool, int | None]]] = []
        try:
            await all_admitted.wait()
            # * Ten more background calls queue on the lane and drop at
            # * their short timeout; the interactive call never touches
            # * the lane and must land while they are still waiting.
            droppers = [
                asyncio.create_task(try_db_call(_immediate, lane_timeout_s=0.05))
                for _ in range(10)
            ]
            await asyncio.sleep(0)
            interactive = await db_call(_immediate)
            # * Collect the droppers while the holders still block the
            # * lane: their short timeout expires first, deterministically.
            dropped = await asyncio.gather(*droppers)
            release.set()
            held = await asyncio.gather(*holders)
            assert all(ok is False for ok, _value in dropped)
            assert all(ok is True for ok, _value in held)
            return interactive
        finally:
            release.set()
            await asyncio.gather(*holders, *droppers, return_exceptions=True)

    async def _fetch_value() -> str:
        return "value"

    async def _cache_miss() -> str:
        return await cache.get_or_fetch(f"miss-{next(keys)}", _fetch_value)

    async def _cache_stampede() -> int:
        stampede_cache: TwoLevelCache[int] = TwoLevelCache(
            memory_ttl=60.0, redis_ttl=90.0, redis_prefix="bench-stampede"
        )
        fetch_calls = 0

        async def _fetch() -> int:
            nonlocal fetch_calls
            fetch_calls += 1
            return 7

        key = f"stampede-{next(keys)}"
        results = await asyncio.gather(
            *[stampede_cache.get_or_fetch(key, _fetch) for _ in range(20)]
        )
        # * Single flight: one fetch populates the cache for every waiter.
        assert fetch_calls == 1
        assert results == [7] * 20
        return fetch_calls

    return [
        AsyncCase("dispatch: fan_out() 20 no-op slots", _fan),
        AsyncCase("database: db_call() admission", _db),
        AsyncCase(
            "database: db_call() contended admission (holders + foreground)",
            _db_contended,
        ),
        AsyncCase("dispatch: gather_bounded() two bursts contended", _gather_contended),
        AsyncCase(
            "dispatch: fan_out() slow slot + 19 fast (Event-gated)",
            _fan_slow_slot,
        ),
        AsyncCase(
            "database: background lane contended (holders + droppers)",
            _lane_contended,
        ),
        AsyncCase("cache: get_or_fetch() cold-miss sequence", _cache_miss),
        # * Not "cache:" prefixed on purpose: the prefix would run this
        # * burst 1000 times per sample; the dispatch class keeps it at 10.
        AsyncCase("dispatch: cache stampede 20-way single-flight", _cache_stampede),
    ]
