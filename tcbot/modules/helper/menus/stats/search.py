# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Ban search surface of the stats menu, plus its in-flight prompt state."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from pyrogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from tcbot import database as db
from tcbot.modules.helper.buttons import (
    stats_search_panel_btn,
    stats_search_results_nav_btn,
)
from tcbot.modules.helper.context import chat_id_of
from tcbot.modules.helper.menus.check.common import reason_markup
from tcbot.modules.helper.menus.stats.common import (
    REASON_PREVIEW_LEN,
    SEARCH_LIMIT,
    title,
)
from tcbot.modules.helper.rich.button import mention_button as user_ref
from tcbot.modules.helper.rich.formats import code, paragraph
from tcbot.modules.helper.rich.table import TableCell, table, table_cell
from tcbot.utils.i18n import t
from tcbot.utils.time_and_date import date_or_unknown, monotonic, time_or_unknown

if TYPE_CHECKING:
    from tcbot.database.documents import BanDoc
    from tcbot.modules.helper.context import Ctx

# * A search prompt owns the next typed line only for a short window. The
# * conversation store lives for an hour, so a bare boolean would capture
# * unrelated group text long after the panel was replaced or abandoned.
_SEARCH_INPUT_TTL_S: float = 120.0
SEARCH_QUERY_MAX: int = 100
SEARCH_KEY = "stats_search_active"
SEARCH_DEADLINE_KEY = "stats_search_deadline"
RESULTS_KEY = "stats_search_results"
CAPPED_KEY = "stats_search_capped"
MSG_KEY = "stats_search_msg_id"
CHAT_KEY = "stats_search_chat_id"


class SearchViews:
    """Search prompt lifecycle and result rendering for active bans."""

    @staticmethod
    def _search_panel_btn(locale: str | None = None) -> InlineKeyboardMarkup:
        """Search panel keyboard."""
        return stats_search_panel_btn(locale)

    @classmethod
    def open_search(
        cls,
        ctx: Ctx,
        q: CallbackQuery,
        locale: str | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Open the search prompt; remember chat/message for input edits."""
        text = "\n".join(
            (
                title(locale, "stats.search.title"),
                paragraph(t("stats.search.prompt", locale)),
            )
        )
        msg = q.message
        if not isinstance(msg, Message):
            return text, cls._search_panel_btn(locale)
        ud = cast("dict[str, object]", ctx.user_data)
        ud[SEARCH_KEY] = True
        ud[SEARCH_DEADLINE_KEY] = monotonic() + _SEARCH_INPUT_TTL_S
        ud[MSG_KEY] = msg.id
        ud[CHAT_KEY] = chat_id_of(msg.chat)
        return text, cls._search_panel_btn(locale)

    @staticmethod
    def clear_search(ctx: Ctx) -> None:
        """Forget any in-flight search context."""
        ud = cast("dict[str, object]", ctx.user_data)
        for key in (
            SEARCH_KEY,
            SEARCH_DEADLINE_KEY,
            RESULTS_KEY,
            CAPPED_KEY,
            MSG_KEY,
            CHAT_KEY,
            "stats_last_query",
        ):
            ud.pop(key, None)

    @classmethod
    async def search_run(cls, query: str) -> tuple[list[BanDoc], bool]:
        """Resolve a search query against active bans (ID or name match).

        Returns the matching bans and whether the name-match candidate list hit
        its cap, so the renderer can say the result may be incomplete instead
        of inferring it from the ban count.
        """
        q = query.strip()
        # * ASCII digits only: ``isdigit()`` also accepts characters such as
        # * superscripts that ``int()`` rejects, and an overlong token would
        # * overflow the bigint column as a confusing database error.
        if q.isascii() and q.isdigit():
            if len(q) > 19:
                return [], False
            user_id = int(q)
            if user_id <= 0:
                return [], False
            ban = await db.bans_db.get_active_ban(user_id)
            return ([ban] if ban else []), False
        matches = await db.users_cache.search_by_name(q, limit=SEARCH_LIMIT)
        if not matches:
            return [], False
        uids = [u.get("user_id", 0) for u in matches if u.get("user_id")]
        return await db.bans_db.active_bans_for_users(uids), len(
            matches
        ) >= SEARCH_LIMIT

    @classmethod
    async def search_results(
        cls,
        query: str,
        results: list[BanDoc],
        locale: str | None = None,
        *,
        capped: bool = False,
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Render search results as a table: empty state or full hits."""
        if not results:
            return "\n".join(
                (
                    title(locale, "stats.search.results_title"),
                    paragraph(t("stats.search.empty_body", locale, query=query)),
                )
            ), stats_search_results_nav_btn(locale)
        uids = [b.get("target_user_id", 0) for b in results]
        mention_map = await db.users_cache.get_mention_data_batch(uids)
        rows: list[list[str | TableCell]] = []
        unknown = t("common.action.unknown_user", locale, plain=True)
        for ban in results:
            uid = ban.get("target_user_id", 0)
            fname, uname = mention_map.get(uid, ("", None))
            name = fname or unknown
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
                    table_cell(
                        reason_markup(ban.get("reason"), locale, REASON_PREVIEW_LEN),
                        valign="top",
                        raw=True,
                    ),
                    table_cell(
                        date_or_unknown(ban.get("timestamp"), locale), align="center"
                    ),
                    table_cell(
                        time_or_unknown(ban.get("timestamp"), locale), align="center"
                    ),
                ]
            )
        body = table(
            [
                table_cell(t("stats.table.user", locale, plain=True), header=True),
                table_cell(
                    t("stats.table.id", locale, plain=True),
                    header=True,
                    align="center",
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
                title(locale, "stats.search.results_title"),
                paragraph(
                    t(
                        "stats.search.summary_capped"
                        if capped
                        else "stats.search.summary",
                        locale,
                        query=query,
                        n=len(results),
                    )
                ),
                body,
            )
        )
        return text, stats_search_results_nav_btn(locale)
