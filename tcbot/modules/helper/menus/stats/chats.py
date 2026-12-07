# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Connected-group list surface of the stats menu."""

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
from tcbot.utils.pagination import paginate
from tcbot.utils.text import truncate
from tcbot.utils.time_and_date import date_or_unknown, time_or_unknown

log = get_logger(__name__)


class ChatViews:
    """Paginated connected-group table; each row carries the group details."""

    @classmethod
    async def chats_list(
        cls, page: int, locale: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Paginated table of every active connected group."""
        try:
            groups = await db.groups_db.active_groups()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("stats chats_list read failed: %s", exc)
            return "\n".join(
                (
                    title(locale, "stats.chats.title"),
                    paragraph(t("stats.error.db_fail", locale)),
                )
            ), stats_back_btn(locale)
        # * active_groups() carries no ORDER BY; sorting before paging keeps a
        # * row from being duplicated or skipped when the cache refreshes
        # * between two taps.
        groups = sorted(groups, key=lambda grp: int(grp.get("chat_id", 0)))
        chunk, total_pages, page = paginate(groups, page, PAGE_SIZE)
        if not groups:
            return "\n".join(
                (
                    title(locale, "stats.chats.title"),
                    paragraph(t("stats.chats.empty_body", locale)),
                )
            ), stats_back_btn(locale)
        mention_map = await db.users_cache.get_mention_data_batch(
            [grp.get("added_by", 0) for grp in chunk]
        )
        rows: list[list[str | TableCell]] = []
        unknown = t("common.action.unknown_user", locale, plain=True)
        for grp in chunk:
            chat_id = grp.get("chat_id", 0)
            group_title = truncate(
                grp.get("title")
                or t("common.action.unknown_title", locale, plain=True),
                64,
            )
            added_by = grp.get("added_by", 0)
            fname, uname = mention_map.get(added_by, ("", None))
            added_at = grp.get("added_date")
            rows.append(
                [
                    table_cell(group_title),
                    table_cell(code(str(chat_id)), align="center", raw=True),
                    table_cell(
                        user_ref(
                            added_by,
                            fname or unknown,
                            username=uname,
                            mention_url=False,
                        ),
                        raw=True,
                    ),
                    table_cell(date_or_unknown(added_at, locale), align="center"),
                    table_cell(time_or_unknown(added_at, locale), align="center"),
                ]
            )
        text = "\n".join(
            (
                title(locale, "stats.chats.title"),
                table(
                    [
                        table_cell(
                            t("stats.table.group", locale, plain=True), header=True
                        ),
                        table_cell(
                            t("stats.table.id", locale, plain=True),
                            header=True,
                            align="center",
                        ),
                        table_cell(
                            t("stats.table.connected_by", locale, plain=True),
                            header=True,
                        ),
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
                ),
                footer(
                    t(
                        "stats.chats.footer",
                        locale,
                        n=len(groups),
                        page=page + 1,
                        pages=total_pages,
                        plain=True,
                    )
                ),
            )
        )
        return text, stats_list_nav_btn(page, total_pages, "stats_chats", locale=locale)
