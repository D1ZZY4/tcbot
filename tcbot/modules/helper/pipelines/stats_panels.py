# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Federation stats: overview, staff roster, users, connected chats, bans, search."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast

from pyrogram import Client
from pyrogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper.buttons import (
    stats_back_btn,
    stats_list_nav_btn,
    stats_main_btn,
    stats_search_panel_btn,
    stats_search_results_nav_btn,
    stats_search_row,
)
from tcbot.modules.helper.context import Ctx, chat_id_of
from tcbot.modules.helper.rich.block import blocks
from tcbot.modules.helper.rich.button import is_mentionable_user_id
from tcbot.modules.helper.rich.formats import footer, heading, paragraph
from tcbot.modules.helper.rich.style import truncate
from tcbot.modules.helper.rich.table import TableCell, table, table_cell
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import Safe, bold, code, divider, esc, t, user_ref
from tcbot.utils.logger import get_logger
from tcbot.utils.pagination import clamp_page, paginate
from tcbot.utils.time_and_date import date_or_unknown, monotonic, time_or_unknown
from tcbot.utils.transport import TELEGRAM_LOOKUP_TIMEOUT

if TYPE_CHECKING:
    from collections.abc import Sequence

    from tcbot.database.documents import AdminDoc, BanDoc, RoleRefDoc

log = get_logger(__name__)

# * Five rows keep each table well inside Telegram's rich-message limits
# * (32768 UTF-8 characters, 500 blocks) while staying easy to scan.
_PAGE_SIZE = 5
_SEARCH_LIMIT = 30
# * A ban reason is moderator free text. The list view keeps one short line
# * so a long reason cannot stretch the table past a phone screen; the full
# * text stays in the ban detail card.
_REASON_PREVIEW_LEN = 60
# * A search prompt owns the next typed line only for a short window. The
# * conversation store lives for an hour, so a bare boolean would capture
# * unrelated group text long after the panel was replaced or abandoned.
_SEARCH_INPUT_TTL_S: float = 120.0
_SEARCH_QUERY_MAX = 100
SEARCH_KEY = "stats_search_active"
SEARCH_DEADLINE_KEY = "stats_search_deadline"
RESULTS_KEY = "stats_search_results"
MSG_KEY = "stats_search_msg_id"
CHAT_KEY = "stats_search_chat_id"


# ─────────────────────── Overview and roster ────────────────────── #


