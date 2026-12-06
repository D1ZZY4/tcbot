# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Ban, re-ban, and unban audit-log surfaces."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tcbot import cfg
from tcbot.modules.helper.logs.common import LogBuilder
from tcbot.modules.helper.rich.style import truncate

# * A stored reason is moderator free text. The audit log keeps a generous
# * corruption guard so one pathological value cannot reject the whole log
# * message at Telegram's rich-message limit.
_REASON_LOG_LEN: int = 1000

if TYPE_CHECKING:
    from datetime import datetime


def ban_log(
    target_id: int,
    target_fname: str,
    admin_id: int,
    admin_fname: str,
    reason: str,
    ban_id: str,
    timestamp: datetime | None = None,
) -> str:
    """Return a new federation-ban audit-log message."""
    return (
        LogBuilder(f"New {cfg.community_name} Ban")
        .mention_field("Admin", admin_id, admin_fname)
        .code_field("Admin ID", admin_id)
        .section()
        .mention_field("User", target_id, target_fname)
        .code_field("User ID", target_id)
        .code_field("Ban ID", ban_id)
        .field(
            "Reason",
            truncate(reason, _REASON_LOG_LEN) if reason else "No reason provided",
        )
        .section()
        .date(timestamp, label="Commit")
        .build()
    )


def ban_update_log(
    target_id: int,
    target_fname: str,
    new_admin_id: int,
    new_admin_fname: str,
    old_admin_id: int,
    old_admin_fname: str,
    reason: str,
    ban_id: str,
    original_ts: datetime,
) -> str:
    """Update-ban audit-log message."""
    return (
        LogBuilder(f"Update {cfg.community_name} Ban")
        .mention_field("Admin", new_admin_id, new_admin_fname)
        .code_field("Admin ID", new_admin_id)
        .mention_field("Previous Admin", old_admin_id, old_admin_fname)
        .code_field("Previous Admin ID", old_admin_id)
        .section()
        .mention_field("User", target_id, target_fname)
        .code_field("User ID", target_id)
        .code_field("Ban ID", ban_id)
        .field(
            "Reason",
            truncate(reason, _REASON_LOG_LEN) if reason else "No reason provided",
        )
        .section()
        .date(original_ts, label="Commit")
        .date(label="Update")
        .build()
    )


def unban_log(
    target_id: int,
    target_fname: str,
    admin_id: int,
    admin_fname: str,
    ban_id: str,
    reason: str | None = None,
) -> str:
    """Unban audit-log message."""
    b = (
        LogBuilder(f"{cfg.community_name} Unban")
        .mention_field("Admin", admin_id, admin_fname)
        .code_field("Admin ID", admin_id)
        .mention_field("User", target_id, target_fname)
        .code_field("User ID", target_id)
        .code_field("Ban ID", ban_id)
    )
    if reason:
        b.field("Unban reason", truncate(reason, _REASON_LOG_LEN))
    return b.section().date().build()
