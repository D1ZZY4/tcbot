# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Active-ban list surface of the stats menu."""

from __future__ import annotations

import asyncio

from pyrogram.types import InlineKeyboardMarkup

from tcbot import database as db
from tcbot.modules.helper.buttons import (
    stats_back_btn,
    stats_list_nav_btn,
    stats_search_row,
)
from tcbot.modules.helper.menus.check.common import reason_markup
from tcbot.modules.helper.menus.stats.common import (
    PAGE_SIZE,
    REASON_PREVIEW_LEN,
    title,
)
from tcbot.modules.helper.rich.button import mention_button as user_ref
from tcbot.modules.helper.rich.formats import code, footer, paragraph
from tcbot.modules.helper.rich.table import TableCell, table, table_cell
from tcbot.utils.i18n import t
from tcbot.utils.logger import get_logger
from tcbot.utils.pagination import clamp_page
from tcbot.utils.time_and_date import date_or_unknown, time_or_unknown

log = get_logger(__name__)


class BanViews:
    """Paginated active-ban table; each row carries the ban details."""

    @classmethod
    async def bans_list(
        cls, page: int, locale: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Paginated table of every active federation ban."""
        try:
            total = await db.bans_db.active_ban_count()
            total_pages, page = clamp_page(total, page, PAGE_SIZE)
            chunk = await db.bans_db.active_bans_page(page * PAGE_SIZE, PAGE_SIZE)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("stats bans_list read failed: %s", exc)
            return "\n".join(
                (
                    title(locale, "stats.bans_view.title"),
                    paragraph(t("stats.error.db_fail", locale)),
                )
            ), stats_back_btn(locale)
        if total == 0:
            return "\n".join(
                (
                    title(locale, "stats.bans_view.title"),
                    paragraph(t("stats.bans_view.empty_body", locale)),
                )
            ), stats_back_btn(locale)
        uids = [b.get("target_user_id", 0) for b in chunk]
        mention_map = await db.users_cache.get_mention_data_batch(uids) if uids else {}
        rows: list[list[str | TableCell]] = []
        unknown = t("common.action.unknown_user", locale, plain=True)
        for ban in chunk:
            uid = ban.get("target_user_id", 0)
            fname, uname = mention_map.get(uid, ("", None))
            name = fname or unknown
            reason = reason_markup(ban.get("reason"), locale, REASON_PREVIEW_LEN)
            banned_at = ban.get("timestamp")
            rows.append(
                [
                    table_cell(
                        user_ref(uid, name, username=uname, mention_url=False), raw=True
                    ),
                    table_cell(code(str(uid)), align="center", raw=True),
                    table_cell(
                        code(str(ban.get("ban_id") or "-")),
                        align="center",
                        raw=True,
                    ),
                    table_cell(reason, valign="top", raw=True),
                    table_cell(date_or_unknown(banned_at, locale), align="center"),
                    table_cell(time_or_unknown(banned_at, locale), align="center"),
                ]
            )
        body = table(
            [
                table_cell(t("stats.table.user", locale, plain=True), header=True),
                table_cell(
                    t("stats.table.id", locale, plain=True), header=True, align="center"
                ),
                table_cell(
                    t("stats.table.ban", locale, plain=True),
                    header=True,
                    align="center",
                ),
                table_cell(t("stats.table.reason", locale, plain=True), header=True),
                table_cell(
                    t("stats.table.date", locale, plain=True),
                    header=True,
                    align="center",
                ),
                table_cell(
                    t("stats.table.time", locale, plain=True),
                    header=True,
                    align="center",
                ),
            ],
            rows,
            compact=True,
            striped=True,
            default_valign="middle",
        )
        text = "\n".join(
            (
                title(locale, "stats.bans_view.title"),
                body,
                footer(
                    t(
                        "stats.bans_view.footer",
                        locale,
                        n=total,
                        page=page + 1,
                        pages=total_pages,
                        plain=True,
                    )
                ),
            )
        )
        return text, stats_list_nav_btn(
            page,
            total_pages,
            "stats_bans",
            extra_row=stats_search_row(locale),
            locale=locale,
        )
