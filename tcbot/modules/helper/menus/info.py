# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Informational panel renderers shared by the start menu and its commands."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tcbot import cfg
from tcbot.modules.helper.rich.formats import (
    code,
    divider,
    footer,
    page_title,
    paragraph,
)
from tcbot.modules.helper.rich.list import bullet_list
from tcbot.modules.helper.rich.style import esc
from tcbot.modules.helper.rich.table import table
from tcbot.utils.i18n import t

if TYPE_CHECKING:
    from tcbot.database.documents import GroupDoc

# * The rich-message limit is 32768 characters, but a group list is a menu,
# * not a report: this budget keeps it scannable and well inside the limit.
_MAX_RENDER_CHARS: int = 3800

_ABOUT_SECTIONS: tuple[str, ...] = ("federasi", "keanggotaan", "klarifikasi")
_ABOUT_ITEM_COUNTS: dict[str, int] = {
    "federasi": 5,
    "keanggotaan": 4,
    "klarifikasi": 3,
}


def about_msg(locale: str | None = None) -> str:
    """Render the About section index in the given locale."""
    community = cfg.community_name
    return "\n".join(
        (
            # * page_title() escapes its argument, so the community name must
            # * reach it as raw text; rich-mode t() would escape it twice.
            page_title(t("about.index.title", locale, community=community, plain=True)),
            divider(),
            paragraph(t("about.index.lead", locale, community=community)),
            paragraph(t("about.index.hint", locale)),
        )
    )


def about_section_labels(locale: str | None = None) -> list[str]:
    """Localized About section labels in index order."""
    return [
        t(f"about.section.{key}.label", locale, plain=True) for key in _ABOUT_SECTIONS
    ]


def about_section_msg(idx: int, locale: str | None = None) -> str:
    """Render one About section with real rich blocks.

    Callers validate the index; an out-of-range value is a programming error.
    """
    key = _ABOUT_SECTIONS[idx]
    prefix = f"about.section.{key}"
    community = cfg.community_name
    body = "\n".join(
        (
            paragraph(t(f"{prefix}.lead", locale, community=community)),
            bullet_list(
                [
                    t(f"{prefix}.item_{n}", locale, community=community)
                    for n in range(1, _ABOUT_ITEM_COUNTS[key] + 1)
                ]
            ),
            divider(),
            footer(t(f"{prefix}.tail", locale, plain=True)),
        )
    )
    return (
        f"{page_title(t(f'{prefix}.label', locale, plain=True))}\n{divider()}\n{body}"
    )


def render_groups(
    groups: list[GroupDoc], *, detailed: bool, locale: str | None = None
) -> str:
    """Render the group list, truncating to fit Telegram's message limit.

    Shared with the start-menu groups view: one renderer so truncation
    and item shapes cannot drift between the command and the menu.

    Telegram rejects a rich message past 32768 characters; this renderer caps
    the body far earlier so a large federation still gets a compact list
    instead of an oversized one.
    """
    header = t("groups.list.header", locale, n=len(groups))
    rule = divider()
    # * The table escapes its own headers; pre-escaping them here would turn
    # * an ampersand into a literal entity inside the rendered caption.
    headers = [t("groups.list.table_group", locale, plain=True)]
    if detailed:
        headers.append(t("groups.list.table_id", locale, plain=True))
    used = len(header) + len(rule) + 2
    rows: list[list[str]] = []
    more = ""
    for i, g in enumerate(groups):
        title = g.get("title") or t("common.action.unknown_title", locale, plain=True)
        row: list[str] = [esc(title)]
        if detailed:
            row.append(code(str(g.get("chat_id", 0))))
        candidate = [*rows, row]
        rendered = table(headers, candidate, raw_cells=True, compact=True)
        if used + len(rendered) > _MAX_RENDER_CHARS:
            more = t("groups.list.more", locale, n=len(groups) - i)
            break
        rows = candidate
    body = table(headers, rows, raw_cells=True, compact=True)
    text = f"{paragraph(header)}\n{rule}\n{body}"
    if more:
        text += f"\n{paragraph(more)}"
    return text
