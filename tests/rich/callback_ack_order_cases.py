# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Callback queries are answered before locale and render work completes.

The spinner must stop on the first round trip: ack-first surfaces gather
the answer beside the blocked locale read instead of after it. Invalid
section taps keep their localized alert, which reserves the single answer.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from tcbot.modules import about, privacy, stats
from tcbot.modules import help as help_module
from tcbot.modules.helper.context import Ctx
from tcbot.modules.helper.decorators import ratelimit


class _Query:
    """Callback double recording answers and edits into one event log."""

    def __init__(self, data: str, events: list[str]) -> None:
        self.data = data
        self.events = events
        self.answers: list[tuple[str | None, dict[str, Any]]] = []
        self.edits: list[dict[str, Any]] = []
        self.from_user = SimpleNamespace(id=42, first_name="User")
        self.message = SimpleNamespace(
            id=5,
            chat=SimpleNamespace(id=-100, type="private"),
        )

    async def answer(self, text: str | None = None, **kwargs: Any) -> None:
        self.events.append("answer")
        self.answers.append((text, kwargs))

    async def edit_message_text(self, *args: Any, **kwargs: Any) -> None:
        self.events.append("edit")
        self.edits.append(kwargs)


@pytest.fixture(autouse=True)
def _bypass_throttle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exempt the test user from the rate limiter without a database read."""

    async def _exempt(user_id: int) -> bool:
        _ = user_id
        return True

    monkeypatch.setattr(ratelimit, "_is_exempt", _exempt)


def _ctx(query: _Query) -> Ctx:
    client = SimpleNamespace(
        me=SimpleNamespace(id=999, first_name="Bot", username="testbot")
    )
    return Ctx(client=client, callback_query=query, user_data={})  # type: ignore[arg-type]


def _blocked_locale(
    events: list[str],
) -> tuple[Any, asyncio.Event, asyncio.Event]:
    started = asyncio.Event()
    release = asyncio.Event()

    async def _locale(_ctx: Any) -> str:
        events.append("locale:start")
        started.set()
        await release.wait()
        events.append("locale:done")
        return "en-US"

    return _locale, started, release


async def _drive_blocked(
    call: Any,
    started: asyncio.Event,
    release: asyncio.Event,
    events: list[str],
) -> None:
    task = asyncio.create_task(call)
    await asyncio.wait_for(started.wait(), timeout=2)
    for _ in range(5):
        await asyncio.sleep(0)
    assert "answer" in events
    assert "locale:done" not in events
    release.set()
    await task


@pytest.mark.asyncio
async def test_help_index_answers_before_the_locale_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    query = _Query("help_menu", events)
    locale, started, release = _blocked_locale(events)
    monkeypatch.setattr(help_module, "locale_for_update", locale)

    await _drive_blocked(
        help_module.on_help_menu(_ctx(query)), started, release, events
    )

    assert len(query.answers) == 1
    assert len(query.edits) == 1
    assert events.index("answer") < events.index("locale:done")


@pytest.mark.asyncio
async def test_about_menu_answers_before_the_locale_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    query = _Query("about_menu", events)
    locale, started, release = _blocked_locale(events)
    monkeypatch.setattr(about, "locale_for_update", locale)

    await _drive_blocked(about.on_about_menu(_ctx(query)), started, release, events)

    assert len(query.answers) == 1
    assert len(query.edits) == 1
    assert events.index("answer") < events.index("locale:done")


@pytest.mark.asyncio
async def test_privacy_menu_answers_before_the_locale_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    query = _Query("privacy_menu", events)
    locale, started, release = _blocked_locale(events)
    monkeypatch.setattr(privacy, "locale_for_update", locale)

    await _drive_blocked(privacy.on_privacy_menu(_ctx(query)), started, release, events)

    assert len(query.answers) == 1
    assert len(query.edits) == 1
    assert events.index("answer") < events.index("locale:done")


@pytest.mark.asyncio
async def test_stats_main_answers_before_the_locale_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    query = _Query("stats_main", events)
    locale, started, release = _blocked_locale(events)
    monkeypatch.setattr(stats, "locale_for_update", locale)

    async def _main(*_args: Any, **_kwargs: Any) -> tuple[str, None]:
        return "stats text", None

    monkeypatch.setattr(stats.Stats, "main", staticmethod(_main))

    await _drive_blocked(stats.on_stats_main(_ctx(query)), started, release, events)

    assert len(query.answers) == 1
    assert len(query.edits) == 1
    assert events.index("answer") < events.index("locale:done")


@pytest.mark.asyncio
async def test_an_out_of_range_about_section_keeps_its_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invalid taps reserve the single answer for the localized alert."""
    events: list[str] = []
    query = _Query("about_section_99", events)

    async def _locale(_ctx: Any) -> str:
        return "en-US"

    monkeypatch.setattr(about, "locale_for_update", _locale)

    await about.on_about_section(_ctx(query))

    assert len(query.answers) == 1
    assert query.answers[0][1].get("show_alert") is True
    assert query.edits == []


@pytest.mark.asyncio
async def test_an_out_of_range_privacy_section_keeps_its_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    query = _Query("privacy_section_99", events)

    async def _locale(_ctx: Any) -> str:
        return "en-US"

    monkeypatch.setattr(privacy, "locale_for_update", _locale)

    await privacy.on_privacy_section(_ctx(query))

    assert len(query.answers) == 1
    assert query.answers[0][1].get("show_alert") is True
    assert query.edits == []
