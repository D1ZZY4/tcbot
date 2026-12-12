# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Help command and callback handlers."""

from __future__ import annotations

import asyncio
import importlib

from pyrogram.types import CallbackQuery, InlineKeyboardMarkup

from tcbot import modules as modules_pkg
from tcbot.modules.helper import buttons, decorators
from tcbot.modules.helper.context import Ctx
from tcbot.modules.helper.handlers import CallbackQueryHandler, MessageHandler
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.rich.block import blocks
from tcbot.modules.helper.rich.edit_msg import (
    ack_and_render,
    answer_ack,
    answer_alert,
    callback_text_of,
)
from tcbot.modules.helper.rich.formats import code, divider, page_title, quote
from tcbot.modules.helper.rich.reply_msg import reply_rich
from tcbot.modules.helper.rich.style import bold
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger
from tcbot.utils.prefixes import build_prefixed_filters, parse_cmd_args
from tcbot.utils.text import esc

log = get_logger(__name__)


# ────────────────────── Help Content Builder ────────────────────── #


def _builder_help(
    locale: str | None = None,
) -> dict[str, tuple[str, str, list[tuple[str, str]]]]:
    """Collect help content from every loaded module in the given locale.

    Returns a dict keyed by ``help_<module>`` mapping to
    ``(display_name, overview_text, sections)``. Modules without a
    ``get_help(locale)`` builder (non-help modules) are simply skipped.
    """
    content: dict[str, tuple[str, str, list[tuple[str, str]]]] = {}
    # * Runtime access: importing this module must not pay discovery or
    # * configuration validation before the first /help render.
    for mod_name in modules_pkg.ALL_MODULES:
        try:
            mod = importlib.import_module(f"tcbot.modules.{mod_name}")
            get_help = getattr(mod, "get_help", None)
            if not callable(get_help):
                continue
            try:
                h: object = get_help(locale)
            except Exception as exc:
                # * A broken per-locale help entry must stay observable
                # * instead of silently vanishing from that locale's index.
                log.warning("get_help failed for %s: %s", mod_name, exc)
                h = None
            if isinstance(h, dict):
                content[f"help_{mod_name}"] = (
                    h["name"],
                    h["overview"],
                    list(h.get("sections", [])),
                )
        except Exception as exc:
            log.warning("Could not read help from %s: %s", mod_name, exc)
    return content


# ─────────────────────── Module-Level State ─────────────────────── #


def _topics_for_locale(
    locale: str | None,
    *,
    menu: bool,
    content: dict[str, tuple[str, str, list[tuple[str, str]]]] | None = None,
) -> list[tuple[str, str]]:
    """Build the help-index topic list in ``locale`` (names + callbacks).

    Callers that already built the help catalog pass it in so one request
    does not rebuild every module's help. Topic names are stable module
    identifiers; only the keyboard controls follow the requested locale.
    """
    data = content if content is not None else _builder_help(locale)
    ordered = sorted(
        ((entry[0], key) for key, entry in data.items()),
        key=lambda item: item[0].lower(),
    )
    if menu:
        return list(ordered)
    return [(name, "helpc_" + key[5:]) for name, key in ordered]


def _module_map_for_locale(
    locale: str | None,
    content: dict[str, tuple[str, str, list[tuple[str, str]]]] | None = None,
) -> dict[str, str]:
    """Build the module-name → help-key map in ``locale`` for /help <name>."""
    mapping: dict[str, str] = {}
    data = content if content is not None else _builder_help(locale)
    for key, entry in data.items():
        slug = key[5:]
        mapping[slug.lower()] = key
        mapping[entry[0].lower()] = key
    return mapping


def _help_index_text(botname: str, locale: str | None = None) -> str:
    """Build the help index header for the given plain-text bot display name."""
    title = page_title(t("help.index.title", locale, botname=botname, plain=True))
    guide = quote(esc(t("help.index.guidance", locale, plain=True)))
    return "\n".join([title, divider(), guide])


# ──────────────────────── Shared Renderers ──────────────────────── #


def _section_buttons(
    mod_slug: str,
    sections: list[tuple[str, str]],
    *,
    is_menu_path: bool,
) -> list[tuple[str, str]]:
    """Build (label, callback_data) pairs for each section."""
    prefix = "helps_" if is_menu_path else "helpcs_"
    return [
        (label, f"{prefix}{mod_slug}:{idx}") for idx, (label, _) in enumerate(sections)
    ]


