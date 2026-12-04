# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Stats main menu and back-button rows."""

from __future__ import annotations

from pyrogram.enums import ButtonStyle as KeyboardButtonStyle
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from tcbot.modules.helper.buttons.common import (
    back_close_row,
    back_markup,
    close_btn,
)
from tcbot.utils.i18n import t


def stats_main_btn(
    *,
    show_users: bool = False,
    show_staff: bool = False,
    locale: str | None = None,
) -> InlineKeyboardMarkup:
    """Top-level /tcstats menu: Staff / Bans / Chats drill-downs.

    The drill-down panes enumerate federation-wide records, so their
    buttons render for TC Staff only; the ``stats_*`` callbacks enforce
    the same gate, so a stale or crafted tap still cannot open them. The
    Users list exposes every cached user ID and stays Owner only.
    """
    rows: list[list[InlineKeyboardButton]] = []
    # * The Users list is the widest read-only pane, so the Owner reaches it
    # * first. Staff keep the roster and ban list on one row, then the group
    # * list; a non-staff viewer only receives the Close button.
    if show_users:
        rows.append(
            [
                InlineKeyboardButton(
                    t("stats.button.users", locale, plain=True),
                    callback_data="stats_users:0",
                    style=KeyboardButtonStyle.PRIMARY,
                )
            ]
        )
    if show_staff:
        rows.append(
            [
                InlineKeyboardButton(
                    t("stats.button.roster", locale, plain=True),
                    callback_data="stats_admins",
                    style=KeyboardButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    t("stats.button.bans", locale, plain=True),
                    callback_data="stats_bans:0",
                    style=KeyboardButtonStyle.PRIMARY,
                ),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    t("stats.button.chats", locale, plain=True),
                    callback_data="stats_chats:0",
                    style=KeyboardButtonStyle.PRIMARY,
                ),
            ]
        )
    rows.append([close_btn(locale)])
    return InlineKeyboardMarkup(rows)


def stats_back_btn(locale: str | None = None) -> InlineKeyboardMarkup:
    """Single Back button returning to the stats main menu."""
    return back_markup("stats_main", locale)


def stats_back_close_btn(locale: str | None = None) -> InlineKeyboardMarkup:
    """Back to the stats menu plus Close for a read-only stats panel."""
    return InlineKeyboardMarkup([back_close_row("stats_main", locale)])
