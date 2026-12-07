# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Ban and appeal list surfaces of the /check command."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from pyrogram.types import InlineKeyboardMarkup

from tcbot import database as db
from tcbot.modules.helper.ban_info import build_ban_detail
from tcbot.modules.helper.buttons import (
    back_to_module_btn,
    check_back_markup,
    detail_btn,
    paged_drill_btn,
)
from tcbot.modules.helper.menus.check.common import (
    BAN_LIST_REASON_LEN,
    StatusEmphasis,
    appeal_ts,
    ban_ts,
    caveat_footer,
    emphasis_markup,
    panel_title,
    reason_markup,
    record_footer,
    status_markup,
)
from tcbot.modules.helper.pipelines.check_common import PAGE_SIZE, paged_records
from tcbot.modules.helper.rich.button import mention_button as user_ref
from tcbot.modules.helper.rich.formats import code, paragraph
from tcbot.modules.helper.rich.style import bold
from tcbot.modules.helper.rich.table import TableCell, table, table_cell
from tcbot.utils.i18n import Safe, t

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

# * Detail buttons hold three per row so a long ban history keeps a compact
# * numbered grid above its Prev/Next row.
_BTNS_PER_ROW = 3


class CheckBansMixin:
    """Ban and appeal drill-down builders."""

    @classmethod
    async def bans_list(
        cls, target_id: int, page: int, locale: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Paginated list of every ban with detail buttons per item."""
        return await _ban_list_render(
            target_id,
            page,
            locale,
            db_call=db.bans_db.user_bans,
            count_call=db.bans_db.user_ban_count,
            key_prefix="bans",
            nav_prefix="check_bans",
            active_key="active",
            inactive_key="inactive",
            active_emphasis="mark",
            ts=ban_ts,
            show_reason=True,
        )

    @classmethod
    async def ban_detail(
        cls, target_id: int, ban_id: str, locale: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Show a single ban full detail."""
        try:
            ban = await db.bans_db.get_ban(ban_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            text = t(
                "checking.bans.db_fail",
                locale,
                ban=Safe(code(ban_id)),
            )
            return paragraph(text), back_to_module_btn(
                f"check_bans:{target_id}:0", locale
            )
        if not ban or ban.get("target_user_id") != target_id:
            text = t(
                "checking.bans.not_found",
                locale,
                ban=Safe(code(ban_id)),
            )
            return paragraph(text), back_to_module_btn(
                f"check_bans:{target_id}:0", locale
            )
        text, proof_link = await build_ban_detail(ban, locale=locale)
        return text, detail_btn(
            back_callback=f"check_bans:{target_id}:0",
            proof_link=proof_link,
            appeal_link=ban.get("appeal_link"),
            locale=locale,
        )

    @classmethod
    async def appeals_list(
        cls, target_id: int, page: int, locale: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Paginated list of every ban that ever had an appeal."""
        return await _ban_list_render(
            target_id,
            page,
            locale,
            db_call=db.bans_db.user_appealable_bans,
            count_call=db.bans_db.user_appeal_count,
            key_prefix="appeals_list",
            nav_prefix="check_appeals",
            status_cell=lambda ban: _appeal_status_cell(ban, locale),
            ts=appeal_ts,
        )


def _appeal_status_cell(ban: dict[str, Any], locale: str | None) -> str:
    """Render the latest appeal's real state instead of the ban's active flag."""
    status = str(ban.get("appeal_status") or "")
    key, emphasis = (
        ("approved", "bold")
        if status == "accepted"
        else ("rejected", "italic")
        if status == "rejected"
        else ("withdrawn", "italic")
        if status == "withdrawn"
        else ("pending", "mark")
    )
    return emphasis_markup(
        t(f"checking.appeals_list.{key}", locale, plain=True), emphasis
    )


async def _ban_list_render(
    target_id: int,
    page: int,
    locale: str | None,
    *,
    db_call: Callable[..., Awaitable[list[Any]]],
    count_call: Callable[[int], Awaitable[int]],
    key_prefix: str,
    nav_prefix: str,
    status_cell: Callable[[dict[str, Any]], str] | None = None,
    active_key: str = "active",
    inactive_key: str = "inactive",
    active_emphasis: StatusEmphasis = "mark",
    inactive_emphasis: StatusEmphasis = "italic",
    ts: Callable[..., tuple[str, str]],
    show_reason: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    """Render one paginated ban or appeal table with numbered detail buttons.

    ``status_cell`` renders the status column for a record whose state is not
    the ban's active flag (the appeal list); the active/inactive keys apply
    only to the ban list.
    """
    paged = await paged_records(
        target_id,
        page,
        db_call=db_call,
        count_call=count_call,
        log_label=key_prefix,
    )
    total, total_pages, page = paged.total, paged.total_pages, paged.page
    display_name, count_failed = paged.display_name, paged.count_failed
    chunk = paged.records
    heading = panel_title(locale, f"checking.{key_prefix}.title")
    if not chunk:
        if count_failed or paged.fetch_failed:
            return "\n".join(
                (heading, paragraph(t("checking.shared.db_fail", locale)))
            ), check_back_markup(target_id, locale)
        body = t(
            f"checking.{key_prefix}.empty_body",
            locale,
            user=Safe(
                user_ref(
                    target_id,
                    display_name or t("common.action.unknown_user", locale, plain=True),
                    mention_url=False,
                )
            ),
        )
        parts = [heading, paragraph(body)]
        return "\n".join(parts), check_back_markup(target_id, locale)
    headers: list[str | TableCell] = [
        table_cell(
            t("checking.table.number", locale, plain=True),
            header=True,
            align="center",
        ),
        table_cell(
            t("checking.table.ban", locale, plain=True), header=True, align="center"
        ),
        table_cell(
            t("checking.table.status", locale, plain=True), header=True, align="center"
        ),
    ]
    if show_reason:
        headers.append(
            table_cell(t("checking.table.reason", locale, plain=True), header=True)
        )
    headers.append(
        table_cell(
            t("checking.table.date", locale, plain=True), header=True, align="center"
        )
    )
    headers.append(
        table_cell(
            t("checking.table.time", locale, plain=True), header=True, align="center"
        )
    )
    items: list[tuple[str, str]] = []
    base_idx = page * PAGE_SIZE
    rows: list[list[str | TableCell]] = []
    for i, ban in enumerate(chunk, start=1):
        row: list[str | TableCell] = [
            table_cell(bold(str(base_idx + i)), align="center", raw=True),
            table_cell(
                code(str(ban.get("ban_id") or "-")),
                align="center",
                raw=True,
            ),
            table_cell(
                status_cell(ban)
                if status_cell is not None
                else status_markup(
                    key_prefix,
                    is_active=bool(ban.get("is_active")),
                    locale=locale,
                    active_key=active_key,
                    inactive_key=inactive_key,
                    active_emphasis=active_emphasis,
                    inactive_emphasis=inactive_emphasis,
                ),
                align="center",
                raw=True,
            ),
        ]
        if show_reason:
            row.append(
                table_cell(
                    reason_markup(ban.get("reason"), locale, BAN_LIST_REASON_LEN),
                    valign="top",
                    raw=True,
                )
            )
        item_date, item_time = ts(ban, locale)
        row.append(table_cell(item_date, align="center"))
        row.append(table_cell(item_time, align="center"))
        rows.append(row)
        items.append(
            (
                str(base_idx + i),
                f"check_ban_item:{target_id}:{ban.get('ban_id', '')}",
            )
        )
    parts = [
        heading,
        table(headers, rows, compact=True, striped=True, default_valign="middle"),
        record_footer(locale, total=total, page=page + 1, total_pages=total_pages),
    ]
    if count_failed or paged.fetch_failed:
        parts.append(caveat_footer(locale))
    return "\n".join(parts), paged_drill_btn(
        items,
        page=page,
        total_pages=total_pages,
        nav_prefix=f"{nav_prefix}:{target_id}",
        back_callback=f"check_main:{target_id}",
        per_row=_BTNS_PER_ROW,
        locale=locale,
    )
