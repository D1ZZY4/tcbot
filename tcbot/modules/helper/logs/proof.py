# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Proof metadata captions attached below the archived evidence."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tcbot.modules.helper import identity
from tcbot.modules.helper.rich.formats import code
from tcbot.modules.helper.rich.link import link
from tcbot.modules.helper.rich.style import bold, esc
from tcbot.modules.helper.rich.table import table
from tcbot.utils.time_and_date import fmt_date, fmt_time, utc_now

if TYPE_CHECKING:
    from datetime import datetime


def _proof_table(rows: list[list[str]]) -> str:
    """Render the proof metadata as a compact label/value rich table.

    Headerless like every other label/value table: the bold label is the
    column heading. A Telegram caption only accepts inline text, so the table
    is a separate block directly after the slideshow rather than a figcaption
    child.
    """
    return table(
        [],
        rows,
        compact=True,
        striped=True,
        raw_cells=True,
    )


def proof_caption_new(
    target_id: int,
    admin_id: int,
    admin_fname: str,
    timestamp: datetime,
) -> str:
    """Render the initial proof metadata as a rich table below the slideshow."""
    return _proof_table(
        [
            [bold("User ID"), code(str(target_id))],
            [bold("Admin"), esc(identity.display_label(admin_fname))],
            [bold("Admin ID"), code(str(admin_id))],
            [bold("Commit date"), fmt_date(timestamp)],
            [bold("Commit time"), f"{fmt_time(timestamp)} UTC"],
        ]
    )


def proof_caption_update(
    target_id: int,
    admin_id: int,
    admin_fname: str,
    original_ts: datetime,
    prev_proof_lnk: str | None = None,
) -> str:
    """Render replacement proof metadata as a rich table."""
    rows = [
        [bold("User ID"), code(str(target_id))],
        [bold("Admin"), esc(identity.display_label(admin_fname))],
        [bold("Admin ID"), code(str(admin_id))],
    ]
    if prev_proof_lnk:
        rows.append([bold("Previous proof"), link("View", prev_proof_lnk)])
    updated_at = utc_now()
    rows.extend(
        [
            [bold("Commit date"), fmt_date(original_ts)],
            [bold("Commit time"), f"{fmt_time(original_ts)} UTC"],
            [bold("Update date"), fmt_date(updated_at)],
            [bold("Update time"), f"{fmt_time(updated_at)} UTC"],
        ]
    )
    return _proof_table(rows)