def _module_text(name: str, overview: str, locale: str | None = None) -> str:
    """Compose the module-overview rich body."""
    title = page_title(t("help.module.title", locale, name=name, plain=True))
    return "\n".join(
        [
            title,
            divider(),
            blocks(
                overview,
                command_header=t("common.help.command", locale),
                alias_header=t("common.help.alias", locale),
                detail_header=t("common.help.details", locale),
            ),
        ]
    )


# ──────────────────────── Command Handlers ──────────────────────── #


@decorators.ratelimiter(decorators.THROTTLE_READ)
@decorators.log_execution
async def cmd_help(ctx: Ctx) -> None:
    """Show the help index, or a specific topic when an argument is given."""
    msg = ctx.effective_message
    if msg is None:
        return

    botname = (await ctx.bot_identity()).first_name or ""
    args = parse_cmd_args(msg.text)
    locale = await locale_for_update(ctx)
    content = _builder_help(locale)
    name_map = _module_map_for_locale(locale, content)
    topics = _topics_for_locale(locale, menu=False, content=content)

    if args:
        query = " ".join(args).strip().lower()
        help_key = name_map.get(query)

        if help_key and help_key in content:
            name, overview, sections = content[help_key]
            mod_slug = help_key[5:]
            if sections:
                section_btns = _section_buttons(mod_slug, sections, is_menu_path=False)
                kb = buttons.module_help_btn(
                    section_btns, back_callback="helpc_main", locale=locale
                )
            else:
                kb = buttons.back_to_help_cmd_btn(locale)
            await reply_rich(
                msg,
                _module_text(name, overview, locale),
                log_label="cmd_help module",
                reply_markup=kb,
            )
            return

        candidates = sorted(
            name_map,
            key=lambda k: (query not in k, abs(len(k) - len(query))),
        )[:3]
        suggestion = ", ".join(code(f"/help {c}") for c in candidates if c)
        hint = (
            Safe(
                t(
                    "help.not_found.hint",
                    locale,
                    suggestions=Safe(suggestion),
                )
            )
            if suggestion
            else Safe("")
        )
        await reply_rich(
            msg,
            t(
                "help.not_found.body",
                locale,
                query=Safe(bold(query)),
                hint=hint,
            ),
            log_label="cmd_help not-found",
            reply_markup=buttons.help_topics_btn(topics, locale),
        )
        return

    await reply_rich(
        msg,
        _help_index_text(botname, locale),
        log_label="cmd_help index",
        reply_markup=buttons.help_topics_btn(topics, locale),
    )


async def _render_help_index(
    ctx: Ctx,
    *,
    with_back_to_start: bool,
) -> None:
    """Edit the help index message on the appropriate callback query."""
    q = ctx.callback_query
    if q is None:
        return

    async def _load() -> tuple[str, InlineKeyboardMarkup | None]:
        # * Identity and locale are independent reads; settle them together
        # * inside the ack-parallel render.
        identity_r, locale_r = await asyncio.gather(
            ctx.bot_identity(),
            locale_for_update(ctx),
            return_exceptions=True,
        )
        throw_if_cancelled((identity_r, locale_r))
        if isinstance(identity_r, BaseException):
            raise identity_r
        if isinstance(locale_r, BaseException):
            raise locale_r
        botname = identity_r.first_name or ""
        kb = (
            buttons.help_topics_menu_btn(
                _topics_for_locale(locale_r, menu=True), locale_r
            )
            if with_back_to_start
            else buttons.help_topics_btn(
                _topics_for_locale(locale_r, menu=False), locale_r
            )
        )
        return _help_index_text(botname, locale_r), kb

    await ack_and_render(q, _load())


async def _show_module(
    ctx: Ctx,
    q: CallbackQuery,
    menu_key: str,
    *,
    is_menu_path: bool,
) -> None:
    """Render a module overview with sub-section buttons + back to help index."""

    async def _load() -> tuple[str, InlineKeyboardMarkup | None]:
        locale = await locale_for_update(ctx)
        content = _builder_help(locale)
        if menu_key not in content:
            back_btn = (
                buttons.back_to_help_btn(locale)
                if is_menu_path
                else buttons.back_to_help_cmd_btn(locale)
            )
            return t("help.error.topic_not_found", locale, plain=False), back_btn

        name, overview, sections = content[menu_key]
        mod_slug = menu_key[5:]  # strip "help_"

        back_cb = "help_menu" if is_menu_path else "helpc_main"
        if sections:
            section_btns = _section_buttons(
                mod_slug, sections, is_menu_path=is_menu_path
            )
            kb = buttons.module_help_btn(
                section_btns, back_callback=back_cb, locale=locale
            )
        else:
            kb = (
                buttons.back_to_help_btn(locale)
                if is_menu_path
                else buttons.back_to_help_cmd_btn(locale)
            )
        return _module_text(name, overview, locale), kb

    await ack_and_render(q, _load())


