# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Appeal review, submission, decision, and unban log surfaces.

Every appeal log shares one skeleton: the appellant's identity, a divider,
the decision it belongs to with its appeal link, then the state-specific
rows (status, submitted timestamp, reviewer) and a closing timestamp. One
helper builds that skeleton so a review card, its APPEALS copy, the log
channel entry, and its decided edit cannot drift apart.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tcbot import cfg
from tcbot.modules.helper.logs.common import LogBuilder
from tcbot.modules.helper.rich.formats import quote
from tcbot.modules.helper.rich.style import truncate
from tcbot.utils.i18n import esc
from tcbot.utils.time_and_date import fmt_date, fmt_time

if TYPE_CHECKING:
    from datetime import datetime

# * Enough for a reviewer to judge an appeal when the forwarded original
# * could not be posted to the appeals destination.
_APPEAL_EXCERPT_MAX: int = 600


def _appeal_log(
    title: str,
    *,
    target_id: int,
    target_fname: str,
    ban_id: str,
    appeal_link: str = "",
    appeal_excerpt: str = "",
) -> LogBuilder:
    """Start an appeal log with the identity and decision sections."""
    b = (
        LogBuilder(title)
        .mention_field("User", target_id, target_fname)
        .code_field("User ID", target_id)
        .section()
        .code_field("Ban ID", ban_id)
    )
    if appeal_link:
        b.link_field("Appeal", "View", appeal_link)
    elif not appeal_excerpt:
        b.field("Appeal", "N/A")
    if appeal_excerpt:
        # The member's own words, set apart as a quote so a reviewer reads
        # the request itself, not only a link to it.
        b.section().block(quote(esc(truncate(appeal_excerpt, _APPEAL_EXCERPT_MAX))))
    return b


def appeal_received_log(
    target_id: int,
    target_fname: str,
    ban_id: str,
    appeal_link: str,
    *,
    appeal_excerpt: str = "",
) -> str:
    """Review card posted to MAIN_GROUP and the appeals destination.

    The forwarded original message is the usual path to the appeal text. If
    that forward failed, the excerpt keeps the reviewers from deciding a
    request they never saw.
    """
    return (
        _appeal_log(
            f"New {cfg.community_name} Appeal Request",
            target_id=target_id,
            target_fname=target_fname,
            ban_id=ban_id,
            appeal_link=appeal_link,
            appeal_excerpt=appeal_excerpt,
        )
        .field("Status", "Pending review")
        .section()
        .date(label="Submitted")
        .build()
    )


def appeal_submitted_log(
    target_id: int,
    target_fname: str,
    ban_id: str,
    appeal_link: str,
) -> str:
    """Build the initial log message posted to the log channel on submission."""
    return (
        _appeal_log(
            f"New {cfg.community_name} Appeal Submitted",
            target_id=target_id,
            target_fname=target_fname,
            ban_id=ban_id,
            appeal_link=appeal_link,
        )
        .section()
        .date(label="Submitted")
        .build()
    )


def _appeal_decision_edit(
    title: str,
    decision_label: str,
    timestamp_label: str,
    target_id: int,
    target_fname: str,
    admin_id: int,
    admin_fname: str,
    ban_id: str,
    appeal_link: str = "",
    submitted_at: datetime | None = None,
) -> str:
    submitted_date = fmt_date(submitted_at) if submitted_at else "N/A"
    submitted_time = fmt_time(submitted_at) if submitted_at else "N/A"
    return (
        _appeal_log(
            title,
            target_id=target_id,
            target_fname=target_fname,
            ban_id=ban_id,
            appeal_link=appeal_link,
        )
        .section()
        # * The values are pre-formatted digits: pass them through instead
        # * of escaping twice like the default field() does.
        .field("Submitted date", submitted_date, escape=False)
        .field("Submitted time", submitted_time, escape=False)
        .mention_field(decision_label, admin_id, admin_fname)
        .code_field(f"{decision_label} ID", admin_id)
        .date(label=timestamp_label)
        .build()
    )


def appeal_approved_edit(
    target_id: int,
    target_fname: str,
    admin_id: int,
    admin_fname: str,
    ban_id: str,
    appeal_link: str = "",
    submitted_at: datetime | None = None,
) -> str:
    """Edited version of the submitted log shown when an appeal is approved."""
    return _appeal_decision_edit(
        f"{cfg.community_name} Appeal Approved",
        "Approved by",
        "Approved",
        target_id,
        target_fname,
        admin_id,
        admin_fname,
        ban_id,
        appeal_link,
        submitted_at,
    )


def appeal_rejected_edit(
    target_id: int,
    target_fname: str,
    admin_id: int,
    admin_fname: str,
    ban_id: str,
    appeal_link: str = "",
    submitted_at: datetime | None = None,
) -> str:
    """Edited version of the submitted log shown when an appeal is rejected."""
    return _appeal_decision_edit(
        f"{cfg.community_name} Appeal Rejected",
        "Rejected by",
        "Rejected",
        target_id,
        target_fname,
        admin_id,
        admin_fname,
        ban_id,
        appeal_link,
        submitted_at,
    )


def appeal_unban_log(
    target_id: int,
    target_fname: str,
    admin_id: int,
    admin_fname: str,
    ban_id: str,
) -> str:
    """Separate unban log posted to the log channel when an appeal is approved."""
    return (
        LogBuilder(f"{cfg.community_name} Unban (via Appeal)")
        .mention_field("Admin", admin_id, admin_fname)
        .code_field("Admin ID", admin_id)
        .mention_field("User", target_id, target_fname)
        .code_field("User ID", target_id)
        .code_field("Ban ID", ban_id)
        .section()
        .date()
        .build()
    )
