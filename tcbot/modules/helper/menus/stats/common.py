# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Shared stats menu layout: paging bounds and the panel header."""

from __future__ import annotations

from tcbot import cfg
from tcbot.modules.helper.rich.formats import page_title
from tcbot.utils.i18n import divider, t

# * Five rows keep each table well inside Telegram's rich-message limits
# * (32768 UTF-8 characters, 500 blocks) while staying easy to scan.
PAGE_SIZE: int = 5
SEARCH_LIMIT: int = 30
# * A ban reason is moderator free text. The list view keeps one short line
# * so a long reason cannot stretch the table past a phone screen; the full
# * text stays in the ban detail card.
REASON_PREVIEW_LEN: int = 60
# * The roster renders every role into one message. Forty rows per role keep
# * the four tables together inside Telegram's 32768-character rich limit;
# * a larger staff is counted in the caption and named in the more-notice.
ROSTER_ROLE_CAP: int = 40


def title(locale: str | None, key: str) -> str:
    """Render one panel title as ``Title · Community`` plus divider.

    The centered bold title and its divider are one unit, so every stats
    panel opens with the same header shape as the check panels.
    """
    heading = page_title(t(key, locale, plain=True), community=cfg.community_name)
    return f"{heading}\n{divider()}"
