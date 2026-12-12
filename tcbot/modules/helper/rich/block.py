# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Rich message payload assembly and block conversion.

Kurigram exposes ``InputRichMessage`` with exactly one content field (``html``,
``markdown`` or ``blocks``) plus optional attached ``media``. This module owns
the application's payload dictionaries and the conversion from a rendered
multiline fragment into real rich blocks. Sending, replying and editing consume
these payloads; they never assemble their own.
"""

from __future__ import annotations

import re
from typing import Any

from pyrogram.types import InputRichMessage

from tcbot.modules.helper.rich.button import buttons_from_markup
from tcbot.modules.helper.rich.formats import divider
from tcbot.modules.helper.rich.table import table
from tcbot.utils.logger import get_logger

log = get_logger(__name__)

_CODE = r"<code>[^<]+</code>"
_COMMAND_LINE = re.compile(rf"^({_CODE})(.*)$")
_BARE_ALIAS = re.compile(rf"^{_CODE}(?:[\s,]+{_CODE})*$")
_BULLET_LINE = re.compile(r"^[-*]\s+(.*)$")
# * The whitespace after the dot is required: ``\s*`` let "192.168.1.1" and
# * "2.1.0 released" parse as list records and rewrote them ("192. 168.1.1").
# * A bare "1." (a numbered record whose fields are indented below) is kept.
_ORDERED_LINE = re.compile(r"^(\d+)\.(?:\s+(.*))?$")
# * A profile mention is a URL button carrying ``tg://user?id=`` or a
# * ``https://t.me/{username}`` link, both of which ``mention_button`` emits.
# * Telegram may refuse either (deleted or renamed account, or a privacy
# * setting that blocks mentions), so the transport can reduce exactly these
# * buttons to their labels.
_MENTION_BUTTON = re.compile(
    r'<tg-button type="url" url="(?:tg://user\?id=\d+|https://t\.me/[A-Za-z0-9_]{5,32})"[^>]*>(?P<label>.*?)</tg-button>',
    re.DOTALL,
)
_BUTTON_ROW = re.compile(r"(<tg-button-row[^>]*>)(.*?)(</tg-button-row>)", re.DOTALL)
_BUTTON = re.compile(r"<tg-button\b.*?</tg-button>", re.DOTALL)
_BLOCK_TAGS = (
    "<p>",
    # * Bot API RichBlockAnchor: a standalone <a name> is a block, not a
    # * paragraph child. Other child tags are covered by their parent tags.
    "<a name=",
    "<pre",
    "<ul",
    "<ol",
    "<table",
    "<hr/>",
    "<blockquote",
    "<details",
    "<h1",
    "<h2",
    "<h3",
    "<h4",
    "<h5",
    "<h6",
    "<aside",
    "<img",
    "<video",
    "<footer",
    "<figure",
    "<figcaption",
    "<tg-map",
    "<audio",
    "<tg-document",
    "<tg-math-block",
    "<tg-slideshow",
    "<tg-collage",
    "<tg-button-row",
)


def html_message(
    *blocks: str,
    rtl: bool = False,
    skip_entity_detection: bool = False,
    media: list[Any] | None = None,
) -> dict[str, Any]:
    """Build a rich message payload keyed by HTML content."""
    payload: dict[str, Any] = {"html": "\n".join(b for b in blocks if b)}
    if rtl:
        payload["is_rtl"] = True
    if skip_entity_detection:
        payload["skip_entity_detection"] = True
    if media:
        payload["media"] = list(media)
    return payload


def blocks_message(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a rich message payload from explicit block objects."""
    return {"blocks": blocks}


# * Telegram refuses rich HTML past 32,768 characters with an RPC error, and
# * button rows are appended after this payload. Cap the converted fragment
# * with headroom so one oversized notice degrades to a truncated message
# * instead of failing the whole send. The hard cap is re-enforced after
# * button rows are appended, because row count has no builder bound that
# * guarantees the headroom survives.
_RICH_HTML_MAX_CHARS: int = 30_000
_RICH_HTML_HARD_MAX_CHARS: int = 32_768
_TRUNCATION_MARKER: str = "…"
_BLOCK_ENDINGS: tuple[str, ...] = (
    "</p>",
    "</li>",
    "</table>",
    "</td>",
    "</tr>",
    "</th>",
    "</ul>",
    "</ol>",
    "</blockquote>",
    "</details>",
    "</pre>",
    "</figcaption>",
    "</figure>",
    "</aside>",
    "</footer>",
    "</h1>",
    "</h2>",
    "</h3>",
    "</h4>",
    "</h5>",
    "</h6>",
    "<hr/>",
)
_TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9-]*)[^>]*?(/?)>")
_VOID_TAGS: frozenset[str] = frozenset({"br", "hr", "img", "source", "wbr"})


