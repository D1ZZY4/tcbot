# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Rich block formats: headings, centered titles, text, quotes, highlights, code and footnotes.

Every helper returns rich HTML inline or block markup. Untrusted text is
escaped by ``tcbot.utils.text.esc``; callers may pass trusted rendered markup
only where a helper explicitly documents it.
"""

from __future__ import annotations

import re

from tcbot.modules.helper.rich.style import bold
from tcbot.modules.helper.rich.table import table, table_cell
from tcbot.utils.text import esc

# * The documented format regex is ``r|w?[dD]?[tT]?``: "r" (relative) stands
# * alone, otherwise an optional weekday, an optional day, and an optional time
# * must appear in that order. The whole format is optional.
_TIME_FORMAT_RE = re.compile(r"^(?:r|w?[dD]?[tT]?)$")


def _valid_time_format(fmt: str) -> bool:
    """Return True when ``fmt`` is a format Telegram's date-time entity accepts."""
    return bool(_TIME_FORMAT_RE.fullmatch(fmt))


def centered_text(text: object, *, raw: bool = False) -> str:
    """Render one centered, borderless line for a panel title or subtitle.

    Rich HTML has no alignment primitive, so a centered line is a one-cell
    table. ``raw=True`` keeps trusted inline markup; otherwise the text is
    escaped like every other helper.
    """
    content = str(text) if raw else esc(text)
    if not content:
        return ""
    return table([], [[table_cell(content, align="center", raw=True)]], bordered=False)


def page_title(title: object, *, community: object | None = None) -> str:
    """Render the centered bold panel title ``Title - Community``.

    The one owner for the header of every stats and check panel. The title and
    the optional community are escaped and emphasized here, so call sites pass
    plain catalog values and never assemble their own header table.
    """
    label = " - ".join(
        part for part in (bold(title), bold(community) if community else "") if part
    )
    return centered_text(label, raw=True)


def panel_header(title: object, community: object | None = None) -> str:
    """Render the centered panel title followed by its divider.

    The one header shape every stats and check panel opens with, so the
    title-plus-divider unit cannot drift between menu packages.
    """
    return f"{page_title(title, community=community)}\n{divider()}"


def heading(text: object, level: int = 2) -> str:
    """Render an h1-h6 section heading. Empty text renders nothing."""
    content = esc(text)
    if not content:
        return ""
    size = min(6, max(1, level))
    return f"<h{size}>{content}</h{size}>"


def paragraph(text: str) -> str:
    """Render already-formatted rich HTML as a paragraph."""
    return f"<p>{text}</p>" if text else ""


def quote(text: str, *, expandable: bool = False, author: object | None = None) -> str:
    """Render a block quotation with an optional attributed author."""
    attr = " expandable" if expandable else ""
    credit = f"<cite>{esc(author)}</cite>" if author else ""
    return f"<blockquote{attr}>{text}{credit}</blockquote>"


def pull_quote(text: str, *, author: object | None = None) -> str:
    """Render a centred pull quote with an optional credited author."""
    credit = f"<cite>{esc(author)}</cite>" if author else ""
    return f"<aside>{text}{credit}</aside>"


def code(text: object) -> str:
    """Render inline code rich text."""
    content = esc(text)
    return f"<code>{content}</code>" if content else ""


def pre(text: object) -> str:
    """Render a preformatted code block."""
    content = esc(text)
    return f"<pre><code>{content}</code></pre>" if content else ""


def highlight(text: object, *, author: object | None = None) -> str:
    """Render marked text with an escaped plain-text credit."""
    content = esc(text)
    if not content:
        return ""
    credit = f" ({esc(author)})" if author else ""
    return f"<mark>{content}</mark>{credit}"


def footnote(name: str, text: object) -> str:
    """Define a reference that :func:`footnote_ref` can link to."""
    return f'<tg-reference name="{esc(name)}">{esc(text)}</tg-reference>'


def footnote_ref(name: str, label: object) -> str:
    """Render an in-document link to a defined reference."""
    return f'<a href="#{esc(name)}">{esc(label)}</a>'


def divider() -> str:
    """Render the horizontal rule block."""
    return "<hr/>"


def footer(text: object) -> str:
    """Render a footer block."""
    content = esc(text)
    return f"<footer>{content}</footer>" if content else ""


def anchor(name: str) -> str:
    """Render an in-document anchor."""
    return f'<a name="{esc(name)}"></a>'


def math(expression: object) -> str:
    """Render an inline LaTeX expression."""
    content = esc(expression)
    return f"<tg-math>{content}</tg-math>" if content else ""


def math_block(expression: object) -> str:
    """Render a LaTeX block."""
    content = esc(expression)
    return f"<tg-math-block>{content}</tg-math-block>" if content else ""


def time_tag(unix: int, fmt: str, label: object) -> str:
    """Render a formatted date-time entity.

    An invalid ``fmt`` is rejected here rather than shipping markup Telegram
    cannot parse. An empty format is valid and omits the attribute, so the
    client picks its own display. Numeric attributes are escaped as well.
    """
    if not _valid_time_format(fmt):
        raise ValueError(f"Invalid rich date-time format: {fmt!r}")
    attr = f' format="{esc(fmt)}"' if fmt else ""
    return f'<tg-time unix="{esc(unix)}"{attr}>{esc(label)}</tg-time>'


def emoji(emoji_id: int, alt: str) -> str:
    """Render a custom emoji by its numeric identifier."""
    return f'<tg-emoji emoji-id="{esc(emoji_id)}">{esc(alt)}</tg-emoji>'


__all__ = [
    "anchor",
    "centered_text",
    "code",
    "divider",
    "emoji",
    "footer",
    "footnote",
    "footnote_ref",
    "heading",
    "highlight",
    "math",
    "math_block",
    "page_title",
    "panel_header",
    "paragraph",
    "pre",
    "pull_quote",
    "quote",
    "time_tag",
]
