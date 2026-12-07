# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Cached-user list surface of the stats menu."""

from __future__ import annotations

import asyncio

from pyrogram.types import InlineKeyboardMarkup

from tcbot import database as db
from tcbot.modules.helper.buttons import stats_back_btn, stats_list_nav_btn
from tcbot.modules.helper.menus.stats.common import PAGE_SIZE, title
from tcbot.modules.helper.rich.button import mention_button as user_ref
from tcbot.modules.helper.rich.formats import code, footer, paragraph
from tcbot.modules.helper.rich.table import TableCell, table, table_cell
from tcbot.utils.i18n import t
from tcbot.utils.logger import get_logger
from tcbot.utils.pagination import clamp_page
from tcbot.utils.text import truncate
from tcbot.utils.time_and_date import date_or_unknown, time_or_unknown

log = get_logger(__name__)


class PeopleViews:
    """Paginated user table; every row carries the full cached profile."""

    @classmethod
    async def users_list(
        cls, page: int, locale: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Paginated table of every cached user, with details in each row."""
        try:
            total = await db.users_cache.total_users()
            total_pages, page = clamp_page(total, page, PAGE_SIZE)
            chunk = await db.users_cache.all_users_page(
                skip=page * PAGE_SIZE, limit=PAGE_SIZE
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("stats users_list read failed: %s", exc)
            return "\n".join(
                (
                    title(locale, "stats.users.title"),
                    paragraph(t("stats.error.db_fail", locale)),
                )
            ), stats_back_btn(locale)
        if total == 0:
            return "\n".join(
                (
                    title(locale, "stats.users.title"),
                    paragraph(t("stats.users.empty_body", locale)),
                )
            ), stats_back_btn(locale)
        unknown = t("common.action.unknown_user", locale, plain=True)
        rows: list[list[str | TableCell]] = []
        for u in chunk:
            uid = u.get("user_id", 0)
            stored_name = u.get("first_name") or ""
            fname = (
                unknown
                if db.users_cache.is_placeholder_name(stored_name)
                else stored_name
            )
            uname = u.get("username")
            fname = truncate(fname, 64)
            last_seen = u.get("last_seen_at")
            rows.append(
                [
                    table_cell(
                        user_ref(uid, fname, username=uname, mention_url=False),
                        raw=True,
                    ),
                    table_cell(code(str(uid)), align="center", raw=True),
                    table_cell(truncate(uname, 32) if uname else "-"),
                    table_cell(date_or_unknown(last_seen, locale), align="center"),
                    table_cell(time_or_unknown(last_seen, locale), align="center"),
                ]
            )
        body = table(
            [
                table_cell(t("stats.table.user", locale, plain=True), header=True),
                table_cell(
                    t("stats.table.id", locale, plain=True), header=True, align="center"
                ),
                table_cell(t("stats.table.username", locale, plain=True), header=True),
                table_cell(
                    t("stats.table.last_seen_date", locale, plain=True),
                    header=True,
                    align="center",
                ),
                table_cell(
                    t("stats.table.last_seen_time", locale, plain=True),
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
                title(locale, "stats.users.title"),
                body,
                footer(
                    t(
                        "stats.users.footer",
                        locale,
                        n=total,
                        page=page + 1,
                        pages=total_pages,
                        plain=True,
                    )
                ),
            )
        )
        return text, stats_list_nav_btn(page, total_pages, "stats_users", locale=locale)
