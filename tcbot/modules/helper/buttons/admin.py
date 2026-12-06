# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Promotion and demotion buttons."""

from __future__ import annotations

from pyrogram.enums import ButtonStyle as KeyboardButtonStyle
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from tcbot import database as db
from tcbot.utils.i18n import t


def promote_role_btn(
    target_id: int,
    available_roles: list[str],
    locale: str | None = None,
    executor_id: int | None = None,
) -> InlineKeyboardMarkup:
    """Role picker for /tcpromote without a role argument.

    Labels render from ROLE_LABEL verbatim: ranks are canonical English
    identifiers like commands, per the translator contract. When
    *executor_id* is given the role buttons and the Cancel button carry it
    (``promo_role:{role}:{target}:{executor}`` and
    ``promo_role_cancel:{target}:{executor}``) so the handlers can refuse a
    different tapper; without it the legacy shapes are kept for callers
    that have no owner to record.
    """
    buttons = [
        InlineKeyboardButton(
            db.users_roles.ROLE_LABEL[r],
            callback_data=(
                f"promo_role:{r}:{target_id}:{executor_id}"
                if executor_id is not None
                else f"promo_role:{r}:{target_id}"
            ),
            style=KeyboardButtonStyle.PRIMARY,
        )
        for r in available_roles
        if r in db.users_roles.ROLE_LABEL
    ]
    rows: list[list[InlineKeyboardButton]] = [
        buttons[i : i + 2] for i in range(0, len(buttons), 2)
    ]
    cancel_data = (
        f"promo_role_cancel:{target_id}:{executor_id}"
        if executor_id is not None
        else f"promo_role_cancel:{target_id}"
    )
    rows.append(
        [
            InlineKeyboardButton(
                t("button.cancel", locale, plain=True),
                callback_data=cancel_data,
                style=KeyboardButtonStyle.DANGER,
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def role_change_btn(
    target_id: int,
    available_roles: list[str],
    current_role: str | None,
    locale: str | None = None,
    executor_id: int | None = None,
) -> InlineKeyboardMarkup:
    """Role picker for an existing staff member, excluding the role held."""
    roles = [r for r in available_roles if r != current_role]
    buttons = [
        InlineKeyboardButton(
            db.users_roles.ROLE_LABEL[r],
            callback_data=(
                f"role_change:{r}:{target_id}:{executor_id}"
                if executor_id is not None
                else f"role_change:{r}:{target_id}"
            ),
            style=KeyboardButtonStyle.PRIMARY,
        )
        for r in roles
        if r in db.users_roles.ROLE_LABEL
    ]
    rows: list[list[InlineKeyboardButton]] = [
        buttons[i : i + 2] for i in range(0, len(buttons), 2)
    ]
    cancel_data = (
        f"role_change_cancel:{target_id}:{executor_id}"
        if executor_id is not None
        else f"role_change_cancel:{target_id}"
    )
    rows.append(
        [
            InlineKeyboardButton(
                t("button.cancel", locale, plain=True),
                callback_data=cancel_data,
                style=KeyboardButtonStyle.DANGER,
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


def demote_confirm_btn(
    target_id: int, locale: str | None = None, executor_id: int | None = None
) -> InlineKeyboardMarkup:
    """Demotion confirmation: Confirm plus Cancel.

    When *executor_id* is given both buttons carry it
    (``demote_confirm:{target}:{executor}`` and
    ``demote_cancel:{target}:{executor}``) so the handlers can refuse a
    different tapper; without it the legacy two-part shapes are kept.
    """
    cancel_data = (
        f"demote_cancel:{target_id}:{executor_id}"
        if executor_id is not None
        else f"demote_cancel:{target_id}"
    )
    confirm_data = (
        f"demote_confirm:{target_id}:{executor_id}"
        if executor_id is not None
        else f"demote_confirm:{target_id}"
    )
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("button.confirm", locale, plain=True),
                    callback_data=confirm_data,
                    style=KeyboardButtonStyle.DANGER,
                ),
                InlineKeyboardButton(
                    t("button.cancel", locale, plain=True),
                    callback_data=cancel_data,
                    style=KeyboardButtonStyle.DANGER,
                ),
            ]
        ]
    )


def promo_decision_btn(
    request_id: str, locale: str | None = None
) -> InlineKeyboardMarkup:
    """Approve/Reject keyboard for promotion review cards."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("button.approve", locale, plain=True),
                    callback_data=f"promo_approve:{request_id}",
                    style=KeyboardButtonStyle.SUCCESS,
                ),
                InlineKeyboardButton(
                    t("button.reject", locale, plain=True),
                    callback_data=f"promo_reject:{request_id}",
                    style=KeyboardButtonStyle.DANGER,
                ),
            ]
        ]
    )
