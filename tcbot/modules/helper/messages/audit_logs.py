# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Audit-log builders for moderation actions, roles, promotions, and groups."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper.logs.common import LogBuilder
from tcbot.modules.helper.rich.style import truncate
from tcbot.utils.i18n import esc, link, safe_username
from tcbot.utils.logger import get_logger

if TYPE_CHECKING:
    from datetime import datetime

log = get_logger(__name__)

# * Caps the broadcast log preview to one line of the operator's message.
_MAX_BROADCAST_PREVIEW_LEN: int = 100


# ──────────────────────── Moderation logs ─────────────────────── #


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
        .field("Reason", reason or "No reason provided")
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
        .field("Reason", reason or "No reason provided")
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
        .field("Reason", reason or "No reason provided")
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


# ──────────────────────── Roles logs ─────────────────────── #


def promoted(
    target_id: int,
    target_fname: str,
    role: str,
    by_id: int,
    by_fname: str,
) -> str:
    """Unified promotion audit-log for Admin / Developer / Moderator.

    Single shape: the role is shown as a field below the user, not in the title.
    """
    role_label = db.users_roles.role_label(role)
    return (
        LogBuilder(f"New {cfg.community_name} Promoted")
        .mention_field("User", target_id, target_fname)
        .code_field("User ID", target_id)
        .field("Role", role_label)
        .section()
        .mention_field("Promoted by", by_id, by_fname)
        .code_field("Promoted by ID", by_id)
        .section()
        .date()
        .build()
    )


def demoted(
    target_id: int,
    target_fname: str,
    role: str,
    by_id: int,
    by_fname: str,
) -> str:
    """Unified demotion audit-log: manual demote and ban/kick demote share one format."""
    role_label = db.users_roles.role_label(role)
    return (
        LogBuilder(f"{cfg.community_name} Demoted")
        .mention_field("User", target_id, target_fname)
        .code_field("User ID", target_id)
        .field("Role removed", role_label)
        .section()
        .mention_field("Demoted by", by_id, by_fname)
        .code_field("Demoted by ID", by_id)
        .section()
        .date()
        .build()
    )


def ownership_transferred(
    new_owner_id: int,
    new_owner_fname: str,
    old_owner_id: int,
    old_owner_fname: str,
) -> str:
    """Ownership transfer audit-log."""
    return (
        LogBuilder(f"{cfg.community_name} Ownership Transferred")
        .mention_field("New Owner", new_owner_id, new_owner_fname)
        .code_field("New Owner ID", new_owner_id)
        .section()
        .mention_field("Previous Owner", old_owner_id, old_owner_fname)
        .code_field("Previous Owner ID", old_owner_id)
        .section()
        .date()
        .build()
    )


def promote_request_log(
    user_id: int,
    user_fname: str,
    username: str | None,
    request_id: str,
    *,
    decision: str | None = None,
    decided_by_id: int | None = None,
    decided_by_fname: str | None = None,
    requested_at: datetime | None = None,
) -> str:
    """Promotion-request card sent to the Owner, with an optional decision.

    The decision form is rebuilt from the stored request instead of appending
    text to the existing message. That keeps the card structure and escapes a
    member-supplied name once, whether the original card still exists or not.
    The date and time stay the request time, not the decision time.
    """
    uname_part = f"@{username}" if username else "N/A"
    builder = (
        LogBuilder(f"{cfg.community_name} Promotion Request")
        .mention_field("User", user_id, user_fname)
        .code_field("User ID", user_id)
        .field("Username", uname_part)
        .section()
        .code_field("Request ID", request_id)
    )
    if decision and decided_by_id is not None:
        builder.section().mention_field(
            decision,
            decided_by_id,
            decided_by_fname or "",
        ).code_field(f"{decision} ID", decided_by_id)
    return builder.date(requested_at).build()


