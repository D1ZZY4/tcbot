# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Connected-group lifecycle log surfaces."""

from __future__ import annotations

from tcbot import cfg
from tcbot.modules.helper.logs.common import LogBuilder
from tcbot.modules.helper.rich.button import is_valid_username
from tcbot.modules.helper.rich.link import link
from tcbot.modules.helper.rich.style import esc


def group_connected_log(
    chat_id: int,
    chat_title: str,
    owner_id: int,
    owner_fname: str,
    chat_username: str | None = None,
) -> str:
    """Return a new federation-connected-group audit-log message."""
    uname = chat_username if is_valid_username(chat_username) else None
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


def group_bot_demoted_log(
    chat_id: int,
    chat_title: str,
) -> str:
    """Audit-log written when the bot loses administrator rights in a group."""
    return (
        LogBuilder(f"{cfg.community_name} Group Bot Demoted")
        .field("Group", chat_title)
        .code_field("Group ID", chat_id)
        .section()
        .field(
            "Note",
            "Federation bans cannot be enforced there until admin rights are restored.",
        )
        .section()
        .date()
        .build()
    )
