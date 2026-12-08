# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Plain-text primitives: HTML escaping, display width, and truncation.

These helpers are pure text operations, so they live in the lowest layer and
every consumer imports them from here: the localization engine, the rich
markup helpers, the tables, and the audit logs. The rich inline styles
(``bold``, ``italic``, ...) stay in ``modules/helper/rich/style.py`` and use
:func:`esc` from this module.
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
# * Emoji presentation (VS16) and the keycap mark turn a narrow base into one
# * wide glyph: "❤️" and "1️⃣" occupy two columns even though their base
# * characters are neutral-width.
_WIDE_PRESENTATION: frozenset[str] = frozenset({"\ufe0f", "\u20e3"})
_ZWJ: str = "\u200d"


def _extends_previous(char: str) -> bool:
    """Return True when ``char`` extends the preceding grapheme."""
    code = ord(char)
    return (
        bool(unicodedata.combining(char))
        or char in _ZERO_WIDTH
        or code in _EMOJI_MODIFIERS
        or code in _VARIATION_SELECTORS
    )


def _joins_next(cluster: str) -> bool:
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
    # * Slice boundaries instead of building and joining a list per cluster:
    # * the yielded value is the same substring, with no list churn.
    start = 0
    joined = False
    for index, char in enumerate(text):
        span = index - start
        pair = (
            span == 1
            and _is_regional_indicator(text[start])
            and _is_regional_indicator(char)
        )
        if span and not joined and not pair and not _extends_previous(char):
            yield text[start:index]
            start = index
        joined = char == _ZWJ and _joins_next(text[start:index])
    if start < len(text):
        yield text[start:]


def _cluster_width(cluster: str) -> int:
    """Return the display width of one grapheme cluster."""
    # * One pass collects the width and both whole-cluster markers: the
    # * regional-indicator pair rule and the emoji-presentation rule.
    width = 0
    regional = 0
    wide_presentation = False
    for char in cluster:
        if _is_regional_indicator(char):
            regional += 1
        if char in _WIDE_PRESENTATION:
            wide_presentation = True
        if _extends_previous(char):
            continue
        width = max(width, 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1)
    # * Regional indicators have neutral width in the Unicode data, but a
    # * paired flag renders as one wide glyph.
    if regional >= 2 or wide_presentation:
        width = max(width, 2)
    return width


def esc(text: object) -> str:
    """Escape untrusted text for a rich HTML field."""
    return html.escape(str(text), quote=True)


def _slow_display_width(text: str) -> int:
    """Return the display width of a non-ASCII string, cluster by cluster."""
    return sum(_cluster_width(cluster) for cluster in _graphemes(text))


def display_width(text: object) -> int:
    """Return the number of terminal columns ``text`` occupies.

    Wide and full-width characters count as two columns, and a grapheme
    cluster counts once, so combining marks, variation selectors, and joined
    emoji add no width of their own. This is the width rule used for previews;
    a Telegram client still lays out a rich table itself.

    ASCII is one column per character because it holds no wide, combining,
    or zero-width member, so the common case skips the cluster walk.
    """
    value = str(text)
    if value.isascii():
        return len(value)
    return _slow_display_width(value)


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
    if value.isascii() and marker.isascii():
        # * The cluster walk below reduces to slicing for ASCII: every
        # * character is one column, and the kept prefix is rstripped.
        if len(value) <= limit:
            return value
        return value[:budget].rstrip() + marker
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


__all__ = ["display_width", "esc", "truncate"]
