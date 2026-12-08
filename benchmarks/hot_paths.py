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

from benchmarks.measure import AsyncCase, SyncCase
from tcbot.database.cache.twolevel import TwoLevelCache
from tcbot.database.engine import db_call
from tcbot.modules.helper.rich.block import blocks, text_message
from tcbot.modules.helper.rich.button import mention_button
from tcbot.modules.helper.rich.formats import code, paragraph
from tcbot.modules.helper.rich.table import TableCell, table, table_cell
from tcbot.utils.dispatch import fan_out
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
    """Build the asynchronous cases against real application helpers."""

    async def _fan() -> list[object]:
        return await fan_out([_noop() for _ in range(20)])

    async def _db() -> int:
        return await db_call(_immediate)

    return [
        AsyncCase("dispatch: fan_out() 20 no-op slots", _fan),
        AsyncCase("database: db_call() admission", _db),
    ]
