# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Shared /check panel helpers: titles, record paging, and display markup."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from pyrogram import Client

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper.extraction import (
    identity_needs_refresh,
    launch_identity_refresh,
)
from tcbot.modules.helper.rich.formats import divider, footer, highlight, page_title
from tcbot.modules.helper.rich.style import truncate
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import bold, italic, t
from tcbot.utils.logger import get_logger
from tcbot.utils.pagination import clamp_page
from tcbot.utils.time_and_date import date_or_unknown, time_or_unknown

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

log = get_logger(__name__)

# * Five rows keep a table inside the rich-message block limit and the phone
# * viewport. A reason preview keeps one short line in a list; the full text
# * stays in the detail card.
PAGE_SIZE = 5
REASON_PREVIEW_LEN = 80
BAN_LIST_REASON_LEN = 60

# * How a status label is emphasized: a marked active state, a bold approved
# * state, or an italic inactive state.
StatusEmphasis = Literal["mark", "bold", "italic"]


def panel_title(locale: str | None, key: str) -> str:
    """Render one check panel title as ``Title · Community`` plus divider.

    The centered bold title and its divider are one unit, so every check
    panel opens with the same header shape.
    """
    title = page_title(t(key, locale, plain=True), community=cfg.community_name)
    return f"{title}\n{divider()}"


def record_footer(
    locale: str | None, *, total: int, page: int, total_pages: int
) -> str:
    """Render the shared ``N total · page X/Y`` footer of a paged record list."""
    return footer(
        t(
            "checking.shared.page_footer",
            locale,
            n=total,
            page=page,
            pages=total_pages,
            plain=True,
        )
    )


def caveat_footer(locale: str | None) -> str:
    """Render the incomplete-counters note when a count read failed."""
    return footer(t("checking.profile.caveat", locale, plain=True))


def reason_markup(
    stored: object, locale: str | None, limit: int = REASON_PREVIEW_LEN
) -> str:
    """Render a stored reason as one italic preview, or the no-reason fallback."""
    text = " ".join(str(stored).split()) if stored is not None else ""
    if not text:
        # * The catalog fallback already carries rich italic markup.
        return t("checking.events.no_reason", locale)
    return italic(truncate(text, limit))


def status_markup(
    prefix: str,
    *,
    is_active: bool,
    locale: str | None,
    active_key: str,
    inactive_key: str,
    active_emphasis: StatusEmphasis,
    inactive_emphasis: StatusEmphasis = "italic",
) -> str:
    """Render a record status with the emphasis its meaning requires."""
    key = active_key if is_active else inactive_key
    label = t(f"checking.{prefix}.{key}", locale, plain=True)
    emphasis = active_emphasis if is_active else inactive_emphasis
    if emphasis == "bold":
        return bold(label)
    if emphasis == "italic":
        return italic(label)
    return highlight(label)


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


def ban_ts(ban: dict[str, Any], locale: str | None = None) -> tuple[str, str]:
    """Return the display date and time of a ban record."""
    ts = ban.get("timestamp")
    return date_or_unknown(ts, locale), time_or_unknown(ts, locale)


def appeal_ts(ban: dict[str, Any], locale: str | None = None) -> tuple[str, str]:
    """Return the display date and time of an appeal record."""
    ts = ban.get("appeal_submitted_at") or ban.get("timestamp")
    return date_or_unknown(ts, locale), time_or_unknown(ts, locale)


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
        total = 0
        count_failed = True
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
        total = len(records)
        total_pages, _ = clamp_page(total, page, PAGE_SIZE)
    return PagedRecords(
        records=records,
        total=total,
        total_pages=total_pages,
        page=page,
        display_name=display_name,
        count_failed=count_failed,
        fetch_failed=fetch_failed,
    )