def _closing_tags(fragment: str) -> str:
    """Return closers for every container still open at the fragment end."""
    stack: list[str] = []
    for match in _TAG_RE.finditer(fragment):
        closing, name, self_closing = (
            match.group(1),
            match.group(2).lower(),
            match.group(3),
        )
        if closing:
            if name in stack:
                while stack and stack[-1] != name:
                    stack.pop()
                stack.pop()
        elif not self_closing and name not in _VOID_TAGS:
            stack.append(name)
    return "".join(f"</{name}>" for name in reversed(stack))


def _truncate_rendered(rendered: str, limit: int = _RICH_HTML_MAX_CHARS) -> str:
    """Cut structured markup at a block boundary inside *limit* characters.

    The cut closes every container the prefix opened, so an inner ending
    (a paragraph inside a details block) cannot leave the outer container
    unclosed in the delivered payload.
    """
    marker = f"<p>{_TRUNCATION_MARKER}</p>"
    candidates: set[int] = set()
    for ending in _BLOCK_ENDINGS:
        start = 0
        while True:
            index = rendered.find(ending, start, limit)
            if index < 0:
                break
            candidates.add(index + len(ending))
            start = index + len(ending)
    for cut in sorted(candidates, reverse=True):
        prefix = rendered[:cut]
        closing = _closing_tags(prefix)
        if len(prefix) + len(closing) + len(marker) <= limit:
            return prefix + closing + marker
    # * No whole block fits: slice plainly, but never end inside a tag or
    # * inside an HTML entity (&amp; / &lt; / &gt;).
    plain = rendered[: limit - len(marker)]
    if plain.rfind("<") > plain.rfind(">"):
        plain = plain[: plain.rfind("<")].rstrip()
    amp = plain.rfind("&")
    if amp > plain.rfind(";"):
        plain = plain[:amp].rstrip()
    closing = _closing_tags(plain)
    while plain and len(plain) + len(closing) + len(marker) > limit:
        plain = plain[:-1]
        closing = _closing_tags(plain)
    amp = plain.rfind("&")
    if amp > plain.rfind(";"):
        plain = plain[:amp].rstrip()
        closing = _closing_tags(plain)
    return plain + closing + marker


def text_message(text: str) -> dict[str, Any]:
    """Build a rich payload from a newline-separated rendered fragment.

    Transports use this instead of ``html_message(text)`` so a multi-line
    notice becomes real paragraphs and lists. Structured markup already
    carrying a block tag is returned unchanged by :func:`blocks`.
    Command-looking lines stay paragraphs here; only the help renderer opts
    into the command table.
    """
    rendered = blocks(text, command_table=False)
    if len(rendered) <= _RICH_HTML_MAX_CHARS:
        return html_message(rendered)
    log.warning(
        "Rich message truncated to fit the Telegram limit: %d chars", len(rendered)
    )
    # * Always cut the rendered markup at a block boundary: halving the
    # * source instead could split an inline tag or entity it carries,
    # * which Telegram would reject outright.
    return html_message(_truncate_rendered(rendered))


def markup_has_buttons(reply_markup: Any | None) -> bool:
    """Return True when a supplied markup actually carries button rows."""
    rows = getattr(reply_markup, "inline_keyboard", None)
    if rows is None and isinstance(reply_markup, dict):
        rows = reply_markup.get("inline_keyboard")
    return isinstance(rows, list) and any(isinstance(row, list) and row for row in rows)