def promote_approved_log(
    target_id: int,
    target_fname: str,
    admin_id: int,
    admin_fname: str,
    request_id: str,
) -> str:
    """Audit-log written when a promotion request is approved."""
    return (
        LogBuilder(f"New {cfg.community_name} Admin Promoted")
        .mention_field("Admin", target_id, target_fname)
        .code_field("User ID", target_id)
        .section()
        .mention_field("Promoted by", admin_id, admin_fname)
        .code_field("Promoted by ID", admin_id)
        .section()
        .code_field("Request ID", request_id)
        .date()
        .build()
    )


def promote_rejected_log(
    target_id: int,
    target_fname: str,
    admin_id: int,
    admin_fname: str,
    request_id: str,
) -> str:
    """Audit-log written when a promotion request is rejected."""
    return (
        LogBuilder(f"{cfg.community_name} Promotion Request Rejected")
        .mention_field("User", target_id, target_fname)
        .code_field("User ID", target_id)
        .section()
        .mention_field("Rejected by", admin_id, admin_fname)
        .code_field("Rejected by ID", admin_id)
        .section()
        .code_field("Request ID", request_id)
        .date()
        .build()
    )


# ──────────────────────── Groups logs ─────────────────────── #


def group_connected_log(
    chat_id: int,
    chat_title: str,
    owner_id: int,
    owner_fname: str,
    chat_username: str | None = None,
) -> str:
    """Return a new federation-connected-group audit-log message."""
    uname = safe_username(chat_username)
    if uname:
        group_display = link(chat_title, f"https://t.me/{uname}")
    else:
        group_display = esc(chat_title)
    return (
        LogBuilder(f"New {cfg.community_name} Connected Group")
        .detail_field("Group", group_display)
        .code_field("Group ID", chat_id)
        .section()
        .mention_field("Added by Owner", owner_id, owner_fname)
        .code_field("Added by ID", owner_id)
        .section()
        .date()
        .build()
    )


def group_connection_rejected_log(
    chat_id: int,
    chat_title: str,
    owner_id: int,
    owner_fname: str,
) -> str:
    """Connection-rejected audit-log message."""
    unknown = "Unknown user"
    return (
        LogBuilder(f"{cfg.community_name} Connection Rejected")
        .field("Group", chat_title)
        .code_field("Group ID", chat_id)
        .section()
        .mention_field("Rejected by Owner", owner_id, owner_fname, unknown=unknown)
        .code_field("Rejected by ID", owner_id)
        .section()
        .date()
        .build()
    )


def group_disconnected_log(
    chat_id: int,
    chat_title: str,
    actor_id: int,
    actor_fname: str,
) -> str:
    """Group-disconnected audit-log message."""
    return (
        LogBuilder(f"{cfg.community_name} Group Disconnected")
        .field("Group", chat_title)
        .code_field("Group ID", chat_id)
        .section()
        .mention_field("Removed by", actor_id, actor_fname)
        .code_field("Removed by ID", actor_id)
        .section()
        .date()
        .build()
    )


def group_bot_removed_log(
    chat_id: int,
    chat_title: str,
) -> str:
    """Audit-log written when the bot is removed from a connected group."""
    return (
        LogBuilder(f"{cfg.community_name} Group Removed Bot")
        .field("Group", chat_title)
        .code_field("Group ID", chat_id)
        .section()
        .date()
        .build()
    )


def broadcast_log(
    admin_id: int,
    admin_fname: str,
    message_preview: str,
    success: int,
    failed: int,
) -> str:
    """Broadcast audit-log message."""
    preview = truncate(message_preview, _MAX_BROADCAST_PREVIEW_LEN)
    return (
        LogBuilder(f"{cfg.community_name} Broadcast Sent")
        .mention_field("Admin", admin_id, admin_fname)
        .code_field("Admin ID", admin_id)
        .field("Message preview", preview)
        .section()
        .field("Groups reached", str(success))
        .field("Failed deliveries", str(failed))
        .section()
        .date()
        .build()
    )
