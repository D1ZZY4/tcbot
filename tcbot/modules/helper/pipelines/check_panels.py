# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Profile and federation-record views for the /check command."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast

from pyrogram import Client
from pyrogram.types import InlineKeyboardMarkup

from tcbot import database as db
from tcbot.modules.helper.ban_info import build_ban_detail
from tcbot.modules.helper.buttons import (
    back_to_module_btn,
    check_back_markup,
    check_profile_btn,
    detail_btn,
    paged_drill_btn,
)
from tcbot.modules.helper.identity import recognition_note
from tcbot.modules.helper.pipelines.check_common import (
    BAN_LIST_REASON_LEN,
    PAGE_SIZE,
    StatusEmphasis,
    appeal_ts,
    ban_ts,
    caveat_footer,
    paged_records,
    panel_title,
    reason_markup,
    record_footer,
    resolve_user_info,
    status_markup,
)
from tcbot.modules.helper.pipelines.check_events import CheckEventsMixin
from tcbot.modules.helper.rich.formats import highlight, paragraph
from tcbot.modules.helper.rich.table import TableCell, table, table_cell
from tcbot.utils.dispatch import gather_bounded, throw_if_cancelled
from tcbot.utils.i18n import Safe, bold, code, italic, t, user_ref
from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import fmt_date, fmt_time

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from datetime import datetime

    from tcbot.database.documents import BanDoc

log = get_logger(__name__)

# * Detail buttons hold three per row so a long ban history keeps a compact
# * numbered grid above its Prev/Next row.
_BTNS_PER_ROW = 3


# ────────────────────────── Profile view ────────────────────────── #


