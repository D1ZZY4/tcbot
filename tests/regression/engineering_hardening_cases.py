# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Regression tests for verified correctness and reliability fixes."""

from __future__ import annotations

import asyncio
import dataclasses
from collections import deque
from types import SimpleNamespace
from typing import Any

import pytest

from tcbot import __main__ as main_mod
from tcbot import cfg
from tcbot import database as db
from tcbot.database.cache import redis_io
from tcbot.database.cache.twolevel import TwoLevelCache
from tcbot.database.scheduler import jobs as scheduler_jobs
from tcbot.modules import greeting
from tcbot.modules.helper.decorators import ratelimit
from tcbot.modules.helper.menus.stats import Stats
from tcbot.modules.helper.rich import block as rich_text
from tcbot.modules.helper.rich import media as rich_media
from tcbot.modules.helper.rich.button import is_valid_username
from tcbot.modules.helper.rich.edit_msg import answer_ack, answer_alert
from tcbot.utils.errors.redaction import scrub_sentry_event
from tcbot.utils.time_and_date import monotonic


def test_sentry_initialises_with_a_valid_integration_option(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A valid integration option must reach sentry_sdk.init.

    An unsupported keyword made the constructor raise; the failure was
    swallowed and monitoring stayed off for every deployment with a DSN.
    """
    calls: list[dict[str, Any]] = []
    integration_kwargs: list[dict[str, Any]] = []

    class _Integration:
        def __init__(self, **kwargs: Any) -> None:
            integration_kwargs.append(kwargs)

    class _SDK:
        @staticmethod
        def init(**kwargs: Any) -> None:
            calls.append(kwargs)

    monkeypatch.setattr(main_mod, "sentry_sdk", _SDK)
    monkeypatch.setattr(main_mod, "LoguruIntegration", _Integration)
    monkeypatch.setattr(
        main_mod, "cfg", dataclasses.replace(cfg, sentry_dsn="https://k@example/1")
    )

    main_mod._init_sentry()

    assert len(calls) == 1
    assert integration_kwargs == [{"event_level": 40}]
    assert calls[0]["before_send"] is scrub_sentry_event
    assert calls[0]["send_default_pii"] is False


def test_refresh_does_not_publish_a_value_invalidated_during_the_tombstone_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A generation change after the tombstone await must discard the read.

    ``invalidate`` needs no lock and can land while the critical refresh
    awaits Redis. Without a second check the stale value goes back into L1
    and survives for the whole TTL.
    """
    started = asyncio.Event()
    release = asyncio.Event()
    checked: list[bool] = []

    async def _tombstoned(rc: Any, key: Any) -> bool:
        _ = (rc, key)
        started.set()
        await release.wait()
        checked.append(True)
        return False

    monkeypatch.setattr(redis_io, "tombstoned", _tombstoned)
    monkeypatch.setattr(redis_io, "usable_redis_client", lambda: object())

    async def _run() -> None:
        cache: TwoLevelCache[str] = TwoLevelCache(
            memory_ttl=60, redis_ttl=90, redis_prefix="role"
        )

        async def _fetch() -> str:
            return "admin"

        async def _revoked() -> None:
            await started.wait()
            cache._state("k").generation += 1
            release.set()

        result, _ = await asyncio.gather(cache.refresh("k", _fetch), _revoked())
        assert result == "admin"
        assert cache.get("k") != "admin"

    asyncio.run(_run())
    assert checked == [True]


def test_rate_limiter_blocks_an_update_with_no_notification_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A throttled update without a message or callback must not run."""
    called: list[bool] = []

    async def _check(self: Any, uid: int) -> float:
        _ = (self, uid)
        return 12.0

    async def _exempt(uid: int) -> bool:
        _ = uid
        return False

    monkeypatch.setattr(ratelimit._AsyncRateLimiter, "check", _check)
    monkeypatch.setattr(ratelimit, "_is_exempt", _exempt)

    @ratelimit.ratelimiter(ratelimit.THROTTLE_MODERATION)
    async def _handler(ctx: Any) -> str:
        _ = ctx
        called.append(True)
        return "ran"

    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=42),
        callback_query=None,
        effective_message=None,
    )

    assert asyncio.run(_handler(update)) is None
    assert called == []


def test_a_denied_rate_limit_never_reports_zero_wait() -> None:
    """A wait rounding to 0.0 would read as allowed at the call site."""
    limiter = ratelimit._RateLimiter(max_calls=1, window=30.0)
    limiter._buckets[42] = deque([monotonic() - 29.96])

    assert limiter.check(42) >= 0.1


def test_a_failed_redis_rate_limit_marks_the_client_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Redis error must not leave the client looking healthy every update."""
    marks: list[bool] = []

    class _Client:
        async def eval(self, *args: Any) -> int:
            raise RuntimeError("redis down")

    monkeypatch.setattr(db.redis_client, "client", lambda: _Client())
    monkeypatch.setattr(db.redis_client, "client_is_usable", lambda: True)
    monkeypatch.setattr(db.redis_client, "mark_op", lambda *, ok: marks.append(ok))

    limiter = ratelimit._AsyncRateLimiter(2, 30.0, "test")

    assert asyncio.run(limiter.check(42)) == 0.0
    assert marks == [False]


def test_media_helpers_render_their_caption() -> None:
    """Photo and video must not silently drop a supplied caption."""
    assert "MY CAPTION" in rich_media.photo("https://x/i.jpg", caption="MY CAPTION")
    assert "<figcaption>MY CAPTION</figcaption>" in rich_media.video(
        "https://x/v.mp4", caption="MY CAPTION"
    )


def test_blocks_do_not_wrap_block_level_elements_in_paragraphs() -> None:
    """Headings and other block tags must stay outside a paragraph."""
    html = rich_text.blocks("<h2>Title</h2>\nSome text")
    assert "<h2>Title</h2>" in html
    assert "<p><h2>" not in html


def test_safe_username_rejects_a_trailing_newline() -> None:
    """A newline after a username must not pass the shape check."""
    assert is_valid_username("abcde")
    assert not is_valid_username("abcde\n")


def test_stats_header_is_not_bold_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """A catalog header already renders bold; bolding it again escapes the tag."""

    async def _total() -> int:
        return 959

    async def _page(skip: int, limit: int) -> list[dict[str, object]]:
        _ = (skip, limit)
        return [
            {
                "user_id": 1,
                "first_name": "Ann",
                "username": None,
                "first_seen_at": None,
                "last_seen_at": None,
            }
        ]

    monkeypatch.setattr(db.users_cache, "total_users", _total)
    monkeypatch.setattr(db.users_cache, "all_users_page", _page)

    text, _ = asyncio.run(Stats.users_list(3, "en-US"))

    assert "<b>Users</b>" in text
    assert "&lt;b&gt;" not in text
    assert "4/192" in text


def test_the_daily_cleanup_allows_the_erasure_budget() -> None:
    """The combined daily sweep must not cut a valid erasure batch short."""
    assert scheduler_jobs._DAILY_CLEANUP_TIMEOUT_S >= (
        scheduler_jobs._ERASURE_OP_TIMEOUT_S
    )
    assert scheduler_jobs._DAILY_CLEANUP_TIMEOUT_S > scheduler_jobs._EXPIRE_OP_TIMEOUT_S


def test_rate_limit_notice_is_sent_once_per_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated throttled commands must not each post a rate-limit reply."""
    replies: list[str] = []

    async def _check(self: Any, uid: int) -> float:
        _ = (self, uid)
        return 30.0

    async def _exempt(uid: int) -> bool:
        _ = uid
        return False

    async def _reply(msg: Any, text: str, **kwargs: Any) -> None:
        _ = (msg, kwargs)
        replies.append(text)

    async def _locale(ctx: Any) -> str:
        _ = ctx
        return "en"

    monkeypatch.setattr(ratelimit._AsyncRateLimiter, "check", _check)
    monkeypatch.setattr(ratelimit, "_is_exempt", _exempt)
    monkeypatch.setattr(ratelimit, "reply_rich", _reply)
    monkeypatch.setattr(ratelimit, "locale_for_update", _locale)

    @ratelimit.ratelimiter(ratelimit.THROTTLE_READ)
    async def _handler(ctx: Any) -> str:
        _ = ctx
        return "ran"

    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=42),
        callback_query=None,
        effective_message=SimpleNamespace(),
    )

    async def _run() -> None:
        for _ in range(5):
            assert await _handler(update) is None

    asyncio.run(_run())
    assert len(replies) == 1


def test_a_callback_query_is_answered_once() -> None:
    """Later layers must not send a second answerCallbackQuery."""
    calls: list[tuple[Any, ...]] = []

    class _Query:
        async def answer(self, *args: Any, **kwargs: Any) -> None:
            _ = kwargs
            calls.append(args)

    async def _run() -> None:
        q = _Query()
        await answer_ack(q)  # type: ignore[arg-type]
        await answer_ack(q)  # type: ignore[arg-type]
        await answer_alert(q, "late")  # type: ignore[arg-type]

    asyncio.run(_run())
    assert calls == [()]


def test_removed_member_gets_no_left_announcement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ban or kick already posts its notice, so no extra left message."""
    sent: list[str] = []

    async def _reply(msg: Any, text: str, **kwargs: Any) -> None:
        _ = (msg, kwargs)
        sent.append(text)

    async def _locale(ctx: Any) -> str:
        _ = ctx
        return "en"

    monkeypatch.setattr(greeting, "reply_rich", _reply)
    monkeypatch.setattr(greeting, "locale_for_update", _locale)
    monkeypatch.setattr(
        greeting, "cfg", SimpleNamespace(is_primary_group=lambda chat_id: True)
    )

    def _ctx(actor_id: int) -> Any:
        member = SimpleNamespace(id=7, is_bot=False, first_name="A", username=None)
        msg = SimpleNamespace(
            left_chat_member=member, from_user=SimpleNamespace(id=actor_id)
        )
        return SimpleNamespace(
            effective_message=msg,
            effective_chat=SimpleNamespace(id=-100),
            effective_user=SimpleNamespace(id=actor_id),
            update_id=1,
        )

    asyncio.run(greeting.on_left_member(_ctx(actor_id=99)))
    assert sent == []
    asyncio.run(greeting.on_left_member(_ctx(actor_id=7)))
    assert len(sent) == 1