class OverviewViews:
    """Federation overview and staff roster builders."""

    @classmethod
    async def main(
        cls, *, viewer_id: int | None = None, locale: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Federation overview card."""
        _reads: list[Any] = [
            db.users_roles.get_owner_id(),
            db.users_roles.admin_count(),
            db.users_roles.role_count("developer"),
            db.users_roles.role_count("moderator"),
            db.bans_db.active_ban_count(),
            db.groups_db.active_group_count(),
            db.users_cache.total_users(),
        ]
        if viewer_id is not None:
            _reads.append(db.users_roles.is_owner(viewer_id))
            _reads.append(db.users_roles.get_effective_role(viewer_id))
        (
            owner_id,
            admin_count,
            developer_count,
            moderator_count,
            ban_count,
            group_count,
            user_count,
            *viewer_reads,
        ) = await asyncio.gather(*_reads, return_exceptions=True)
        throw_if_cancelled(
            (
                owner_id,
                admin_count,
                developer_count,
                moderator_count,
                ban_count,
                group_count,
                user_count,
                *viewer_reads,
            )
        )
        core_results = (
            owner_id,
            admin_count,
            developer_count,
            moderator_count,
            ban_count,
            group_count,
            user_count,
        )
        degraded = any(isinstance(r, BaseException) for r in core_results)
        owner_failed = isinstance(owner_id, BaseException)
        failed = tuple(isinstance(r, BaseException) for r in core_results[1:])
        # * A failed read is not a zero. Keep the failure per field so the
        # * panel can mark only the affected values instead of claiming the
        # * federation has no owner, staff, users, bans, or groups.
        owner_id = 0 if owner_failed else cast("int | None", owner_id)
        admin_count = 0 if failed[0] else cast("int", admin_count)
        developer_count = 0 if failed[1] else cast("int", developer_count)
        moderator_count = 0 if failed[2] else cast("int", moderator_count)
        ban_count = 0 if failed[3] else cast("int", ban_count)
        group_count = 0 if failed[4] else cast("int", group_count)
        user_count = 0 if failed[5] else cast("int", user_count)

        def _label(key: str) -> Safe:
            """Bold a catalog label for the detail tables."""
            return Safe(bold(t(key, locale, plain=True)))

        def _number(value: int, *, unavailable: bool) -> str:
            """Escape the value; only the label is emphasized."""
            return (
                esc(t("stats.main.unavailable", locale, plain=True))
                if unavailable
                else esc(str(value))
            )

        def _section_title(key: str) -> str:
            """Center a bold section title with the existing table cell fields."""
            return table(
                [],
                [
                    [
                        table_cell(
                            bold(t(key, locale, plain=True)),
                            align="center",
                            raw=True,
                        )
                    ]
                ],
                bordered=False,
            )

        show_users = False
        show_staff = False
        if viewer_reads:
            owner_check, role_check = viewer_reads
            throw_if_cancelled((owner_check, role_check))
            if isinstance(role_check, BaseException):
                role_check = None
            show_users = (owner_check is True) or (role_check == "owner")
            # * The drill-down panes list federation-wide records, so they
            # * render for TC Staff only. The callbacks re-check the rank
            # * fresh, so the button is a convenience and not the gate.
            show_staff = show_users or db.users_roles.role_rank(
                role_check
            ) >= db.users_roles.role_rank("moderator")
        if owner_failed:
            owner_line = Safe(t("stats.main.owner_unavailable", locale))
        elif owner_id:
            owner_id_int = cast("int", owner_id)
            try:
                owner_fname, owner_uname = await db.users_cache.get_user_mention_data(
                    owner_id_int
                )
            except Exception as exc:
                log.debug(
                    "stats main: get_user_mention_data failed for owner %d: %s",
                    owner_id_int,
                    exc,
                )
                owner_fname, owner_uname = "", None
            owner_line = Safe(
                user_ref(
                    owner_id_int,
                    owner_fname or t("common.action.unknown_user", locale, plain=True),
                    owner_uname,
                    mention_url=False,
                )
            )
        else:
            owner_line = Safe(t("stats.main.owner_unset", locale))
        title = table(
            [],
            [
                [
                    table_cell(
                        t("stats.main.title", locale, community=cfg.community_name),
                        align="center",
                        raw=True,
                    )
                ]
            ],
            bordered=False,
        )
        owner_table = table(
            [],
            [[t("stats.main.table.owner", locale), owner_line]],
            raw_cells=True,
            compact=True,
            striped=True,
        )
        staff_rows = [
            [
                _label("stats.main.breakdown.admin"),
                _number(admin_count, unavailable=failed[0]),
            ],
            [
                _label("stats.main.breakdown.developer"),
                _number(developer_count, unavailable=failed[1]),
            ],
            [
                _label("stats.main.breakdown.moderator"),
                _number(moderator_count, unavailable=failed[2]),
            ],
        ]
        staff_table = table(
            [],
            staff_rows,
            raw_cells=True,
            compact=True,
            striped=True,
        )
        drill_rows = [
            [
                _label("stats.main.table.users"),
                _number(user_count, unavailable=failed[5]),
            ],
            [
                _label("stats.main.table.bans"),
                _number(ban_count, unavailable=failed[3]),
            ],
            [
                _label("stats.main.table.chats"),
                _number(group_count, unavailable=failed[4]),
            ],
        ]
        drill_table = table(
            [],
            drill_rows,
            raw_cells=True,
            compact=True,
            striped=True,
        )
        parts = [
            title,
            owner_table,
            divider(),
            _section_title("stats.main.table.staff"),
            staff_table,
            divider(),
            _section_title("stats.help.drills.title"),
            drill_table,
        ]
        if degraded:
            # * A real footer block, not a bare line after a divider: the
            # * transport would otherwise add a second rule below the notice.
            parts.append(footer(t("stats.main.degraded", locale, plain=True)))
        text = "\n".join(parts)
        return blocks(text), stats_main_btn(
            show_users=show_users, show_staff=show_staff, locale=locale
        )

    @classmethod
    async def staff_roster(
        cls, locale: str | None = None, *, bot: Client | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Full staff breakdown: Owner, Admins, Developers, Moderators."""
        owner_id, admins, developers, moderators = await asyncio.gather(
            db.users_roles.get_owner_id(),
            db.users_roles.all_admins(),
            db.users_roles.all_by_role("developer"),
            db.users_roles.all_by_role("moderator"),
            return_exceptions=True,
        )
        throw_if_cancelled((owner_id, admins, developers, moderators))
        owner_failed = isinstance(owner_id, BaseException)
        admins_failed = isinstance(admins, BaseException)
        developers_failed = isinstance(developers, BaseException)
        moderators_failed = isinstance(moderators, BaseException)
        degraded = (
            owner_failed or admins_failed or developers_failed or moderators_failed
        )
        if owner_failed:
            owner_id = None
        if admins_failed:
            admins = []
        if developers_failed:
            developers = []
        if moderators_failed:
            moderators = []
        all_user_ids = []
        owner_idx = None
        owner_id_int = 0
        if owner_id:
            owner_id_int = cast("int", owner_id)
            owner_idx = 0
            all_user_ids.append(owner_id_int)
        all_user_ids.extend(a.get("user_id", 0) for a in admins)
        all_user_ids.extend(d.get("user_id", 0) for d in developers)
        all_user_ids.extend(t.get("user_id", 0) for t in moderators)
        mention_data_map = await db.users_cache.get_mention_data_batch(all_user_ids)
        # * Staff without an identity row render as raw numeric IDs.
        # * Resolve those names live (bounded, failures keep the ID) so a
        # * legacy staff row never displays as an ID in the roster.
        absent_ids: set[int] = set()
        live_identity: dict[int, tuple[str, str | None]] = {}
        lookup_failed_ids: set[int] = set()
        if bot is not None:
            # * MTProto users.getUsers returns full User objects even for
            # * accounts the Bot API cannot open. Ask it directly instead of
            # * trusting a cache that can outlive a deleted account.
            get_users = getattr(bot, "get_users", None)
            # * Only ids that can be a user are sent to get_users: one invalid
            # * peer id would fail resolve_peer for the whole batch.
            verify_ids = [uid for uid in all_user_ids if is_mentionable_user_id(uid)]
            if get_users is not None and verify_ids:
                for start in range(0, len(verify_ids), 200):
                    chunk = verify_ids[start : start + 200]
                    try:
                        found = await asyncio.wait_for(
                            get_users(chunk), timeout=TELEGRAM_LOOKUP_TIMEOUT
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        # * A transport failure is not proof that the accounts
                        # * are gone; keep their cached mentions.
                        log.debug("staff roster get_users failed: %s", exc)
                        lookup_failed_ids.update(chunk)
                        continue
                    for user in found or ():
                        uid = int(getattr(user, "id", 0) or 0)
                        fname = getattr(user, "first_name", "") or ""
                        if fname:
                            live_identity[uid] = (
                                fname,
                                getattr(user, "username", None),
                            )
                absent_ids.update(
                    uid
                    for uid in verify_ids
                    if uid not in live_identity and uid not in lookup_failed_ids
                )

        unknown = t("common.action.unknown_user", locale, plain=True)

        def _mention(uid: int, fname: str, uname: str | None) -> str:
            """Build a mention only for an account Telegram can address."""
            if uid in live_identity:
                fname, uname = live_identity[uid]
            label = fname or unknown
            if uid in absent_ids:
                return esc(label)
            # * The roster is normally opened in a private chat, where Telegram
            # * refuses a tg://user button for someone who is not a participant.
            return user_ref(uid, label, uname, mention_url=False)

        owner_count = 1 if owner_idx is not None else 0
        known_staff = (
            (0 if owner_failed else owner_count)
            + (0 if admins_failed else len(admins))
            + (0 if developers_failed else len(developers))
            + (0 if moderators_failed else len(moderators))
        )
        unavailable = t("stats.main.unavailable", locale, plain=True)
        rows: list[list[str | TableCell]] = []

        def _role(
            label: str,
            docs: Sequence[AdminDoc | RoleRefDoc],
            *,
            failed: bool,
        ) -> None:
            """Append one role group and its members, marking a failed read."""
            rows.append([table_cell(bold(label), colspan=2, raw=True)])
            if failed:
                # * A failed read is not an empty role: showing "No staff
                # * assigned" would claim the federation has no staff while
                # * the database is unreachable.
                rows.append(
                    [
                        table_cell(
                            unavailable,
                            colspan=2,
                            align="center",
                        )
                    ]
                )
                return
            if not docs:
                rows.append(
                    [table_cell(t("stats.roster.empty", locale, plain=True), colspan=2)]
                )
                return
            for doc in docs:
                uid = doc.get("user_id", 0)
                fname, uname = mention_data_map[uid]
                rows.append(
                    [
                        table_cell(_mention(uid, fname, uname), raw=True),
                        table_cell(code(str(uid)), align="center", raw=True),
                    ]
                )

        if owner_idx is not None:
            rows.append(
                [
                    table_cell(
                        bold(t("stats.roster.owner", locale, plain=True)),
                        colspan=2,
                        raw=True,
                    )
                ]
            )
            owner_fname, owner_uname = mention_data_map[owner_id_int]
            rows.append(
                [
                    table_cell(
                        _mention(owner_id_int, owner_fname, owner_uname), raw=True
                    ),
                    table_cell(code(str(owner_id_int)), align="center", raw=True),
                ]
            )
        _role(
            t("stats.roster.admins", locale, plain=True),
            admins,
            failed=admins_failed,
        )
        _role(
            t("stats.roster.developers", locale, plain=True),
            developers,
            failed=developers_failed,
        )
        _role(
            t("stats.roster.moderators", locale, plain=True),
            moderators,
            failed=moderators_failed,
        )

        body = table(
            [
                t("stats.table.user", locale, plain=True),
                t("stats.table.id", locale, plain=True),
            ],
            rows,
            compact=True,
            striped=True,
        )
        subtitle = t(
            "stats.roster.subtitle_partial" if degraded else "stats.roster.subtitle",
            locale,
            community=cfg.community_name,
            n=known_staff,
        )
        parts = [
            heading(t("stats.roster.title", locale, plain=True), 2),
            paragraph(subtitle),
            body,
        ]
        if degraded:
            parts.append(paragraph(t("stats.main.degraded", locale)))
        parts.append(
            footer(
                t(
                    "stats.roster.footer",
                    locale,
                    owner=unavailable if owner_failed else owner_count,
                    admins=unavailable if admins_failed else len(admins),
                    developers=unavailable if developers_failed else len(developers),
                    moderators=unavailable if moderators_failed else len(moderators),
                    plain=True,
                )
            )
        )
        return "\n".join(parts), stats_back_btn(locale)


# ────────────────────────── Member lists ────────────────────────── #


class PeopleViews:
    """Paginated user table; every row carries the full cached profile."""

    @classmethod
    async def users_list(
        cls, page: int, locale: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Paginated table of every cached user, with details in each row."""
        try:
            total = await db.users_cache.total_users()
            total_pages, page = clamp_page(total, page, _PAGE_SIZE)
            chunk = await db.users_cache.all_users_page(
                skip=page * _PAGE_SIZE, limit=_PAGE_SIZE
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("stats users_list read failed: %s", exc)
            return t("stats.error.db_fail", locale), stats_back_btn(locale)
        if total == 0:
            return "\n".join(
                (
                    heading(t("stats.users.title", locale, plain=True), 2),
                    paragraph(t("stats.users.empty_body", locale)),
                )
            ), stats_back_btn(locale)
        unknown = t("common.action.unknown_user", locale, plain=True)
        rows: list[list[str | TableCell]] = []
        for u in chunk:
            uid = u.get("user_id", 0)
            stored_name = u.get("first_name") or ""
            fname = (
                unknown
                if db.users_cache.is_placeholder_name(stored_name)
                else stored_name
            )
            uname = u.get("username")
            last_seen = (
                f"{date_or_unknown(u.get('last_seen_at'), locale)} "
                f"{time_or_unknown(u.get('last_seen_at'), locale)}"
            )
            rows.append(
                [
                    table_cell(
                        user_ref(uid, fname, uname, mention_url=False), raw=True
                    ),
                    table_cell(code(str(uid)), align="center", raw=True),
                    table_cell(uname or "-"),
                    table_cell(last_seen, align="right"),
                ]
            )
        body = table(
            [
                t("stats.table.user", locale, plain=True),
                t("stats.table.id", locale, plain=True),
                t("stats.table.username", locale, plain=True),
                t("stats.table.last_seen", locale, plain=True),
            ],
            rows,
            compact=True,
            striped=True,
        )
        text = "\n".join(
            (
                heading(t("stats.users.title", locale, plain=True), 2),
                body,
                footer(
                    t(
                        "stats.users.footer",
                        locale,
                        n=total,
                        page=page + 1,
                        pages=total_pages,
                        plain=True,
                    )
                ),
            )
        )
        return text, stats_list_nav_btn(page, total_pages, "stats_users", locale=locale)


# ─────────────────────────── Group lists ────────────────────────── #


class ChatViews:
    """Paginated connected-group table; each row carries the group details."""

    @classmethod
    async def chats_list(
        cls, page: int, locale: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Paginated table of every active connected group."""
        try:
            groups = await db.groups_db.active_groups()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("stats chats_list read failed: %s", exc)
            return t("stats.error.db_fail", locale), stats_back_btn(locale)
        chunk, total_pages, page = paginate(groups, page, _PAGE_SIZE)
        if not groups:
            return "\n".join(
                (
                    heading(t("stats.button.chats", locale, plain=True), 2),
                    paragraph(t("stats.chats.empty_body", locale)),
                )
            ), stats_back_btn(locale)
        header = t(
            "stats.chats.header",
            locale,
            n=len(groups),
            page=page + 1,
            pages=total_pages,
        )
        mention_map = await db.users_cache.get_mention_data_batch(
            [grp.get("added_by", 0) for grp in chunk]
        )
        rows: list[list[str | TableCell]] = []
        unknown = t("common.action.unknown_user", locale, plain=True)
        for grp in chunk:
            chat_id = grp.get("chat_id", 0)
            title = grp.get("title") or t(
                "common.action.unknown_title", locale, plain=True
            )
            added_by = grp.get("added_by", 0)
            fname, uname = mention_map.get(added_by, ("", None))
            added_at = (
                f"{date_or_unknown(grp.get('added_date'), locale)} "
                f"{time_or_unknown(grp.get('added_date'), locale)}"
            )
            rows.append(
                [
                    table_cell(title),
                    table_cell(code(str(chat_id)), raw=True),
                    table_cell(
                        user_ref(added_by, fname or unknown, uname, mention_url=False),
                        raw=True,
                    ),
                    table_cell(added_at),
                ]
            )
        text = (
            f"{paragraph(header)}\n"
            f"{table([t('stats.table.group', locale, plain=True), t('stats.table.id', locale, plain=True), t('stats.table.connected_by', locale, plain=True), t('stats.table.date', locale, plain=True)], rows, compact=True, striped=True)}"
        )
        return blocks(text), stats_list_nav_btn(
            page, total_pages, "stats_chats", locale=locale
        )


# ──────────────────────────── Ban lists ─────────────────────────── #


class BanViews:
    """Paginated active-ban table; each row carries the ban details."""

    @classmethod
    async def bans_list(
        cls, page: int, locale: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Paginated table of every active federation ban."""
        try:
            total = await db.bans_db.active_ban_count()
            total_pages, page = clamp_page(total, page, _PAGE_SIZE)
            chunk = await db.bans_db.active_bans_page(page * _PAGE_SIZE, _PAGE_SIZE)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("stats bans_list read failed: %s", exc)
            return t("stats.error.db_fail", locale), stats_back_btn(locale)
        if total == 0:
            return "\n".join(
                (
                    heading(t("stats.bans_view.title", locale, plain=True), 2),
                    paragraph(t("stats.bans_view.empty_body", locale)),
                )
            ), stats_back_btn(locale)
        uids = [b.get("target_user_id", 0) for b in chunk]
        mention_map = await db.users_cache.get_mention_data_batch(uids) if uids else {}
        rows: list[list[str | TableCell]] = []
        unknown = t("common.action.unknown_user", locale, plain=True)
        for ban in chunk:
            uid = ban.get("target_user_id", 0)
            fname, uname = mention_map.get(uid, ("", None))
            name = fname or unknown
            reason = truncate(ban.get("reason") or "-", _REASON_PREVIEW_LEN)
            banned_at = (
                f"{date_or_unknown(ban.get('timestamp'), locale)} "
                f"{time_or_unknown(ban.get('timestamp'), locale)}"
            )
            rows.append(
                [
                    table_cell(user_ref(uid, name, uname, mention_url=False), raw=True),
                    table_cell(code(str(uid)), align="center", raw=True),
                    table_cell(
                        code(str(ban.get("ban_id") or "-")),
                        align="center",
                        raw=True,
                    ),
                    table_cell(reason),
                    table_cell(banned_at, align="right"),
                ]
            )
        body = table(
            [
                t("stats.table.user", locale, plain=True),
                t("stats.table.id", locale, plain=True),
                t("stats.table.ban", locale, plain=True),
                t("stats.table.reason", locale, plain=True),
                t("stats.table.date", locale, plain=True),
            ],
            rows,
            compact=True,
            striped=True,
        )
        text = "\n".join(
            (
                heading(t("stats.bans_view.title", locale, plain=True), 2),
                body,
                footer(
                    t(
                        "stats.bans_view.footer",
                        locale,
                        n=total,
                        page=page + 1,
                        pages=total_pages,
                        plain=True,
                    )
                ),
            )
        )
        return text, stats_list_nav_btn(
            page,
            total_pages,
            "stats_bans",
            extra_row=stats_search_row(locale),
            locale=locale,
        )


# ───────────────────────────── Search ───────────────────────────── #


class SearchViews:
    """Search prompt lifecycle and result rendering for active bans."""

    @staticmethod
    def _search_panel_btn(locale: str | None = None) -> InlineKeyboardMarkup:
        """Search panel keyboard."""
        return stats_search_panel_btn(locale)

    @classmethod
    def open_search(
        cls,
        ctx: Ctx,
        q: CallbackQuery,
        locale: str | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Open the search prompt; remember chat/message for input edits."""
        text = t("stats.search.title", locale)
        msg = q.message
        if not isinstance(msg, Message):
            return blocks(text), cls._search_panel_btn(locale)
        ud = cast("dict[str, object]", ctx.user_data)
        ud[SEARCH_KEY] = True
        ud[SEARCH_DEADLINE_KEY] = monotonic() + _SEARCH_INPUT_TTL_S
        ud[MSG_KEY] = msg.id
        ud[CHAT_KEY] = chat_id_of(msg.chat)
        return blocks(text), cls._search_panel_btn(locale)

    @staticmethod
    def clear_search(ctx: Ctx) -> None:
        """Forget any in-flight search context."""
        ud = cast("dict[str, object]", ctx.user_data)
        for key in (
            SEARCH_KEY,
            SEARCH_DEADLINE_KEY,
            RESULTS_KEY,
            MSG_KEY,
            CHAT_KEY,
            "stats_last_query",
        ):
            ud.pop(key, None)

    @classmethod
    async def search_run(cls, query: str) -> list[BanDoc]:
        """Resolve a search query against active bans (ID or name match)."""
        q = query.strip()
        if q.isdigit():
            ban = await db.bans_db.get_active_ban(int(q))
            return [ban] if ban else []
        matches = await db.users_cache.search_by_name(q, limit=_SEARCH_LIMIT)
        if not matches:
            return []
        uids = [u.get("user_id", 0) for u in matches if u.get("user_id")]
        return await db.bans_db.active_bans_for_users(uids)

    @classmethod
    async def search_results(
        cls,
        query: str,
        results: list[BanDoc],
        locale: str | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Render search results as a table: empty state or full hits."""
        if not results:
            return "\n".join(
                (
                    heading(t("stats.search.results_title", locale, plain=True), 2),
                    paragraph(t("stats.search.empty_body", locale, query=query)),
                )
            ), stats_search_results_nav_btn(locale)
        uids = [b.get("target_user_id", 0) for b in results]
        mention_map = await db.users_cache.get_mention_data_batch(uids)
        rows: list[list[str | TableCell]] = []
        unknown = t("common.action.unknown_user", locale, plain=True)
        for ban in results:
            uid = ban.get("target_user_id", 0)
            fname, uname = mention_map.get(uid, ("", None))
            name = fname or unknown
            rows.append(
                [
                    table_cell(user_ref(uid, name, uname, mention_url=False), raw=True),
                    table_cell(code(str(uid)), align="center", raw=True),
                    table_cell(
                        code(str(ban.get("ban_id") or "-")),
                        align="center",
                        raw=True,
                    ),
                    table_cell(truncate(ban.get("reason") or "-", _REASON_PREVIEW_LEN)),
                ]
            )
        body = table(
            [
                t("stats.table.user", locale, plain=True),
                t("stats.table.id", locale, plain=True),
                t("stats.table.ban", locale, plain=True),
                t("stats.table.reason", locale, plain=True),
            ],
            rows,
            compact=True,
            striped=True,
        )
        text = "\n".join(
            (
                heading(t("stats.search.results_title", locale, plain=True), 2),
                paragraph(
                    t("stats.search.summary", locale, query=query, n=len(results))
                ),
                body,
            )
        )
        return text, stats_search_results_nav_btn(locale)


class Stats(OverviewViews, PeopleViews, ChatViews, BanViews, SearchViews):
    """All view builders for /tcstats."""
