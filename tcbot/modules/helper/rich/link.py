# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Rich link markup and Telegram URL construction.

One owner for link text and URLs: inline anchors, public ``t.me`` URLs, ban deep
links, and cached community chat link resolution. User mentions are native rich
buttons owned by :mod:`tcbot.modules.helper.rich.button`.
"""

from __future__ import annotations

import asyncio
import time

from pyrogram import Client

from tcbot.modules.helper.rich.button import is_valid_username
from tcbot.modules.helper.rich.style import esc
from tcbot.utils.logger import get_logger

log = get_logger(__name__)

_CACHE_TTL_S: float = 300.0
# * An invite link the bot generated stays valid until it generates another
# * one, so it can be cached far longer than a username lookup. Re-exporting
# * every five minutes would revoke links members already received.
_EXPORTED_LINK_TTL_S: float = 3600.0
# * One lookup budget for every Telegram get_chat call made while rendering
# * a community menu link. Menu renders are user-initiated and the four
# * lookups run in parallel, so this budget is deliberately wider than the
# * 3-second hot-path lookup budget: a cold get_chat through the
# * PostgreSQL-backed peer store can exceed it, and losing the whole
# * button to that budget is the failure this menu exists to avoid.
_LOOKUP_TIMEOUT_S: float = 10.0

_cache: dict[int, tuple[str, float]] = {}
_locks: dict[int, asyncio.Lock] = {}


def link(text: object, url: str) -> str:
    """Render an inline link, escaping both label and URL."""
    return f'<a href="{esc(url)}">{esc(text)}</a>'


def chat_id_to_link_id(chat_id: int) -> str:
    """Strip the -100 supergroup prefix for use in t.me/c/ URLs."""
    s = str(chat_id)
    if s.startswith("-100"):
        return s[4:]
    return s.lstrip("-")


def message_link(chat_id: int, message_id: int, thread_id: int | None = None) -> str:
    """Build a ``t.me/c/`` deep link to a specific message, optionally in a thread."""
    cid = chat_id_to_link_id(chat_id)
    if thread_id:
        return f"https://t.me/c/{cid}/{message_id}?thread={thread_id}"
    return f"https://t.me/c/{cid}/{message_id}"


def appeal_deep_link(bot_username: str, ban_id: str) -> str:
    """Return a bot deep link, or an empty string when the username is unknown."""
    if not bot_username:
        return ""
    return f"https://t.me/{bot_username}?start=appeal_{ban_id}"


def forget(chat_id: int) -> None:
    """Drop the cached community link of one chat."""
    _cache.pop(chat_id, None)


def clear() -> None:
    """Drop every cached community link."""
    _cache.clear()


def _cached(chat_id: int) -> str | None:
    """Return an unexpired cached link, removing an expired entry."""
    entry = _cache.get(chat_id)
    if entry is None:
        return None
    value, expires_at = entry
    if expires_at <= time.monotonic():
        _cache.pop(chat_id, None)
        return None
    return value


async def resolve(bot: Client, chat_id: int) -> str | None:
    """Return a public link for *chat_id*, or None when Telegram has none."""
    if chat_id == 0:
        return None
    cached = _cached(chat_id)
    if cached is not None:
        return cached
    lock = _locks.setdefault(chat_id, asyncio.Lock())
    async with lock:
        cached = _cached(chat_id)
        if cached is not None:
            return cached
        chat: object = None
        lookup_error: Exception | None = None
        try:
            async with asyncio.timeout(_LOOKUP_TIMEOUT_S):
                chat = await bot.get_chat(chat_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # * A failed get_chat does not end the resolution: exporting an
            # * invite resolves the peer by id on its own and often succeeds
            # * where the chat lookup timed out or missed its peer cache.
            lookup_error = exc
        value: object = None
        if chat is not None:
            username = getattr(chat, "username", None)
            # * The single username validator owns this URL too. A malformed
            # * lookup response must fall through to an invite link, not produce
            # * a broken or attacker-shaped href.
            value = (
                f"https://t.me/{username}"
                if is_valid_username(username)
                else getattr(chat, "invite_link", None)
            )
        ttl = _CACHE_TTL_S
        if not isinstance(value, str) or not value:
            # * A bot cannot use an invite link created by another admin, and a
            # * private chat often has no visible link at all. Kurigram's
            # * documented bot workflow is to generate its own primary link;
            # * get_chat then exposes it on later lookups. Without this the
            # * community menu silently drops every destination button.
            try:
                async with asyncio.timeout(_LOOKUP_TIMEOUT_S):
                    value = await bot.export_chat_invite_link(chat_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # * Both routes failed: surface it above debug level. A
                # * silently missing menu button reads as a config mistake
                # * to the operator, and this line is the only evidence.
                log.warning(
                    "Community link unresolved for chat %d: get_chat=%s export=%s",
                    chat_id,
                    lookup_error,
                    exc,
                )
                return None
            ttl = _EXPORTED_LINK_TTL_S
        if not isinstance(value, str) or not value:
            return None
        _cache[chat_id] = (value, time.monotonic() + ttl)
        return value


async def display(bot: Client, chat_id: int) -> str:
    """Return a public link, falling back to the numeric chat id."""
    return await resolve(bot, chat_id) or str(chat_id)


__all__ = [
    "appeal_deep_link",
    "chat_id_to_link_id",
    "clear",
    "display",
    "forget",
    "link",
    "message_link",
    "resolve",
]