def message_with_buttons(
    message: dict[str, Any], reply_markup: Any | None
) -> dict[str, Any]:
    """Append rich button rows; never fall back to a native keyboard.

    Every bot message travels as one rich payload. A keyboard that cannot be
    expressed as rich buttons is dropped with a loud log rather than forwarded
    as a second representation. An empty or missing markup produces no rows;
    clearing an existing keyboard is the caller's explicit decision.
    """
    rows = buttons_from_markup(reply_markup)
    html_value = message.get("html")
    if not rows or not isinstance(html_value, str):
        if rows is None and markup_has_buttons(reply_markup):
            log.error("Rich keyboard conversion failed; sending without buttons")
        elif rows is not None:
            # * A blocks payload has no html string to append rows to. Dropping
            # * converted buttons silently hides a broken caller, so keep the
            # * same loud contract as a failed conversion.
            log.error("Rich keyboard cannot be attached to a blocks payload")
        return message
    payload = dict(message)
    separator = [] if html_value.rstrip().endswith("<hr/>") else [divider()]
    rows_html = "\n".join([*separator, *rows])
    combined = f"{html_value}\n{rows_html}"
    if len(combined) > _RICH_HTML_HARD_MAX_CHARS:
        budget = _RICH_HTML_HARD_MAX_CHARS - len(rows_html) - 1
        if budget < 1:
            log.error(
                "Rich keyboard alone exceeds the Telegram limit; sending without buttons"
            )
            return message
        log.warning(
            "Rich message truncated to fit the Telegram limit with buttons: %d chars",
            len(combined),
        )
        payload["html"] = _truncate_rendered(html_value, budget) + "\n" + rows_html
        return payload
    payload["html"] = combined
    return payload


def input_rich(message: dict[str, Any]) -> InputRichMessage:
    """Convert an application rich payload into Kurigram's native payload.

    The hard character cap is enforced here, at the one conversion every
    transport passes through, so a direct ``html_message`` payload without
    buttons cannot skip the truncation ``text_message`` and
    ``message_with_buttons`` apply on their own paths.
    """
    kwargs: dict[str, Any] = {}
    if "html" in message:
        html_value = message["html"]
        if isinstance(html_value, str) and len(html_value) > _RICH_HTML_HARD_MAX_CHARS:
            log.warning(
                "Rich HTML payload truncated to fit the Telegram limit: %d chars",
                len(html_value),
            )
            html_value = _truncate_rendered(html_value, _RICH_HTML_HARD_MAX_CHARS)
        kwargs["html"] = html_value
    elif "blocks" in message:
        kwargs["blocks"] = message["blocks"]
    if message.get("is_rtl"):
        kwargs["is_rtl"] = True
    if message.get("skip_entity_detection"):
        kwargs["skip_entity_detection"] = True
    if message.get("media"):
        kwargs["media"] = message["media"]
    return InputRichMessage(**kwargs)


def degrade_mention_buttons(message: dict[str, Any]) -> dict[str, Any] | None:
    """Return the payload with refused profile mentions reduced to labels.

    When Telegram answers ``BUTTON_USER_INVALID`` it refuses one profile
    mention (a deleted account or a restrictive privacy setting), not the
    message. The same rich content without that button still carries the name,
    the ID field, and every other button, so the transport retries once with
    the mention labels kept as text. ``None`` means no mention button exists in
    this payload, so the refusal came from somewhere else and must surface.
    """
    html_value = message.get("html")
    if not isinstance(html_value, str) or (
        "tg://user?id=" not in html_value and "https://t.me/" not in html_value
    ):
        return None
    degraded, replaced = _MENTION_BUTTON.subn(
        lambda match: match.group("label"), html_value
    )
    if not replaced:
        return None
    degraded = _clean_degraded_button_rows(degraded)
    payload = dict(message)
    payload["html"] = degraded
    return payload


def _clean_degraded_button_rows(html_value: str) -> str:
    """Keep only rich button children inside a button row.

    Replacing a refused mention button with its label can leave plain text
    inside a ``<tg-button-row>``, which Telegram does not accept there. A row
    that still carries another button keeps that button and moves the loose
    label before the row; a row left with no button becomes that plain label.
    """

    def _clean(match: re.Match[str]) -> str:
        inner = match.group(2)
        buttons = _BUTTON.findall(inner)
        loose = _BUTTON.sub("", inner).strip()
        if not buttons:
            return loose
        row = f"{match.group(1)}{''.join(buttons)}{match.group(3)}"
        return f"{loose}\n{row}" if loose else row

    return _BUTTON_ROW.sub(_clean, html_value)


def _alias_cell(remainder: str) -> tuple[str, bool]:
    """Return the alias cell and whether this command row carries an alias."""
    stripped = remainder.strip()
    return stripped, bool(_BARE_ALIAS.fullmatch(stripped))


