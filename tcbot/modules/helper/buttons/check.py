# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Check-profile dashboard, warn lists, and check-me detail buttons."""

from __future__ import annotations

from pyrogram.enums import ButtonStyle as KeyboardButtonStyle
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from tcbot.modules.helper.buttons.common import back_button, back_row
from tcbot.modules.helper.rich.link import appeal_deep_link
from tcbot.modules.helper.rich.style import truncate
from tcbot.utils.i18n import Safe, t

# * Warn button titles embed the group name; cap it so a long title cannot
# * blow up the button layout.
_WARN_GROUP_TITLE_MAX: int = 24


def check_back_row(
    target_id: int, locale: str | None = None
) -> list[InlineKeyboardButton]:
    """Single Back button row returning to the /check profile."""
    return back_row(f"check_main:{target_id}", locale)


def check_warns_back_row(
    target_id: int, locale: str | None = None
) -> list[InlineKeyboardButton]:
    """Single Back button row returning to the warns-by-group list."""
    return back_row(f"check_warns:{target_id}", locale)


def check_back_markup(
    target_id: int, locale: str | None = None
) -> InlineKeyboardMarkup:
    """Profile card: Back-to-profile keyboard (back row only)."""
    return InlineKeyboardMarkup([check_back_row(target_id, locale)])


def check_paged_markup(
    nav_row: list[InlineKeyboardButton] | None,
    back_row: list[InlineKeyboardButton],
) -> InlineKeyboardMarkup:
    """Assemble a paged check list: optional nav row above the back row."""
    rows: list[list[InlineKeyboardButton]] = []
    if nav_row:
        rows.append(nav_row)
    rows.append(back_row)
    return InlineKeyboardMarkup(rows)


def check_warn_groups_btn(
    target_id: int,
    groups: list[tuple[str, int, int]],
    locale: str | None = None,
) -> InlineKeyboardMarkup:
    """Warns-by-group list: one drill-in button per group plus back row."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                t(
                    "checking.warns.group_button",
                    locale,
                    title=truncate(title, _WARN_GROUP_TITLE_MAX),
                    n=count,
                    plain=True,
                ),
                callback_data=f"check_warn_chat:{target_id}:{cid}:0",
                style=KeyboardButtonStyle.PRIMARY,
            )
        ]
        for title, count, cid in groups
    ]
    rows.append(check_back_row(target_id, locale))
    return InlineKeyboardMarkup(rows)


def _short_count(value: int | Safe) -> str:
    """Return a compact count, or ``?`` when the read failed.

    A failed count is not a number. Keeping the detailed explanation in the
    profile table prevents the keyboard from growing a sentence per button.
    """
    return "?" if isinstance(value, Safe) else str(value)


def check_profile_btn(
    target_id: int,
    *,
    ban_total: int | Safe,
    appeal_total: int | Safe,
    fed_warn_total: int | Safe,
    kick_total: int | Safe,
    mute_total: int | Safe,
    locale: str | None = None,
) -> InlineKeyboardMarkup:
    """Check-profile dashboard: Bans/Appeals, Warnings, Kicks/Mutes."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t(
                        "checking.profile.button.bans",
                        locale,
                        n=_short_count(ban_total),
                        plain=True,
                    ),
                    callback_data=f"check_bans:{target_id}:0",
                    style=KeyboardButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    t(
                        "checking.profile.button.appeals",
                        locale,
                        n=_short_count(appeal_total),
                        plain=True,
                    ),
                    callback_data=f"check_appeals:{target_id}:0",
                    style=KeyboardButtonStyle.PRIMARY,
                ),
            ],
            [
                InlineKeyboardButton(
                    t(
                        "checking.profile.button.warnings",
                        locale,
                        n=_short_count(fed_warn_total),
                        plain=True,
                    ),
                    callback_data=f"check_warns:{target_id}",
                    style=KeyboardButtonStyle.PRIMARY,
                ),
            ],
            [
                InlineKeyboardButton(
                    t(
                        "checking.profile.button.kicks",
                        locale,
                        n=_short_count(kick_total),
                        plain=True,
                    ),
                    callback_data=f"check_kicks:{target_id}:0",
                    style=KeyboardButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    t(
                        "checking.profile.button.mutes",
                        locale,
                        n=_short_count(mute_total),
                        plain=True,
                    ),
                    callback_data=f"check_mutes:{target_id}:0",
                    style=KeyboardButtonStyle.PRIMARY,
                ),
            ],
        ]
    )


def checkme_ban_btn(
    bot_username: str,
    ban_id: str,
    proof_link: str | None = None,
    locale: str | None = None,
) -> InlineKeyboardMarkup | None:
    """Summary view: Details | Proof on row one, Appeal on row two."""
    if not bot_username:
        return None
    appeal_url = appeal_deep_link(bot_username, ban_id)
    row1 = [
        InlineKeyboardButton(
            t("button.details", locale, plain=True),
            callback_data=f"checkme_detail:{ban_id}",
            style=KeyboardButtonStyle.PRIMARY,
        )
    ]
    if proof_link:
        row1.append(
            InlineKeyboardButton(
                t("button.proof", locale, plain=True),
                url=proof_link,
                style=KeyboardButtonStyle.PRIMARY,
            )
        )
    return InlineKeyboardMarkup(
        [
            row1,
            [
                InlineKeyboardButton(
                    t("button.appeal", locale, plain=True),
                    url=appeal_url,
                    style=KeyboardButtonStyle.PRIMARY,
                )
            ],
        ]
    )


def checkme_detail_back_btn(
    ban_id: str,
    proof_link: str | None = None,
    locale: str | None = None,
) -> InlineKeyboardMarkup:
    """Detail view: optional Proof on row one, Back on row two."""
    rows: list[list[InlineKeyboardButton]] = []
    if proof_link:
        rows.append(
            [
                InlineKeyboardButton(
                    t("button.proof", locale, plain=True),
                    url=proof_link,
                    style=KeyboardButtonStyle.PRIMARY,
                )
            ]
        )
    rows.append([back_button(f"checkme_back:{ban_id}", locale)])
    return InlineKeyboardMarkup(rows)
