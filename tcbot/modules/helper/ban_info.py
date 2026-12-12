# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Shared ban-detail formatter: builds the rich ban information card from a ban document."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper import identity
from tcbot.modules.helper.rich.button import mention_button as user_ref
from tcbot.modules.helper.rich.formats import (
    centered_text,
    code,
    divider,
    footer,
    highlight,
    page_title,
    quote,
)
from tcbot.modules.helper.rich.link import message_link
from tcbot.modules.helper.rich.style import bold, italic
from tcbot.modules.helper.rich.table import table
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import t
from tcbot.utils.logger import get_logger
from tcbot.utils.text import esc, truncate
from tcbot.utils.time_and_date import fmt_date, fmt_time

log = get_logger(__name__)

if TYPE_CHECKING:
    from tcbot.database.documents import BanDoc

# ─────────────────────── Ban detail builder ─────────────────────── #


def ban_proof_link(ban: BanDoc) -> str | None:
    """Return the proof message link for a ban record, or ``None``.

    Single owner for the proof link: the proof channel and thread come
    from the configuration, so every ban surface links to the same post.
    A missing proof id renders no link.
    """
    proof_chat, proof_thread = cfg.proofs
    proof_msg_id = ban.get("proof_message_id")
    if not proof_msg_id:
        return None
    return message_link(proof_chat, proof_msg_id, proof_thread)


def ban_date_text(ban: BanDoc, locale: str | None = None) -> str:
    """Return the ban calendar date for display, or the unknown-date notice.

    The notice is escaped here because every consumer places the result in
    a raw table cell: a future translation carrying a metacharacter must
    not enter the rich payload unescaped.
    """
    ts = ban.get("timestamp")
    return (
        fmt_date(ts)
        if ts
        else esc(t("checking.ban_info.unknown_date", locale, plain=True))
    )


def ban_time_text(ban: BanDoc, locale: str | None = None) -> str:
    """Return the ban clock time for display, or the unknown-date notice."""
    ts = ban.get("timestamp")
    return (
        fmt_time(ts) if ts else esc(t("common.action.unknown_time", locale, plain=True))
    )


def ban_status_text(ban: BanDoc, locale: str | None = None) -> str:
    """Return the ban status as a marked active or italic inactive label."""
    if ban.get("is_active"):
        return highlight(t("checking.bans.active", locale, plain=True))
    return italic(t("checking.bans.inactive", locale, plain=True))


async def build_ban_detail(
    ban: BanDoc, target_fname: str | None = None, locale: str | None = None
) -> tuple[str, str | None]:
    """Return (formatted text, proof_link or None) for a ban document."""
    # * BanDoc is total=False: every key access below uses .get() with a
    # * display-safe fallback so a sparse record renders instead of raising.
    uid = ban.get("target_user_id", 0)
    aid = ban.get("actor_user_id", 0)

    if target_fname is None:
        # Fetch mention data for both users in parallel
        r_target, r_admin = await asyncio.gather(
            db.users_cache.get_user_mention_data(uid),
            db.users_cache.get_user_mention_data(aid),
            return_exceptions=True,
        )
        throw_if_cancelled((r_target, r_admin))
        target_fname = r_target[0] if not isinstance(r_target, BaseException) else ""
        target_uname = r_target[1] if not isinstance(r_target, BaseException) else None
        admin_fname = r_admin[0] if not isinstance(r_admin, BaseException) else ""
        admin_uname = r_admin[1] if not isinstance(r_admin, BaseException) else None
    else:
        target_uname = None
        try:
            r_admin = await db.users_cache.get_user_mention_data(aid)
            admin_fname, admin_uname = r_admin
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("Admin mention data lookup failed for %d: %s", aid, exc)
            admin_fname, admin_uname = "", None

    proof_link = ban_proof_link(ban)
    date_str = ban_date_text(ban, locale)
    time_str = ban_time_text(ban, locale)

    # * The table already has a "User" / "Banned by" label, so the cell is the
    # * rich mention button itself and the value never repeats its own label.
    # * A caller-provided numeric fallback is an ID, not a name.
    target_label = identity.display_label(target_fname, locale)
    admin_label = identity.display_label(admin_fname, locale)

    def label(key: str) -> str:
        return bold(t(f"checking.ban_info.table.{key}", locale, plain=True))

    identity_rows = [
        [
            label("user"),
            user_ref(uid, target_label, username=target_uname, mention_url=False),
        ],
        [label("user_id"), code(str(uid))],
        [
            label("banned_by"),
            user_ref(aid, admin_label, username=admin_uname, mention_url=False),
        ],
        [label("admin_id"), code(str(aid))],
    ]
    reason = ban.get("reason", None)
    reason_block = quote(
        italic(truncate(reason, 1000))
        if reason
        else t("checking.events.no_reason", locale),
        author=admin_label,
    )
    notes_rows = [
        [label("ban_id"), code(ban.get("ban_id", ""))],
        [label("status"), ban_status_text(ban, locale)],
        [label("date"), date_str],
        [label("time"), time_str],
    ]
    text = "\n".join(
        (
            page_title(
                t("checking.ban_info.title", locale, plain=True),
                community=cfg.community_name,
            ),
            divider(),
            table(
                [],
                identity_rows,
                raw_cells=True,
                compact=True,
                striped=True,
                default_valign="middle",
            ),
            reason_block,
            table(
                [],
                notes_rows,
                raw_cells=True,
                compact=True,
                striped=True,
                default_valign="middle",
            ),
        )
    )
    return text, proof_link


