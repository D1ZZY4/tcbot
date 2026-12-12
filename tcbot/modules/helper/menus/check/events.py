# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Warning, kick, and mute drill-down surfaces of the /check command."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from pyrogram.types import InlineKeyboardMarkup

from tcbot import database as db
from tcbot.modules.helper.buttons import (
    check_back_markup,
    check_back_row,
    check_paged_markup,
    check_warn_groups_btn,
    check_warns_back_row,
    nav_row,
)
from tcbot.modules.helper.menus.check.common import (
    caveat_footer,
    panel_title,
    reason_markup,
    record_footer,
)
from tcbot.modules.helper.pipelines.check_common import (
    PAGE_SIZE,
    async_const,
    name,
    paged_records,
)
from tcbot.modules.helper.rich.button import mention_button as user_ref
from tcbot.modules.helper.rich.formats import (
    centered_text,
    code,
    footer,
    highlight,
    paragraph,
)
from tcbot.modules.helper.rich.list import details
from tcbot.modules.helper.rich.style import bold
from tcbot.modules.helper.rich.table import table
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger
from tcbot.utils.pagination import clamp_page
from tcbot.utils.text import esc
from tcbot.utils.time_and_date import date_or_unknown, fmt_duration, time_or_unknown

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

log = get_logger(__name__)

# * One row and one button per warned group would grow without bound as the
# * federation does; twenty keep the message and keyboard inside client
# * limits, with the true totals still named in the header.
_WARN_GROUPS_CAP: int = 20


