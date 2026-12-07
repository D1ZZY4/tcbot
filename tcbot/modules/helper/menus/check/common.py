# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Shared /check presentation: titles, footers, and display markup."""

from __future__ import annotations

from typing import Any, Literal

from tcbot import cfg
from tcbot.modules.helper.rich.formats import footer, highlight, panel_header
from tcbot.modules.helper.rich.style import bold, italic
from tcbot.utils.i18n import t
from tcbot.utils.text import truncate
from tcbot.utils.time_and_date import date_or_unknown, time_or_unknown

# * A reason preview keeps one short line in a list; the full text stays in
# * the detail card. The check default (80) intentionally differs from the
# * stats list preview (60 in menus/stats/common.py) and the check ban-list
# * preview (60 below): histories carry more context per row than stats bars.
CHECK_REASON_PREVIEW_LEN = 80
BAN_LIST_REASON_LEN = 60

# * How a status label is emphasized: a marked active state, a bold approved
# * state, or an italic inactive state.
StatusEmphasis = Literal["mark", "bold", "italic"]


def panel_title(locale: str | None, key: str) -> str:
    """Render one check panel title as ``Title · Community`` plus divider.

    The centered bold title and its divider are one unit, so every check
    panel opens with the same header shape.
    """
    return panel_header(t(key, locale, plain=True), community=cfg.community_name)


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
    stored: object, locale: str | None, limit: int = CHECK_REASON_PREVIEW_LEN
) -> str:
    """Render a stored reason as one italic preview, or the no-reason fallback."""
    text = " ".join(str(stored).split()) if stored is not None else ""
    if not text:
        # * The catalog fallback already carries rich italic markup.
        return t("checking.events.no_reason", locale)
    return italic(truncate(text, limit))


def emphasis_markup(label: str, emphasis: StatusEmphasis) -> str:
    """Render one status label with the emphasis its meaning requires."""
    if emphasis == "bold":
        return bold(label)
    if emphasis == "italic":
        return italic(label)
    return highlight(label)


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
    return emphasis_markup(label, emphasis)


def ban_ts(ban: dict[str, Any], locale: str | None = None) -> tuple[str, str]:
    """Return the display date and time of a ban record."""
    ts = ban.get("timestamp")
    return date_or_unknown(ts, locale), time_or_unknown(ts, locale)


def appeal_ts(ban: dict[str, Any], locale: str | None = None) -> tuple[str, str]:
    """Return the display date and time of an appeal record."""
    ts = ban.get("appeal_submitted_at") or ban.get("timestamp")
    return date_or_unknown(ts, locale), time_or_unknown(ts, locale)
