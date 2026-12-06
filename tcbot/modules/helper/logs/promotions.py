# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Promotion-request card and decision log surfaces."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tcbot import cfg
from tcbot.modules.helper.logs.common import LogBuilder

if TYPE_CHECKING:
    from datetime import datetime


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