def _titled_notice(
    title_text: str,
    body: str,
    target_id: int,
    locale: str | None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Render a titled one-paragraph notice with the Back-to-profile row."""
    return "\n".join((title_text, paragraph(body))), check_back_markup(
        target_id, locale
    )


def _event_field(label_key: str, value: str, locale: str | None) -> str:
    """Render one labeled field line inside a details body."""
    return paragraph(f"{bold(t(label_key, locale, plain=True))} {value}")


def _duration_text(seconds: object, locale: str | None) -> str:
    """Render a stored duration in seconds, or the permanent fallback."""
    if isinstance(seconds, int):
        return fmt_duration(timedelta(seconds=seconds), locale)
    return t("muting.duration.permanent", locale, plain=True)


def _group_title(titles: dict[int, str], chat_id: int, locale: str | None) -> str:
    """Return a display title for one group, never its numeric id as a name.

    A failed title lookup is not a group name. The localized fallback keeps
    the title cell readable while the chat id, when needed, has its own
    field or callback payload.
    """
    return titles.get(chat_id) or t("common.action.unknown_title", locale, plain=True)


class CheckEventsMixin:
    """Warn, kick, and mute drill-down builders."""

    @classmethod
    async def warns_by_group(
        cls, target_id: int, locale: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        """List groups where the user has warnings plus drill-in buttons."""
        groups, display_name = await asyncio.gather(
            db.warns_db.user_warn_groups(target_id),
            name(target_id),
            return_exceptions=True,
        )
        throw_if_cancelled((groups, display_name))
        title_text = panel_title(locale, "checking.warns.title")
        if isinstance(groups, BaseException):
            return _titled_notice(
                title_text, t("checking.warns.db_fail", locale), target_id, locale
            )
        if isinstance(display_name, BaseException):
            display_name = ""
        if not groups:
            body = t(
                "checking.warns.empty_body",
                locale,
                user=Safe(
                    user_ref(
                        target_id,
                        display_name
                        or t("common.action.unknown_user", locale, plain=True),
                        mention_url=False,
                    )
                ),
            )
            return _titled_notice(title_text, body, target_id, locale)
        try:
            titles = await db.groups_db.get_group_titles([cid for cid, _ in groups])
        except Exception as exc:
            log.debug("Group titles fallback for check view: %s", exc)
            titles = {}
        total = sum(c for _, c in groups)
        shown_groups = groups[:_WARN_GROUPS_CAP]
        warn_groups: list[tuple[str, int, int]] = []
        rows: list[list[str]] = []
        for cid, count in shown_groups:
            group_title = _group_title(titles, cid, locale)
            rows.append([Safe(esc(group_title)), Safe(bold(str(count)))])
            warn_groups.append((group_title, count, cid))
        parts = [
            title_text,
            paragraph(
                t(
                    "checking.warns.header",
                    locale,
                    n=total,
                    groups=len(groups),
                )
            ),
            table(
                [
                    t("checking.warns.table.group", locale, plain=True),
                    t("checking.warns.table.count", locale, plain=True),
                ],
                rows,
                raw_cells=True,
                compact=True,
                striped=True,
                default_valign="middle",
            ),
            footer(t("checking.warns.groups_footer", locale, plain=True)),
        ]
        if len(groups) > _WARN_GROUPS_CAP:
            parts.insert(
                3,
                paragraph(
                    t(
                        "checking.warns.more",
                        locale,
                        n=len(groups) - _WARN_GROUPS_CAP,
                    )
                ),
            )
        return "\n".join(parts), check_warn_groups_btn(
            target_id, warn_groups, locale=locale
        )

    @classmethod
    async def warns_in_group(
        cls,
        target_id: int,
        chat_id: int,
        page: int,
        locale: str | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Paginated list of individual warnings inside one chat."""
        count, titles = await asyncio.gather(
            db.warns_db.warn_count(target_id, chat_id),
            db.groups_db.get_group_titles([chat_id]),
            return_exceptions=True,
        )
        throw_if_cancelled((count, titles))
        if isinstance(titles, BaseException):
            titles = {}
        if isinstance(count, BaseException) or not isinstance(count, int):
            count = 0
            count_failed = True
        else:
            count_failed = False
        total_pages, page = clamp_page(count, page, PAGE_SIZE)
        try:
            warns = await db.warns_db.get_warns(
                target_id,
                chat_id,
                skip=page * PAGE_SIZE,
                limit=PAGE_SIZE,
                newest_first=True,
            )
            warns_failed = False
        except Exception:
            log.exception(
                "check_events warns_in_group fetch failed for %d/%d",
                target_id,
                chat_id,
            )
            warns = []
            warns_failed = True
        if count_failed:
            count = len(warns)
            total_pages, _ = clamp_page(count, page, PAGE_SIZE)
        group_title = _group_title(titles, chat_id, locale)
        title_text = panel_title(locale, "checking.warns.group_title")
        group_line = centered_text(bold(group_title), raw=True)
        if not warns:
            if count_failed or warns_failed:
                return _titled_notice(
                    title_text, t("checking.shared.db_fail", locale), target_id, locale
                )
            body = t(
                "checking.warns.in_empty_body",
                locale,
                title=group_title,
            )
            return "\n".join(
                (title_text, group_line, paragraph(body))
            ), check_paged_markup(None, check_warns_back_row(target_id, locale))
        admin_ids = [w.get("actor_user_id", 0) for w in warns if w.get("actor_user_id")]
        admin_name_map = (
            await db.users_cache.get_first_names_batch(admin_ids) if admin_ids else {}
        )
        base_idx = page * PAGE_SIZE
        cards: list[str] = []
        for i, warn in enumerate(warns, start=1):
            raw_ts = warn.get("timestamp")
            summary = bold(
                f"{base_idx + i}. {t('checking.warns.title', locale, plain=True)}"
            )
            admin_id = warn.get("actor_user_id", 0)
            admin_fallback = t("checking.profile.admin_fallback", locale, plain=True)
            admin_name = admin_name_map.get(admin_id, "")
            body = "\n".join(
                (
                    _event_field(
                        "checking.warns.date_label",
                        esc(date_or_unknown(raw_ts, locale)),
                        locale,
                    ),
                    _event_field(
                        "checking.warns.time_label",
                        esc(time_or_unknown(raw_ts, locale)),
                        locale,
                    ),
                    _event_field(
                        "checking.warns.reason_label",
                        reason_markup(warn.get("reason"), locale),
                        locale,
                    ),
                    _event_field(
                        "checking.warns.admin_label",
                        user_ref(
                            admin_id, admin_name or admin_fallback, mention_url=False
                        ),
                        locale,
                    ),
                )
            )
            cards.append(details(summary, body))
        nav = nav_row(
            page, total_pages, f"check_warn_chat:{target_id}:{chat_id}", locale
        )
        parts = [title_text, group_line, *cards]
        if count_failed:
            parts.append(caveat_footer(locale))
        parts.append(
            record_footer(locale, total=count, page=page + 1, total_pages=total_pages)
        )
        return "\n".join(parts), check_paged_markup(
            nav, check_warns_back_row(target_id, locale)
        )

    @classmethod
    async def kicks_list(
        cls, target_id: int, page: int, locale: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Paginated list of every kick record."""
        return await _event_list(
            target_id,
            page,
            locale,
            kind="kick",
            db_call=db.kicks_db.user_kicks,
            count_call=db.kicks_db.user_kick_count,
            cb_prefix=f"check_kicks:{target_id}",
        )

    @classmethod
    async def mutes_list(
        cls, target_id: int, page: int, locale: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Paginated list of every mute record."""
        return await _event_list(
            target_id,
            page,
            locale,
            kind="mute",
            db_call=db.mutes_db.user_mutes,
            count_call=db.mutes_db.user_mute_count,
            cb_prefix=f"check_mutes:{target_id}",
        )


async def _event_list(
    target_id: int,
    page: int,
    locale: str | None,
    *,
    kind: str,
    db_call: Callable[..., Awaitable[list[Any]]],
    count_call: Callable[[int], Awaitable[int]],
    cb_prefix: str,
) -> tuple[str, InlineKeyboardMarkup]:
    """Render one paginated kick or mute history as expandable records."""
    paged = await paged_records(
        target_id,
        page,
        db_call=db_call,
        count_call=count_call,
        log_label=cb_prefix,
    )
    total, total_pages, page = paged.total, paged.total_pages, paged.page
    display_name, count_failed = paged.display_name, paged.count_failed
    records = paged.records
    title_text = panel_title(locale, f"checking.events.{kind}s_heading")
    lower = t(f"checking.events.{kind}s_lower", locale, plain=True)
    if not records:
        if count_failed or paged.fetch_failed:
            return _titled_notice(
                title_text, t("checking.shared.db_fail", locale), target_id, locale
            )
        body = t(
            "checking.events.empty_body",
            locale,
            lower=lower,
            user=Safe(
                user_ref(
                    target_id,
                    display_name or t("common.action.unknown_user", locale, plain=True),
                    mention_url=False,
                )
            ),
        )
        parts = [title_text, paragraph(body)]
        return "\n".join(parts), check_back_markup(target_id, locale)
    chat_ids = list({r["chat_id"] for r in records if "chat_id" in r})
    admin_ids = [r.get("actor_user_id", 0) for r in records if r.get("actor_user_id")]
    titles, admin_name_map = await asyncio.gather(
        db.groups_db.get_group_titles(chat_ids),
        db.users_cache.get_first_names_batch(admin_ids)
        if admin_ids
        else async_const({}),
        return_exceptions=True,
    )
    throw_if_cancelled((titles, admin_name_map))
    if isinstance(titles, BaseException):
        titles = {}
    if isinstance(admin_name_map, BaseException):
        admin_name_map = {}
    base_idx = page * PAGE_SIZE
    cards: list[str] = []
    for i, record in enumerate(records, start=1):
        raw_ts = record.get("timestamp")
        # * Escaped for the raw paragraph composition in _event_field: a
        # * formatted date carries no metacharacters, a plain-mode unknown
        # * fallback someday might.
        date_s = esc(date_or_unknown(raw_ts, locale))
        time_s = esc(time_or_unknown(raw_ts, locale))
        chat_id = record.get("chat_id", 0)
        group_title = _group_title(titles, chat_id, locale)
        admin_id = record.get("actor_user_id", 0)
        admin_fallback = t("checking.profile.admin_fallback", locale, plain=True)
        admin_name = admin_name_map.get(admin_id, "")
        if kind == "mute":
            requested_secs = record.get("requested_duration_secs")
            stored_secs = record.get("duration_secs")
            requested = _duration_text(
                requested_secs if isinstance(requested_secs, int) else stored_secs,
                locale,
            )
            stored = _duration_text(stored_secs, locale)
            summary = bold(f"{base_idx + i}. {group_title}")
            body_lines = [
                _event_field("checking.events.date_label", date_s, locale),
                _event_field("checking.events.time_label", time_s, locale),
                _event_field(
                    "checking.events.reason_label",
                    reason_markup(record.get("reason"), locale),
                    locale,
                ),
                _event_field(
                    "checking.events.admin_label",
                    user_ref(admin_id, admin_name or admin_fallback, mention_url=False),
                    locale,
                ),
                _event_field("checking.events.duration_label", code(requested), locale),
            ]
            if stored != requested:
                body_lines.append(
                    _event_field("checking.events.stored_label", code(stored), locale)
                )
            cards.append(details(summary, "\n".join(body_lines)))
            continue
        failed = record.get("status") == "failed"
        status_label = t(
            "checking.events.status_pending"
            if failed
            else "checking.events.status_done",
            locale,
            plain=True,
        )
        status = highlight(status_label) if failed else bold(status_label)
        summary = bold(f"{base_idx + i}. {group_title}")
        body_lines = [
            _event_field("checking.events.date_label", date_s, locale),
            _event_field("checking.events.time_label", time_s, locale),
            _event_field(
                "checking.events.reason_label",
                reason_markup(record.get("reason"), locale),
                locale,
            ),
            _event_field(
                "checking.events.admin_label",
                user_ref(admin_id, admin_name or admin_fallback, mention_url=False),
                locale,
            ),
            _event_field("checking.events.status_label", status, locale),
        ]
        if failed:
            body_lines.append(paragraph(t("checking.events.kick_failed", locale)))
        cards.append(details(summary, "\n".join(body_lines)))
    nav = nav_row(page, total_pages, cb_prefix, locale)
    parts = [title_text, *cards]
    if count_failed:
        parts.append(caveat_footer(locale))
    parts.append(
        record_footer(locale, total=total, page=page + 1, total_pages=total_pages)
    )
    return "\n".join(parts), check_paged_markup(nav, check_back_row(target_id, locale))
