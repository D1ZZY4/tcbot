# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Inline rich-text styles: escaping, emphasis, spoiler, sub and superscript.

Escaping has one owner: :func:`esc`. Every helper escapes its input first and
returns rich HTML inline markup. Code and preformatted blocks live in
``rich.formats``; links and mentions live in ``rich.link`` and ``rich.button``.
Display-width clipping lives here too, so every table and log preview uses the
same truncation rule.
"""

from __future__ import annotations

import html
import unicodedata


def esc(text: object) -> str:
    """Escape untrusted text for a rich HTML field."""
    return html.escape(str(text), quote=True)


def display_width(text: object) -> int:
    """Return the number of terminal columns ``text`` occupies.

    Wide and full-width characters count as two columns, combining marks and
    zero-width joiners as zero. This is the width rule used for previews; a
    Telegram client still lays out a rich table itself.
    """
    width = 0
    for char in str(text):
        if unicodedata.combining(char) or char in ("\u200b", "\u200d", "\ufe0f"):
            continue
        width += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return width


def truncate(text: object, limit: int, *, marker: str = "...") -> str:
    """Clip ``text`` to ``limit`` display columns with an explicit marker.

    The marker is part of the budget. A silent cut reads as if the stored value
    were complete; an empty result would hide the value entirely. A limit at or
    below the marker width returns the marker prefix alone.
    """
    if limit < 1:
        raise ValueError("truncate limit must be positive")
    value = str(text)
    if display_width(value) <= limit:
        return value
    if limit <= display_width(marker):
        return marker[:limit]
    budget = limit - display_width(marker)
    kept: list[str] = []
    used = 0
    for char in value:
        width = display_width(char)
        if used + width > budget:
            break
        kept.append(char)
        used += width
    return "".join(kept).rstrip() + marker


def bold(text: object) -> str:
    """Render text in rich bold markup."""
    content = esc(text)
    return f"<b>{content}</b>" if content else ""


def italic(text: object) -> str:
    """Render text in rich italic markup."""
    content = esc(text)
    return f"<i>{content}</i>" if content else ""


def underline(text: object) -> str:
    """Render text in rich underline markup."""
    content = esc(text)
    return f"<u>{content}</u>" if content else ""


def strike(text: object) -> str:
    """Render text in rich strikethrough markup."""
    content = esc(text)
    return f"<s>{content}</s>" if content else ""


def spoiler(text: object) -> str:
    """Render text in rich spoiler markup."""
    content = esc(text)
    return f"<tg-spoiler>{content}</tg-spoiler>" if content else ""


def subscript(text: object) -> str:
    """Render text as rich subscript."""
    content = esc(text)
    return f"<sub>{content}</sub>" if content else ""


def superscript(text: object) -> str:
    """Render text as rich superscript."""
    content = esc(text)
    return f"<sup>{content}</sup>" if content else ""


__all__ = [
    "bold",
    "display_width",
    "esc",
    "italic",
    "spoiler",
    "strike",
    "subscript",
    "superscript",
    "truncate",
    "underline",
]
