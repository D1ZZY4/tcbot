# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Stats overview and staff roster surfaces."""

from __future__ import annotations

import asyncio
from typing import Any, cast

from pyrogram import Client
from pyrogram.types import InlineKeyboardMarkup

from tcbot import database as db
from tcbot.modules.helper.buttons import stats_back_close_btn, stats_main_btn
from tcbot.modules.helper.menus.stats.common import ROSTER_ROLE_CAP, title
from tcbot.modules.helper.rich.button import (
    is_mentionable_user_id,
)
from tcbot.modules.helper.rich.button import (
    mention_button as user_ref,
)
from tcbot.modules.helper.rich.formats import (
    centered_text,
    code,
    divider,
    footer,
    page_title,
)
from tcbot.modules.helper.rich.style import bold
from tcbot.modules.helper.rich.table import TableCell, table, table_cell
from tcbot.utils.dispatch import gather_bounded, throw_if_cancelled
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger
from tcbot.utils.text import esc, truncate
from tcbot.utils.transport import TELEGRAM_LOOKUP_TIMEOUT

log = get_logger(__name__)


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
        ) = await gather_bounded(_reads)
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

        show_users = False
        show_staff = False
        if viewer_reads:
            owner_check, role_check = viewer_reads
            throw_if_cancelled((owner_check, role_check))
            if isinstance(owner_check, BaseException) or isinstance(
                role_check, BaseException
            ):
                # * A failed rank read is not "no rank": without this the
                # * drill-down buttons would vanish exactly like a non-staff
                # * viewer's, with no hint that the read failed.
                degraded = True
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
                    username=owner_uname,
                    mention_url=False,
                )
            )
        else:
            owner_line = Safe(t("stats.main.owner_unset", locale))
        heading = title(locale, "stats.main.title")
        owner_table = table(
            [],
            [[_label("stats.main.table.owner"), owner_line]],
            raw_cells=True,
            compact=True,
            striped=True,
            default_valign="middle",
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
            default_valign="middle",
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
            default_valign="middle",
        )
        parts = [
            heading,
            owner_table,
            divider(),
            page_title(t("stats.main.table.staff", locale, plain=True)),
            staff_table,
            divider(),
            page_title(t("stats.main.details_title", locale, plain=True)),
            drill_table,
        ]
        if degraded:
            # * A real footer block, not a bare line after a divider: the
            # * transport would otherwise add a second rule below the notice.
            parts.append(footer(t("stats.main.degraded", locale, plain=True)))
        text = "\n".join(parts)
        return text, stats_main_btn(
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
        all_user_ids: list[int] = []
        owner_id_int = 0
        if owner_id:
            owner_id_int = cast("int", owner_id)
            all_user_ids.append(owner_id_int)
        all_user_ids.extend(doc.get("user_id", 0) for doc in admins)
        all_user_ids.extend(doc.get("user_id", 0) for doc in developers)
        all_user_ids.extend(doc.get("user_id", 0) for doc in moderators)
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
            # * A stored first name is unbounded text; truncating the label
            # * keeps the capped roster inside the rich-message limit even
            # * for escape-heavy names.
            label = truncate(fname or unknown, 32)
            if uid in absent_ids:
                return esc(label)
            # * The roster is normally opened in a private chat, where Telegram
            # * refuses a tg://user button for someone who is not a participant.
            return user_ref(uid, label, username=uname, mention_url=False)

        owner_ids = [owner_id_int] if owner_id else []
        admin_ids = [doc.get("user_id", 0) for doc in admins]
        developer_ids = [doc.get("user_id", 0) for doc in developers]
        moderator_ids = [doc.get("user_id", 0) for doc in moderators]
        unavailable = t("stats.main.unavailable", locale, plain=True)

        def _sort_key(uid: int) -> tuple[str, int]:
            fname = mention_data_map.get(uid, ("", None))[0] or ""
            return (fname.casefold(), uid)

        def _member_row(uid: int) -> list[str | TableCell]:
            fname, uname = mention_data_map[uid]
            return [
                table_cell(_mention(uid, fname, uname), raw=True),
                table_cell(code(str(uid)), align="center", raw=True),
            ]

        def _role_table(label: str, ids: list[int], *, failed: bool) -> str:
            caption = label if failed else f"{label} ({len(ids)})"
            rows: list[list[str | TableCell]] = [
                [
                    table_cell(
                        bold(caption),
                        header=True,
                        colspan=2,
                        align="center",
                        raw=True,
                    )
                ]
            ]
            if failed:
                # * A failed read is not an empty role: showing "No staff
                # * assigned" would claim the federation has no staff while
                # * the database is unreachable.
                rows.append([table_cell(unavailable, colspan=2, align="center")])
            elif not ids:
                rows.append(
                    [
                        table_cell(
                            t("stats.roster.empty", locale, plain=True),
                            colspan=2,
                            align="center",
                        )
                    ]
                )
            else:
                ordered_ids = sorted(ids, key=_sort_key)
                rows.extend(_member_row(uid) for uid in ordered_ids[:ROSTER_ROLE_CAP])
                if len(ordered_ids) > ROSTER_ROLE_CAP:
                    rows.append(
                        [
                            table_cell(
                                t(
                                    "stats.roster.more",
                                    locale,
                                    n=len(ordered_ids) - ROSTER_ROLE_CAP,
                                    plain=True,
                                ),
                                colspan=2,
                                align="center",
                            )
                        ]
                    )
            return table([], rows, compact=True, striped=True, default_valign="middle")

        subtitle = t(
            "stats.roster.subtitle_partial" if degraded else "stats.roster.subtitle",
            locale,
            n=len(owner_ids) + len(admin_ids) + len(developer_ids) + len(moderator_ids),
        )
        parts = [
            title(locale, "stats.roster.title"),
            # * The subtitle is rich-mode catalog output (already escaped);
            # * escaping it again would render a future "&" as "&amp;".
            centered_text(subtitle, raw=True),
            _role_table(
                t("stats.roster.owner", locale, plain=True),
                owner_ids,
                failed=owner_failed,
            ),
            divider(),
            _role_table(
                t("stats.roster.admins", locale, plain=True),
                admin_ids,
                failed=admins_failed,
            ),
            divider(),
            _role_table(
                t("stats.roster.developers", locale, plain=True),
                developer_ids,
                failed=developers_failed,
            ),
            divider(),
            _role_table(
                t("stats.roster.moderators", locale, plain=True),
                moderator_ids,
                failed=moderators_failed,
            ),
        ]
        if degraded:
            parts.append(footer(t("stats.main.degraded", locale, plain=True)))
        return "\n".join(parts), stats_back_close_btn(locale)