async def _show_section(
    ctx: Ctx,
    q: CallbackQuery,
    mod_slug: str,
    idx: int,
    *,
    is_menu_path: bool,
) -> None:
    """Render a single help section + back-to-module button."""

    async def _load() -> tuple[str, InlineKeyboardMarkup | None]:
        locale = await locale_for_update(ctx)
        content = _builder_help(locale)
        menu_key = f"help_{mod_slug}"
        back_module_cb = ("help_" if is_menu_path else "helpc_") + mod_slug

        if menu_key not in content:
            return (
                t("help.error.topic_not_found", locale, plain=False),
                buttons.back_to_module_btn(back_module_cb, locale, close=True),
            )

        name, _, sections = content[menu_key]
        if idx < 0 or idx >= len(sections):
            return (
                t("help.error.section_not_found", locale, plain=False),
                buttons.back_to_module_btn(back_module_cb, locale, close=True),
            )

        label, section_content = sections[idx]
        title = page_title(
            t(
                "help.section.title",
                locale,
                name=name,
                label=label,
                plain=True,
            )
        )
        body = "\n".join(
            [
                title,
                divider(),
                blocks(section_content, table_header=False),
            ]
        )
        return body, buttons.back_to_module_btn(back_module_cb, locale, close=True)

    await ack_and_render(q, _load())


# ──────────────────────── Callback Handlers ─────────────────────── #


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_help_menu(ctx: Ctx) -> None:
    """Render the top-level help index from the start-menu help button (includes back-to-start)."""
    await _render_help_index(ctx, with_back_to_start=True)


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_help_menu_group(ctx: Ctx) -> None:
    """Help tapped from group /start inline; answer with alert, no edit."""
    q = ctx.callback_query
    if q is None:
        return

    await answer_alert(
        q, t("help.group.alert", await locale_for_update(ctx), plain=True)
    )


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_helpc_main(ctx: Ctx) -> None:
    """Render the top-level help index from a /helpc command callback (no back-to-start button)."""
    await _render_help_index(ctx, with_back_to_start=False)


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_help_topic_any(ctx: Ctx) -> None:
    """Handle help_<mod> and helpc_<mod> module overview callbacks."""
    q = ctx.callback_query
    if q is None:
        return
    data = callback_text_of(q)
    if not data:
        await answer_ack(q)
        return

    if data.startswith("helpc_"):
        await _show_module(ctx, q, "help_" + data[len("helpc_") :], is_menu_path=False)
    else:
        await _show_module(ctx, q, data, is_menu_path=True)


@decorators.ratelimiter(decorators.THROTTLE_CALLBACK)
@decorators.log_execution
async def on_help_section(ctx: Ctx) -> None:
    """Handle helps_<mod>:<idx> and helpcs_<mod>:<idx> section callbacks."""
    q = ctx.callback_query
    if q is None:
        return
    data = callback_text_of(q)
    if not data:
        await answer_ack(q)
        return

    is_menu_path = data.startswith("helps_")
    body = data[len("helps_") :] if is_menu_path else data[len("helpcs_") :]
    try:
        mod_slug, idx_str = body.split(":", 1)
        idx = int(idx_str)
    except ValueError:
        # * split(":", 1) unpacking raises ValueError (never IndexError).
        await answer_alert(
            q,
            t(
                "help.error.invalid_section",
                await locale_for_update(ctx),
                plain=True,
            ),
        )
        return
    await _show_section(ctx, q, mod_slug, idx, is_menu_path=is_menu_path)


# ──────────────────────────── Handlers ──────────────────────────── #

_HELP_CMDS = build_prefixed_filters("help")

__handlers__ = [
    MessageHandler(_HELP_CMDS, cmd_help),
    CallbackQueryHandler(on_help_menu, pattern=r"^help_menu$"),
    CallbackQueryHandler(on_help_menu_group, pattern=r"^help_menu_group$"),
    CallbackQueryHandler(on_helpc_main, pattern=r"^helpc_main$"),
    # * Section callbacks (helps_<mod>:<idx> for the menu path,
    # * helpcs_<mod>:<idx> for the command path) registered before the
    # * module-level catch-all so the more-specific pattern wins.
    CallbackQueryHandler(on_help_section, pattern=r"^(helps|helpcs)_\w+:\d+$"),
    CallbackQueryHandler(on_help_topic_any, pattern=r"^(help|helpc)_\w+$"),
]
