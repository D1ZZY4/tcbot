# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Shared /check backend helpers: user resolution, names, and record paging."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, NamedTuple

from pyrogram import Client

from tcbot import database as db
from tcbot.modules.helper.extraction import (
    identity_needs_refresh,
    launch_identity_refresh,
)
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.logger import get_logger
from tcbot.utils.pagination import clamp_page

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

log = get_logger(__name__)

# * Five rows keep a table inside the rich-message block limit and the phone
# * viewport. The renderers in ``menus/check`` import it from here because the
# * paging itself is decided here.
PAGE_SIZE = 5


async def resolve_user_info(bot: Client, target_id: int) -> tuple[str, str | None]:
    """Return the cached display name instantly; refresh it in the background."""
    try:
        doc = await db.users_cache.get_user(target_id)
    except Exception as exc:
        log.debug("resolve_user_info cache read failed for %d: %s", target_id, exc)
        doc = None
    if doc:
        fname = doc.get("first_name") or ""
        uname = doc.get("username") or None
    else:
        fname, uname = "", None
    # * A stored numeric fallback is not a name. Clearing it lets the view
    # * render the localized unknown label while the background refresh
    # * repairs the profile for the next read.
    if db.users_cache.is_placeholder_name(fname):
        fname = ""
    if identity_needs_refresh(doc):
        launch_identity_refresh(bot, target_id)
    return fname, uname


async def name(uid: int) -> str:
    """Fast cache-only name lookup; an unknown name is an empty value."""
    return await db.users_cache.get_first_name(uid, "")


async def async_const(value: Any) -> Any:
    """Wrap a constant so gather() can mix it with awaits."""
    return value


class PagedRecords(NamedTuple):
    """One page of per-user records with the paging state that produced it."""

    records: list[Any]
    total: int
    total_pages: int
    page: int
    display_name: str
    count_failed: bool
    fetch_failed: bool


async def paged_records(
    target_id: int,
    page: int,
    *,
    db_call: Callable[..., Awaitable[list[Any]]],
    count_call: Callable[[int], Awaitable[int]],
    log_label: str,
) -> PagedRecords:
    """Fetch one page of per-user records together with its total count.

    Single owner for the paging prologue every drill-down list shares: the
    count and the display name resolve in parallel, the page fetch follows
    because it needs the page number the count produces, and a failed count
    falls back to the fetched row count so a partial outage still renders
    the rows that could be read.
    """
    total, display_name = await asyncio.gather(
        count_call(target_id),
        name(target_id),
        return_exceptions=True,
    )
    throw_if_cancelled((total, display_name))
    if isinstance(display_name, BaseException):
        display_name = ""
    if isinstance(total, BaseException) or not isinstance(total, int):
        count_failed = True
        # * Without a count the page cannot be clamped. Clamping against a
        # * zero total would silently jump the viewer back to page 0 and
        # * fetch the wrong rows.
        total = 0
        page = max(0, page)
        total_pages = page + 1
    else:
        count_failed = False
        total_pages, page = clamp_page(total, page, PAGE_SIZE)
    try:
        records = await db_call(target_id, skip=page * PAGE_SIZE, limit=PAGE_SIZE)
        fetch_failed = False
    except Exception:
        log.exception("check_common %s list fetch failed for %d", log_label, target_id)
        records = []
        fetch_failed = True
    if count_failed:
        # * The fetched rows are a lower bound of the real total, so the
        # * footer never claims a one-page total while more rows may exist.
        total = page * PAGE_SIZE + len(records)
        total_pages = page + 1
    return PagedRecords(
        records=records,
        total=total,
        total_pages=total_pages,
        page=page,
        display_name=display_name,
        count_failed=count_failed,
        fetch_failed=fetch_failed,
    )
