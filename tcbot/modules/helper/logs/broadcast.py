# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Broadcast campaign log surface."""

from __future__ import annotations

from tcbot import cfg
from tcbot.modules.helper.logs.common import LogBuilder
from tcbot.modules.helper.rich.style import truncate

# * Caps the broadcast log preview to one line of the operator's message.
_MAX_BROADCAST_PREVIEW_LEN: int = 100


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
