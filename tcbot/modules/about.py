# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""About callbacks: index and section pages from the start menu."""

from __future__ import annotations

from tcbot.modules.helper import buttons, decorators
from tcbot.modules.helper.context import Ctx
from tcbot.modules.helper.handlers import CallbackQueryHandler
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.menus.info import (
    about_msg,
    about_section_labels,
    about_section_msg,
)
from tcbot.modules.helper.rich.edit_msg import (
    ack_and_render,
    answer_ack,
    answer_alert,
    callback_text_of,
)
from tcbot.utils.i18n import DEFAULT_LOCALE, t

_SECTION_PREFIX = "about_section_"
_SECTION_COUNT = len(about_section_labels(DEFAULT_LOCALE))


# ──────────────────────── Callback Handler ────────────────────────


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_about_menu(ctx: Ctx) -> None:
    """Render the About section index when the About button is tapped."""
    q = ctx.callback_query
    if q is None:
        return

    async def _load():
        locale = await locale_for_update(ctx)
        return (
            about_msg(locale),
            buttons.about_sections_btn(about_section_labels(locale), locale),
        )

    await ack_and_render(q, _load())


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_about_section(ctx: Ctx) -> None:
    """Render one About section page."""
    q = ctx.callback_query
    if q is None:
        return
    data = callback_text_of(q)
    if not data:
        await answer_ack(q)
        return

    # * Parse and bounds are synchronous: invalid taps keep their localized
    # * alert (which reserves the single answer), valid taps ack first.
    try:
        idx = int(data[len(_SECTION_PREFIX) :])
    except ValueError:
        await answer_alert(
            q,
            t(
                "about.error.invalid_section",
                await locale_for_update(ctx),
                plain=True,
            ),
        )
        return
    if idx < 0 or idx >= _SECTION_COUNT:
        await answer_alert(
            q,
            t("about.error.not_found", await locale_for_update(ctx), plain=True),
        )
        return

    async def _load():
        locale = await locale_for_update(ctx)
        return (
            about_section_msg(idx, locale),
            buttons.back_to_about_btn(locale),
        )

    await ack_and_render(q, _load())


# ──────────────────────────── Handlers ──────────────────────────── #

__handlers__ = [
    CallbackQueryHandler(on_about_menu, pattern=r"^about_menu$"),
    CallbackQueryHandler(on_about_section, pattern=rf"^{_SECTION_PREFIX}\d+$"),
]