def blocks(
    text: str,
    *,
    command_header: str = "Command",
    alias_header: str = "Alias",
    detail_header: str = "Details",
    caption: str | None = None,
    table_header: bool = True,
    command_table: bool = True,
) -> str:
    """Render a newline-separated rich fragment as rich block markup.

    Command lines become a two-column table when ``command_table`` is set;
    ``- `` lines become a rich bullet list. A consecutive 1..n run of ``1. ``
    lines becomes an ordered list; a numbered record with indented field lines
    becomes one paragraph per record, keeping its number and joining the
    fields with ``<br/>``. Every other line is its own paragraph.
    ``table_header=False`` omits the column header row for read-only views
    that already carry a title.
    """
    if any(tag in text for tag in _BLOCK_TAGS):
        return text
    if "\n" not in text and not (
        _BULLET_LINE.match(text)
        or _ORDERED_LINE.match(text)
        or (command_table and _COMMAND_LINE.match(text))
    ):
        return text

    parts: list[str] = []
    bullets: list[str] = []
    # * A numbered record carries its own number plus the indented lines that
    # * belong to it. The number stays in the output because a page offset
    # * (6., 7., ...) is not an ordered-list restart.
    ordered: list[tuple[str, list[str]]] = []
    commands: list[tuple[str, str]] = []
    any_alias = False

    def flush_bullets() -> None:
        if bullets:
            parts.append("<ul>" + "".join(f"<li>{x}</li>" for x in bullets) + "</ul>")
            bullets.clear()

    def flush_ordered() -> None:
        if not ordered:
            return
        # * A consecutive 1..n run with no continuation lines is a real ordered
        # * list. Anything else is a record list whose numbers carry meaning (a
        # * paginated history), so each record keeps its number and its
        # * indented detail lines together in one paragraph.
        numbers = [int(number) for number, _ in ordered]
        plain = all(len(lines) == 1 for _, lines in ordered)
        if plain and numbers == list(range(1, len(numbers) + 1)):
            parts.append(
                "<ol>"
                + "".join(f"<li>{lines[0]}</li>" for _, lines in ordered)
                + "</ol>"
            )
        else:
            for number, lines in ordered:
                head = f"{number}. {lines[0]}" if lines[0] else f"{number}."
                parts.append(f"<p>{'<br/>'.join([head, *lines[1:]])}</p>")
        ordered.clear()

    def flush_commands() -> None:
        nonlocal any_alias
        if not commands:
            return
        header = alias_header if any_alias else detail_header
        headers = [command_header, header] if table_header else []
        parts.append(
            table(
                headers,
                [[a, b] for a, b in commands],
                title=caption,
                raw_cells=True,
            )
        )
        commands.clear()
        any_alias = False

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            flush_bullets()
            flush_ordered()
            flush_commands()
            continue
        # * An indented line belongs to the numbered record above it. Help
        # * steps are not indented, so they still become a real ordered list.
        if ordered and raw[:1].isspace():
            ordered[-1][1].append(line)
            continue
        # * An indented line continues the bullet above it, exactly like a
        # * numbered record; a separate paragraph would break the item apart.
        if bullets and raw[:1].isspace():
            bullets[-1] = f"{bullets[-1]} {line}"
            continue
        command = _COMMAND_LINE.match(line) if command_table else None
        if command:
            flush_bullets()
            flush_ordered()
            detail, has_alias = _alias_cell(command.group(2))
            commands.append((command.group(1), detail))
            any_alias = any_alias or has_alias
            continue
        bullet = _BULLET_LINE.match(line)
        if bullet:
            flush_ordered()
            flush_commands()
            bullets.append(bullet.group(1))
            continue
        numbered = _ORDERED_LINE.match(line)
        if numbered:
            flush_bullets()
            flush_commands()
            ordered.append((numbered.group(1), [numbered.group(2) or ""]))
            continue
        flush_bullets()
        flush_ordered()
        flush_commands()
        parts.append(f"<p>{line}</p>")
    flush_bullets()
    flush_ordered()
    flush_commands()
    return "".join(parts)


__all__ = [
    "blocks",
    "blocks_message",
    "degrade_mention_buttons",
    "html_message",
    "input_rich",
    "markup_has_buttons",
    "message_with_buttons",
    "text_message",
]