class CheckProfileMixin:
    """Top-level profile builder for the /check command."""

    @classmethod
    async def profile(
        cls,
        bot: Client,
        target_id: int,
        *,
        executor_id: int | None = None,
        locale: str | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Build the top-level profile view: identity plus counts."""
        _reads: list[Any] = [
            resolve_user_info(bot, target_id),
            db.users_roles.role_meta(target_id),
            db.bans_db.get_active_ban(target_id),
            db.mutes_db.get_active_mute(target_id),
            db.bans_db.user_ban_count(target_id),
            db.bans_db.user_appeal_count(target_id),
            db.warns_db.user_total_warns(target_id),
            db.warns_db.user_warn_groups(target_id),
            db.kicks_db.user_kick_count(target_id),
            db.mutes_db.user_mute_count(target_id),
        ]
        if executor_id is not None:
            _reads.append(recognition_note(bot, executor_id, target_id, locale))
        _results = await gather_bounded(_reads)
        throw_if_cancelled(_results)
        r_user_info = _results[0]
        r_role_meta = _results[1]
        ban_failed = isinstance(_results[2], BaseException)
        mute_failed = isinstance(_results[3], BaseException)
        counts_failed = any(isinstance(r, BaseException) for r in _results[4:10])
        active_ban = _results[2] if not ban_failed else None
        active_mute = _results[3] if not mute_failed else None

        def count_or_unknown(index: int) -> int | Safe:
            """Render a failed counter as an explicit unknown, never as zero."""
            value = _results[index]
            if isinstance(value, BaseException):
                return Safe(t("checking.profile.unknown", locale))
            return int(value)

        ban_total = count_or_unknown(4)
        appeal_total = count_or_unknown(5)
        warn_total = count_or_unknown(6)
        _wg = _results[7] if not isinstance(_results[7], BaseException) else None
        warn_groups: list[tuple[int, int]] = (
            cast("list[tuple[int, int]]", _wg) if _wg is not None else []
        )
        warn_groups_failed = _wg is None and isinstance(_results[7], BaseException)
        # * The federation total is the sum of the per-group counts that the
        # * warn-group read already returned, so a second query would read
        # * the same rows again. An unreadable group list is not "no groups".
        fed_warn_total: int | Safe = (
            Safe(t("checking.profile.unknown", locale))
            if warn_groups_failed
            else sum(count for _, count in warn_groups)
        )
        warn_group_count: int | Safe = (
            Safe(t("checking.profile.unknown", locale))
            if warn_groups_failed
            else len(warn_groups)
        )
        kick_total = count_or_unknown(8)
        mute_total = count_or_unknown(9)
        if isinstance(r_user_info, BaseException):
            log.error(
                "resolve_user_info failed for %d: %s",
                target_id,
                r_user_info,
                exc_info=r_user_info,
            )
            # * A failed lookup is not a nickname. The ID has its own row, so
            # * the name cell must render the localized unknown label.
            fname, uname = "", None
        else:
            fname, uname = cast("tuple[str, str | None]", r_user_info)
        if isinstance(r_role_meta, BaseException):
            log.error(
                "role_meta failed for %d: %s",
                target_id,
                r_role_meta,
                exc_info=r_role_meta,
            )
            role, role_by_id, role_at = None, None, None
        else:
            role, role_by_id, role_at = cast(
                "tuple[str | None, int | None, datetime | None]", r_role_meta
            )
        identity_note: str | None = None
        if len(_results) > 10:
            r_note = _results[10]
            if isinstance(r_note, str):
                identity_note = r_note
        role_label = (
            db.users_roles.role_label(role)
            if role
            else (
                t("checking.profile.unknown", locale)
                if isinstance(r_role_meta, BaseException)
                else t("checking.profile.regular", locale)
            )
        )
        active_ban_doc = cast("BanDoc | None", active_ban)
        if ban_failed:
            active_part = t("checking.profile.unknown", locale)
        elif active_ban_doc:
            ban_id = (
                str(active_ban_doc.get("ban_id", ""))
                if isinstance(active_ban_doc, dict)
                else ""
            )
            active_part = (
                f"{highlight(t('checking.profile.yes', locale, plain=True))} "
                f"{code(ban_id)}"
            )
        else:
            active_part = italic(t("checking.profile.no", locale, plain=True))
        if mute_failed:
            active_mute_part = t("checking.profile.unknown", locale)
        elif active_mute:
            active_mute_part = highlight(t("checking.profile.yes", locale, plain=True))
        else:
            active_mute_part = italic(t("checking.profile.no", locale, plain=True))

        def label(key: str) -> str:
            return bold(t(f"checking.profile.table.{key}", locale, plain=True))

        def group_header(label_key: str) -> TableCell:
            return table_cell(
                bold(t(label_key, locale, plain=True)),
                header=True,
                colspan=2,
                align="center",
                raw=True,
            )

        uname_value = (
            t("checking.profile.table.username_value", locale, name=uname)
            if uname
            else t("checking.profile.username_none", locale, plain=True)
        )
        unknown = t("common.action.unknown_user", locale, plain=True)
        identity_rows: list[list[str | TableCell]] = [
            [group_header("checking.profile.identity")],
            [
                label("name"),
                Safe(user_ref(target_id, fname or unknown, uname)),
            ],
            [label("id"), Safe(code(str(target_id)))],
            [label("username"), Safe(uname_value)],
            [label("role"), Safe(bold(role_label))],
        ]
        # * The assignment rows keep one fixed position so the card layout does
        # * not shift with role availability. A regular user has no assignment,
        # * a failed read is transient, and a known role without stored metadata
        # * is simply not recorded; the three states get distinct labels.
        if isinstance(r_role_meta, BaseException):
            assignment_key = "checking.profile.unknown"
        elif not role:
            assignment_key = "checking.profile.not_assigned"
        else:
            assignment_key = "checking.profile.not_recorded"
        assignment_fallback = t(assignment_key, locale)
        if role and role != "owner" and role_by_id:
            by_name = await db.users_cache.get_first_name(role_by_id, "")
            assigned_by = Safe(user_ref(role_by_id, by_name or unknown))
        else:
            assigned_by = Safe(assignment_fallback)
        identity_rows.append([label("assigned_by"), assigned_by])
        identity_rows.append(
            [
                label("assigned_at_date"),
                Safe(fmt_date(role_at) if role_at else assignment_fallback),
            ]
        )
        identity_rows.append(
            [
                label("assigned_at_time"),
                Safe(fmt_time(role_at) if role_at else assignment_fallback),
            ]
        )
        activity_rows: list[list[str | TableCell]] = [
            [group_header("checking.profile.activity")],
            [label("active_ban"), Safe(active_part)],
            [label("active_mute"), Safe(active_mute_part)],
            [label("total_bans"), str(ban_total)],
            [
                label("warnings"),
                Safe(
                    t(
                        "checking.profile.table.warnings_detail",
                        locale,
                        active=fed_warn_total,
                        groups=warn_group_count,
                        total=warn_total,
                    )
                ),
            ],
            [label("kicks"), str(kick_total)],
            [label("mutes"), str(mute_total)],
            [label("appeals"), str(appeal_total)],
        ]
        body = table(
            [],
            [*identity_rows, *activity_rows],
            raw_cells=True,
            compact=True,
            striped=True,
            default_valign="middle",
        )
        parts = [panel_title(locale, "checking.profile.title")]
        if identity_note:
            parts.append(paragraph(identity_note))
        parts.append(body)
        if counts_failed:
            parts.append(caveat_footer(locale))
        return "\n".join(parts), check_profile_btn(
            target_id,
            ban_total=ban_total,
            appeal_total=appeal_total,
            fed_warn_total=fed_warn_total,
            kick_total=kick_total,
            mute_total=mute_total,
            locale=locale,
        )


# ────────────────────── Ban and appeal lists ────────────────────── #


class CheckBansMixin:
    """Ban and appeal drill-down builders."""

    @classmethod
    async def bans_list(
        cls, target_id: int, page: int, locale: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Paginated list of every ban with detail buttons per item."""
        return await _ban_list_render(
            target_id,
            page,
            locale,
            db_call=db.bans_db.user_bans,
            count_call=db.bans_db.user_ban_count,
            key_prefix="bans",
            nav_prefix="check_bans",
            active_key="active",
            inactive_key="inactive",
            active_emphasis="mark",
            ts=ban_ts,
            show_reason=True,
        )

    @classmethod
    async def ban_detail(
        cls, target_id: int, ban_id: str, locale: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Show a single ban full detail."""
        try:
            ban = await db.bans_db.get_ban(ban_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            text = t(
                "checking.bans.db_fail",
                locale,
                ban=Safe(code(ban_id)),
            )
            return paragraph(text), back_to_module_btn(
                f"check_bans:{target_id}:0", locale
            )
        if not ban or ban.get("target_user_id") != target_id:
            text = t(
                "checking.bans.not_found",
                locale,
                ban=Safe(code(ban_id)),
            )
            return paragraph(text), back_to_module_btn(
                f"check_bans:{target_id}:0", locale
            )
        text, proof_link = await build_ban_detail(ban, locale=locale)
        return text, detail_btn(
            back_callback=f"check_bans:{target_id}:0",
            proof_link=proof_link,
            appeal_link=ban.get("appeal_link"),
            locale=locale,
        )

    @classmethod
    async def appeals_list(
        cls, target_id: int, page: int, locale: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Paginated list of every ban that ever had an appeal."""
        return await _ban_list_render(
            target_id,
            page,
            locale,
            db_call=db.bans_db.user_appealable_bans,
            count_call=db.bans_db.user_appeal_count,
            key_prefix="appeals_list",
            nav_prefix="check_appeals",
            active_key="pending",
            inactive_key="approved",
            active_emphasis="mark",
            inactive_emphasis="bold",
            ts=appeal_ts,
        )


async def _ban_list_render(
    target_id: int,
    page: int,
    locale: str | None,
    *,
    db_call: Callable[..., Awaitable[list[Any]]],
    count_call: Callable[[int], Awaitable[int]],
    key_prefix: str,
    nav_prefix: str,
    active_key: str,
    inactive_key: str,
    active_emphasis: StatusEmphasis,
    inactive_emphasis: StatusEmphasis = "italic",
    ts: Callable[..., tuple[str, str]],
    show_reason: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    """Render one paginated ban or appeal table with numbered detail buttons."""
    paged = await paged_records(
        target_id,
        page,
        db_call=db_call,
        count_call=count_call,
        log_label=key_prefix,
    )
    total, total_pages, page = paged.total, paged.total_pages, paged.page
    display_name, count_failed = paged.display_name, paged.count_failed
    chunk = paged.records
    heading = panel_title(locale, f"checking.{key_prefix}.title")
    if not chunk:
        if count_failed or paged.fetch_failed:
            return "\n".join(
                (heading, paragraph(t("checking.shared.db_fail", locale)))
            ), check_back_markup(target_id, locale)
        body = t(
            f"checking.{key_prefix}.empty_body",
            locale,
            user=Safe(
                user_ref(
                    target_id,
                    display_name or t("common.action.unknown_user", locale, plain=True),
                )
            ),
        )
        parts = [heading, paragraph(body)]
        return "\n".join(parts), check_back_markup(target_id, locale)
    headers: list[str | TableCell] = [
        table_cell(
            t("checking.table.number", locale, plain=True),
            header=True,
            align="center",
        ),
        table_cell(
            t("checking.table.ban", locale, plain=True), header=True, align="center"
        ),
        table_cell(
            t("checking.table.status", locale, plain=True), header=True, align="center"
        ),
    ]
    if show_reason:
        headers.append(
            table_cell(t("checking.table.reason", locale, plain=True), header=True)
        )
    headers.append(
        table_cell(
            t("checking.table.date", locale, plain=True), header=True, align="center"
        )
    )
    headers.append(
        table_cell(
            t("checking.table.time", locale, plain=True), header=True, align="center"
        )
    )
    items: list[tuple[str, str]] = []
    base_idx = page * PAGE_SIZE
    rows: list[list[str | TableCell]] = []
    for i, ban in enumerate(chunk, start=1):
        row: list[str | TableCell] = [
            table_cell(bold(str(base_idx + i)), align="center", raw=True),
            table_cell(
                code(str(ban.get("ban_id") or "-")),
                align="center",
                raw=True,
            ),
            table_cell(
                status_markup(
                    key_prefix,
                    is_active=bool(ban.get("is_active")),
                    locale=locale,
                    active_key=active_key,
                    inactive_key=inactive_key,
                    active_emphasis=active_emphasis,
                    inactive_emphasis=inactive_emphasis,
                ),
                raw=True,
            ),
        ]
        if show_reason:
            row.append(
                table_cell(
                    reason_markup(ban.get("reason"), locale, BAN_LIST_REASON_LEN),
                    valign="top",
                    raw=True,
                )
            )
        item_date, item_time = ts(ban, locale)
        row.append(table_cell(item_date, align="center"))
        row.append(table_cell(item_time, align="center"))
        rows.append(row)
        items.append(
            (
                str(base_idx + i),
                f"check_ban_item:{target_id}:{ban.get('ban_id', '')}",
            )
        )
    parts = [
        heading,
        table(headers, rows, compact=True, striped=True, default_valign="middle"),
        record_footer(locale, total=total, page=page + 1, total_pages=total_pages),
    ]
    if count_failed or paged.fetch_failed:
        parts.append(caveat_footer(locale))
    return "\n".join(parts), paged_drill_btn(
        items,
        page=page,
        total_pages=total_pages,
        nav_prefix=f"{nav_prefix}:{target_id}",
        back_callback=f"check_main:{target_id}",
        per_row=_BTNS_PER_ROW,
        locale=locale,
    )


# ─────────────────────────── Check views ────────────────────────── #


class Check(CheckProfileMixin, CheckBansMixin, CheckEventsMixin):
    """All view builders for the /check user-profile command."""