async def build_ban_summary(
    ban: BanDoc,
    user_id: int,
    user_fname: str,
    admin_fname: str | None = None,
    locale: str | None = None,
) -> tuple[str, str | None]:
    """Return the compact ban summary card and its proof link.

    The /checkme card names the banned user, the reason, the moderator,
    and the date. The display names arrive resolved from the caller; only
    the usernames are read here, because a mention link is built from
    the numeric id and the names are only its label.
    """
    aid = ban.get("actor_user_id", 0)

    _user_r, _admin_r = await asyncio.gather(
        db.users_cache.get_user_mention_data(user_id),
        db.users_cache.get_user_mention_data(aid),
        return_exceptions=True,
    )
    # * Shutdown cancellation propagates; only real outages degrade below.
    throw_if_cancelled((_user_r, _admin_r))
    if isinstance(_user_r, BaseException):
        user_uname = None
    else:
        _, user_uname = _user_r
    if isinstance(_admin_r, BaseException):
        admin_fname_cached, admin_uname = None, None
    else:
        admin_fname_cached, admin_uname = _admin_r

    if admin_fname is None:
        admin_fname = admin_fname_cached or t(
            "common.action.unknown_user", locale, plain=True
        )

    proof_link = ban_proof_link(ban)
    date_str = ban_date_text(ban, locale)
    time_str = ban_time_text(ban, locale)
    # * The names arrive from the caller. A numeric or legacy placeholder is
    # * still an ID, so it must not become the mention label or the quote
    # * author.
    user_label = identity.display_label(user_fname, locale)
    admin_label = identity.display_label(admin_fname, locale)

    def label(key: str) -> str:
        return bold(t(f"checking.ban_info.table.{key}", locale, plain=True))

    rows = [
        [
            label("user"),
            user_ref(user_id, user_label, username=user_uname, mention_url=False),
        ],
        [label("user_id"), code(str(user_id))],
        [
            label("banned_by"),
            user_ref(aid, admin_label, username=admin_uname, mention_url=False),
        ],
        [label("ban_id"), code(ban.get("ban_id", ""))],
        [label("date"), date_str],
        [label("time"), time_str],
    ]
    reason = ban.get("reason", None)
    reason_block = quote(
        italic(truncate(reason, 1000))
        if reason
        else t("checking.events.no_reason", locale),
        author=admin_label,
    )
    text = "\n".join(
        (
            page_title(
                t("checking.checkme.status_title", locale, plain=True),
                community=cfg.community_name,
            ),
            divider(),
            centered_text(
                highlight(t("checking.checkme.banned_badge", locale, plain=True)),
                raw=True,
            ),
            table(
                [],
                rows,
                raw_cells=True,
                compact=True,
                striped=True,
                default_valign="middle",
            ),
            reason_block,
            footer(t("checking.checkme.footer", locale, plain=True)),
        )
    )
    return text, proof_link
