# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Moderation action log surfaces: mute, kick, warn, and their reversals."""

from __future__ import annotations

from tcbot import cfg
from tcbot.modules.helper.logs.common import LogBuilder
from tcbot.modules.helper.rich.style import truncate

# * Same corruption guard as the ban logs: one pathological stored reason
# * must not reject the whole audit message at the rich-message limit.
_REASON_LOG_LEN: int = 1000


def mute_log(
    target_id: int,
    target_fname: str,
    admin_id: int,
    admin_fname: str,
    reason: str,
    duration_str: str,
) -> str:
    """Federation-mute audit-log message."""
    return (
        LogBuilder(f"{cfg.community_name} Muted")
        .mention_field("Admin", admin_id, admin_fname)
        .code_field("Admin ID", admin_id)
        .mention_field("User", target_id, target_fname)
        .code_field("User ID", target_id)
        .field(
            "Reason",
            truncate(reason, _REASON_LOG_LEN) if reason else "No reason provided",
        )
        .field("Duration", duration_str)
        .section()
        .date()
        .build()
    )


def unmute_log(
    target_id: int,
    target_fname: str,
    admin_id: int,
    admin_fname: str,
) -> str:
    """Federation-unmute audit-log message."""
    return (
        LogBuilder(f"{cfg.community_name} Federation Unmute")
        .mention_field("Admin", admin_id, admin_fname)
        .code_field("Admin ID", admin_id)
        .mention_field("User", target_id, target_fname)
        .code_field("User ID", target_id)
        .section()
        .date()
        .build()
    )


def kick_log(
    target_id: int,
    target_fname: str,
    admin_id: int,
    admin_fname: str,
    reason: str,
    chat_id: int,
    chat_title: str,
) -> str:
    """Kick audit-log message."""
    return (
        LogBuilder(f"{cfg.community_name} Kicked")
        .mention_field("Admin", admin_id, admin_fname)
        .code_field("Admin ID", admin_id)
        .mention_field("User", target_id, target_fname)
        .code_field("User ID", target_id)
        .field(
            "Reason",
            truncate(reason, _REASON_LOG_LEN) if reason else "No reason provided",
        )
        .field("Group", chat_title)
        .code_field("Group ID", chat_id)
        .section()
        .date()
        .build()
    )


def resetwarns_log(
    target_id: int,
    target_fname: str,
    admin_id: int,
    admin_fname: str,
    removed: int,
    chat_id: int,
    chat_title: str,
) -> str:
    """Reset-warns audit-log message."""
    return (
        LogBuilder(f"{cfg.community_name} Reset Warns")
        .mention_field("Admin", admin_id, admin_fname)
        .code_field("Admin ID", admin_id)
        .mention_field("User", target_id, target_fname)
        .code_field("User ID", target_id)
        .field("Warnings cleared", str(removed))
        .field("Group", chat_title)
        .code_field("Group ID", chat_id)
        .section()
        .date()
        .build()
    )


def warn_log(
    target_id: int,
    target_fname: str,
    admin_id: int,
    admin_fname: str,
    reason: str,
    count: int,
    warn_limit: int,
    chat_id: int,
    chat_title: str,
) -> str:
    """Warn audit-log message."""
    return (
        LogBuilder(f"{cfg.community_name} Warn")
        .mention_field("Admin", admin_id, admin_fname)
        .code_field("Admin ID", admin_id)
        .mention_field("User", target_id, target_fname)
        .code_field("User ID", target_id)
        .field(
            "Reason",
            truncate(reason, _REASON_LOG_LEN) if reason else "No reason provided",
        )
        .field("Warnings", f"{count}/{warn_limit}")
        .field("Group", chat_title)
        .code_field("Group ID", chat_id)
        .section()
        .date()
        .build()
    )


def unwarn_log(
    target_id: int,
    target_fname: str,
    admin_id: int,
    admin_fname: str,
    new_count: int,
    warn_limit: int,
    chat_id: int,
    chat_title: str,
) -> str:
    """Unwarn audit-log message."""
    return (
        LogBuilder(f"{cfg.community_name} Unwarn")
        .mention_field("Admin", admin_id, admin_fname)
        .code_field("Admin ID", admin_id)
        .mention_field("User", target_id, target_fname)
        .code_field("User ID", target_id)
        .field("Warnings now", f"{new_count}/{warn_limit}")
        .field("Group", chat_title)
        .code_field("Group ID", chat_id)
        .section()
        .date()
        .build()
    )
