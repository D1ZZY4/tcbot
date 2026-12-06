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
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

# * Code points that extend the preceding grapheme without adding a column:
# * zero-width space/non-joiner/joiner, variation selectors, and the keycap.
_ZERO_WIDTH: frozenset[str] = frozenset(
    {"\u200b", "\u200c", "\u200d", "\ufe0e", "\ufe0f", "\u20e3"}
)
# * Emoji skin-tone modifiers and the variation-selector block have a combining
# * class of zero, so unicodedata.combining() alone would count them as glyphs.
_EMOJI_MODIFIERS: range = range(0x1F3FB, 0x1F400)
_VARIATION_SELECTORS: range = range(0xFE00, 0xFE10)
_ZWJ: str = "\u200d"
# * The Bot API rich alignment vocabulary, shared by button rows and table
# * cells. One owner so the two renderers cannot drift apart.
ALIGNMENTS: frozenset[str] = frozenset({"left", "center", "right"})


def _extends_previous(char: str) -> bool:
    """Return True when ``char`` extends the preceding grapheme."""
    code = ord(char)
    return (
        bool(unicodedata.combining(char))
        or char in _ZERO_WIDTH
        or code in _EMOJI_MODIFIERS
        or code in _VARIATION_SELECTORS
    )


def _joins_next(cluster: list[str]) -> bool:
    """Return True when a zero-width joiner chains the next base.

    A joiner builds one glyph only between wide emoji bases. In plain text it
    is zero width and a joiner between two letters still renders as two
    letters, so the next character must start a new cluster there.
    """
    return any(unicodedata.east_asian_width(char) in ("W", "F") for char in cluster)


def _is_regional_indicator(char: str) -> bool:
    """Return True for a regional-indicator symbol (U+1F1E6..U+1F1FF)."""
    return 0x1F1E6 <= ord(char) <= 0x1F1FF


def _graphemes(text: str) -> Iterator[str]:
    """Split ``text`` into user-perceived clusters.

    A cluster is a base code point followed by its combining marks, variation
    selectors, and emoji modifiers; a zero-width joiner chains the next emoji
    base into the same cluster, so a family emoji stays one unit, and two
    regional indicators pair into one flag cluster. This is the subset of
    UAX #29 the preview renderer needs, without a dependency.
    """
    cluster: list[str] = []
    joined = False
    for char in text:
        pair = (
            len(cluster) == 1
            and _is_regional_indicator(cluster[0])
            and _is_regional_indicator(char)
        )
        if cluster and not joined and not pair and not _extends_previous(char):
            yield "".join(cluster)
            cluster = []
        cluster.append(char)
        joined = char == _ZWJ and _joins_next(cluster[:-1])
    if cluster:
        yield "".join(cluster)


def _cluster_width(cluster: str) -> int:
    """Return the display width of one grapheme cluster."""
    width = 0
    for char in cluster:
        if _extends_previous(char):
            continue
        width = max(width, 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1)
    # * Regional indicators have neutral width in the Unicode data, but a
    # * paired flag renders as one wide glyph.
    if sum(_is_regional_indicator(char) for char in cluster) >= 2:
        width = max(width, 2)
    return width


def esc(text: object) -> str:
    """Escape untrusted text for a rich HTML field."""
    return html.escape(str(text), quote=True)


def display_width(text: object) -> int:
    """Return the number of terminal columns ``text`` occupies.

    Wide and full-width characters count as two columns, and a grapheme
    cluster counts once, so combining marks, variation selectors, and joined
    emoji add no width of their own. This is the width rule used for previews;
    a Telegram client still lays out a rich table itself.
    """
    return sum(_cluster_width(cluster) for cluster in _graphemes(str(text)))


def truncate(text: object, limit: int, *, marker: str = "...") -> str:
    """Clip ``text`` to ``limit`` display columns with an explicit marker.

    The marker is part of the budget. A silent cut reads as if the stored value
    were complete; an empty result would hide the value entirely. A limit at or
    below the marker width returns the marker prefix alone.
    """
    if limit < 1:
        raise ValueError("truncate limit must be positive")
    value = str(text)
    marker_width = display_width(marker)
    if limit <= marker_width:
        return marker[:limit]
    budget = limit - marker_width
    # * One bounded pass: widths accumulate only until the limit is exceeded,
    # * so a huge stored value costs O(limit) clusters, not a full scan.
    kept: list[str] = []
    used = 0
    total = 0
    # * The kept text is a true prefix: the first cluster that does not
    # * fit the budget stops admission, instead of being skipped for a
    # * later narrower cluster that happens to fit.
    stopped = False
    for cluster in _graphemes(value):
        width = _cluster_width(cluster)
        total += width
        if total > limit:
            return "".join(kept).rstrip() + marker
        if not stopped and used + width <= budget:
            kept.append(cluster)
            used += width
        else:
            stopped = True
    return value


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
    "ALIGNMENTS",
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
