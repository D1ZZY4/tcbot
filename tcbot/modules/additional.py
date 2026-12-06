# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Additional links callback: shows official channels and groups from the start menu."""

from __future__ import annotations

from pyrogram.types import InlineKeyboardMarkup

from tcbot import cfg
from tcbot.modules.helper import buttons, decorators
from tcbot.modules.helper.context import Ctx
from tcbot.modules.helper.handlers import CallbackQueryHandler
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.rich.block import blocks
from tcbot.modules.helper.rich.edit_msg import ack_and_render
from tcbot.utils.i18n import t

# ─────────────────────── Additional Message ─────────────────────── #


def additional_msg(locale: str | None = None) -> str:
    """Render the additional-links menu as real rich paragraphs.

    The catalog text is newline-separated. Without the block converter the
    rich transport sends those newlines inside one HTML string, so Telegram
    folds the heading and the hint into a single line above the buttons.
    """
    return blocks(t("additional.msg.body", locale, community=cfg.community_name))


# ──────────────────────── Callback Handler ──────────────────────── #


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_additional_menu(ctx: Ctx) -> None:
    """Render the Additional Info page when the button is tapped."""
    q = ctx.callback_query
    if q is None:
        return

    # * Acknowledge in parallel with the locale read and the four link
    # * resolutions instead of awaiting them before the tap is answered.
    async def _render() -> tuple[str, InlineKeyboardMarkup]:
        locale = await locale_for_update(ctx)
        return additional_msg(locale), await buttons.additional_menu_btn(
            ctx.bot, locale
        )

    await ack_and_render(q, _render())


# ──────────────────────────── Handlers ──────────────────────────── #

__handlers__ = [
    CallbackQueryHandler(on_additional_menu, pattern=r"^additional_menu$"),
]
