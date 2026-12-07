# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Shared audit-log builder: fluent fields rendered as rich tables."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tcbot.modules.helper import identity
from tcbot.modules.helper.rich.formats import code, divider, page_title, paragraph
from tcbot.modules.helper.rich.link import link
from tcbot.modules.helper.rich.style import bold
from tcbot.modules.helper.rich.table import table
from tcbot.utils.text import esc
from tcbot.utils.time_and_date import fmt_date, fmt_time, utc_now

if TYPE_CHECKING:
    from datetime import datetime


class LogBuilder:
    """Fluent builder for audit-log messages rendered as rich tables.

    Every label/value pair is a row in a compact two-column table without a
    header row, the same layout the statistics panels use: the bold label is
    the column heading, so repeating ``Field | Value`` above each section only
    adds noise. Trusted markup from mention, code, and link helpers stays live
    in cells; untrusted values are escaped once by the owning helper.
    Headings, section dividers, and free-form notes render as their own rich
    blocks.
    """

    __slots__ = ("_items",)

    def __init__(self, title: str) -> None:
        """Start a new log message with the given title header.

        The title renders as the shared centered bold panel title followed
        by a divider, like every other panel in the bot. ``page_title()``
        escapes it, so callers can pass raw config or user-facing strings
        without breaking the rich markup sent to the log.
        """
        self._items: list[tuple[str, str | list[str]]] = [
            ("heading", page_title(str(title))),
            ("divider", divider()),
        ]

    def detail_field(self, label: str, rendered: str) -> LogBuilder:
        """Append a trusted rich value under ``label`` as one table row."""
        self._items.append(("row", [bold(label), rendered]))
        return self

    def field(
        self,
        label: str,
        value: object,
        *,
        escape: bool = True,
    ) -> LogBuilder:
        """Append one label/value row. The value is escaped by default."""
        v = esc(str(value)) if escape else str(value)
        return self.detail_field(label, v)

    def code_field(self, label: str, value: object) -> LogBuilder:
        """Append one label/value row whose value is an inline code span."""
        return self.detail_field(label, code(str(value)))

    def mention_field(
        self,
        label: str,
        user_id: int,
        name: str,
        username: str | None = None,
        *,
        last_name: str | None = None,
        unknown: str = "Unknown user",
    ) -> LogBuilder:
        """Append one label/value row whose value is a user mention.

        The person row never repeats the numeric ID: the ID already has its own
        row, and a numeric fallback in the name slot reads as if it were the
        nickname. The full name is rendered, and a known username is shown as
        text beside the button (a button URL does not tell a reader what the
        account is). A placeholder name renders as ``@username`` when one is
        known, and as ``unknown`` otherwise.
        """
        person = identity.Person(
            user_id=user_id,
            first_name=name or "",
            last_name=last_name or "",
            username=username,
        )
        return self.detail_field(label, identity.person_cell(person, unknown=unknown))

    def person_field(
        self,
        label: str,
        person: identity.Person,
        *,
        locale: str | None = None,
        mention_url: bool = True,
    ) -> LogBuilder:
        """Append one canonical person row (full name, username, safe fallback)."""
        return self.detail_field(
            label,
            identity.person_cell(person, locale, mention_url=mention_url),
        )

    def link_field(self, label: str, text: str, url: str) -> LogBuilder:
        """Append one label/value row whose value is a hyperlink."""
        return self.detail_field(label, link(text, url))

    def raw(self, text: str) -> LogBuilder:
        """Append a free-form rich paragraph. Caller owns any inline markup."""
        self._items.append(("raw", paragraph(text)))
        return self

    def block(self, markup: str) -> LogBuilder:
        """Append one trusted rich block as-is (never wrapped in a paragraph)."""
        self._items.append(("block", markup))
        return self

    def section(self) -> LogBuilder:
        """Insert a rich divider between field tables."""
        self._items.append(("divider", divider()))
        return self

    def date(self, ts: datetime | None = None, *, label: str = "") -> LogBuilder:
        """Append a date and a time row for one timestamp.

        Date and time are never joined into one value: each gets its own row so
        log readers can scan either independently. A caller that groups several
        timestamps passes a short ``label`` (``Commit``, ``Update``,
        ``Submitted``) so the pair reads as ``Commit date`` / ``Commit time``
        instead of two ambiguous ``Time`` rows. Without a label the rows are
        ``Date`` and ``Time``.
        """
        value = ts if ts is not None else utc_now()
        rendered_time = f"{fmt_time(value)} UTC"
        if label:
            self.detail_field(f"{label} date", fmt_date(value))
            return self.detail_field(f"{label} time", rendered_time)
        self.detail_field("Date", fmt_date(value))
        return self.detail_field("Time", rendered_time)

    def build(self) -> str:
        """Return the assembled rich message with fields grouped into tables."""
        parts: list[str] = []
        rows: list[list[str]] = []

        def flush() -> None:
            if rows:
                parts.append(
                    table(
                        [],
                        rows,
                        compact=True,
                        striped=True,
                        raw_cells=True,
                    )
                )
                rows.clear()

        for kind, content in self._items:
            if kind == "row" and isinstance(content, list):
                rows.append(content)
                continue
            flush()
            if isinstance(content, str):
                parts.append(content)
        flush()
        return "\n".join(parts)

    def __str__(self) -> str:
        """Delegate to build so str(builder) works naturally."""
        return self.build()
