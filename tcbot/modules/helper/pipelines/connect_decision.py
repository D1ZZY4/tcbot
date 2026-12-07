# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Owner-only Connect and Cancel decision for the group join prompt."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING

from pyrogram import Client
from pyrogram.enums import ChatMemberStatus
from pyrogram.types import ChatMember, InlineKeyboardMarkup

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper.context import Ctx, chat_id_of, display_name
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.logs.groups import group_connection_rejected_log
from tcbot.modules.helper.pipelines.connect_common import welcome_permission_note
from tcbot.modules.helper.pipelines.connect_verify import handle_verify_step
from tcbot.modules.helper.rich.edit_msg import (
    answer_ack,
    answer_alert,
    cb_error_edit,
    safe_edit_cb,
    send_log,
)
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import t
from tcbot.utils.logger import get_logger
from tcbot.utils.transport import TELEGRAM_LOOKUP_TIMEOUT

log = get_logger(__name__)


class ConnectionDecisionMixin:
    """Connect / Cancel button step for the join prompt."""

    join_callback: str
    cancel_callback: str
    verify_callback: str

    if TYPE_CHECKING:

        async def complete_join(
            self,
            chat_id: int,
            chat_title: str,
            owner_id: int,
            owner_fname: str,
            bot: Client,
        ) -> bool:
            """Replay decisions into the new group."""
            ...

        def check_perms(self, member: ChatMember) -> bool:
            """Check the bot's required admin rights."""
            ...

        def verify_prompt(self, step: int, locale: str | None = None) -> str:
            """One verification page."""
            ...

        def verify_keyboard(
            self, step: int, locale: str | None = None
        ) -> InlineKeyboardMarkup:
            """Keyboard of one verification page."""
            ...

        def already_connected_message(self, locale: str | None = None) -> str:
            """Notice for an already connected group."""
            ...

        def connected_blind_message(
            self, locale: str | None = None, *, title: str = "", chat_id: int = 0
        ) -> str:
            """Warning for an incomplete replay."""
            ...

        def connected_message(
            self, locale: str | None = None, *, title: str = "", chat_id: int = 0
        ) -> str:
            """Success notice."""
            ...

        def connecting_message(self, locale: str | None = None) -> str:
            """Progress notice."""
            ...

        def declined_message(self, locale: str | None = None) -> str:
            """Notice after a Cancel tap."""
            ...

        def perms_required_message(self, locale: str | None = None) -> str:
            """Notice when admin rights are missing."""
            ...

    async def on_verify_step(self, ctx: Ctx) -> None:
        """Advance the About verification pages shown before connecting."""
        await handle_verify_step(self, ctx)

    async def on_join_decision(self, ctx: Ctx) -> None:
        """Handle Connect / Cancel button callbacks on the join prompt."""
        q = ctx.callback_query
        chat = ctx.effective_chat
        user = ctx.effective_user
        if q is None:
            return
        if chat is None or user is None:
            await answer_ack(q)
            return
        if cfg.is_primary_group(chat_id_of(chat)) or cfg.is_infrastructure_chat(
            chat_id_of(chat)
        ):
            await answer_ack(q)
            return
        locale = await locale_for_update(ctx)
        try:
            membership = await asyncio.wait_for(
                ctx.bot.get_chat_member(chat_id_of(chat), user.id),
                timeout=TELEGRAM_LOOKUP_TIMEOUT,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("Join decision role check failed: %s", exc)
            await answer_alert(
                q, t("connecting.state.role_check_failed", locale, plain=True)
            )
            return
        # * The prompt is one shared message, so a refusal must not remove
        # * its keyboard: any member could otherwise destroy the owner's
        # * only Connect button. An alert keeps the prompt live.
        if membership.status != ChatMemberStatus.OWNER:
            await answer_alert(q, t("connecting.state.owner_only", locale, plain=True))
            return
        await answer_ack(q)
        action = q.data
        if action == self.join_callback:
            try:
                bot_member = await asyncio.wait_for(
                    ctx.bot.get_chat_member(
                        chat_id_of(chat), (await ctx.bot_identity()).id
                    ),
                    timeout=TELEGRAM_LOOKUP_TIMEOUT,
                )
            except Exception as exc:
                log.debug("Join decision permission check failed: %s", exc)
                await cb_error_edit(
                    q,
                    t("connecting.state.bot_perms_verify", locale, plain=True),
                    log_label="Join decision perms-verify",
                )
                return
            if not self.check_perms(bot_member):
                prompt_msg_id = q.message.id if q.message else 0
                try:
                    await db.groups_db.add_pending(
                        chat_id_of(chat), chat.title or "", user.id, prompt_msg_id
                    )
                except Exception:
                    log.exception("add_pending failed for chat %d", chat_id_of(chat))
                    await cb_error_edit(
                        q,
                        t("connecting.state.complete_join", locale, plain=True),
                        log_label="Join decision db-error",
                    )
                    return
                await cb_error_edit(
                    q,
                    self.perms_required_message(locale),
                    log_label="Join decision perms-required",
                )
                return
            try:
                already_connected = await db.groups_db.is_connected(
                    chat_id_of(chat), fresh=True
                )
            except Exception:
                log.exception("is_connected failed for chat %d", chat_id_of(chat))
                with contextlib.suppress(Exception):
                    await safe_edit_cb(
                        q,
                        t("connecting.state.complete_join", locale, plain=True),
                        reply_markup=None,
                    )
                return
            if already_connected:
                await cb_error_edit(
                    q,
                    self.already_connected_message(locale),
                    log_label="Join decision already-connected",
                )
                return
            with contextlib.suppress(Exception):
                await safe_edit_cb(
                    q, self.connecting_message(locale), reply_markup=None
                )
            try:
                blind = await self.complete_join(
                    chat_id_of(chat),
                    chat.title or "",
                    user.id,
                    display_name(user),
                    ctx.bot,
                )
            except Exception:
                log.exception("complete_join failed for chat %d", chat_id_of(chat))
                with contextlib.suppress(Exception):
                    await safe_edit_cb(
                        q,
                        t("connecting.state.complete_join", locale, plain=True),
                        reply_markup=None,
                    )
                return
            welcome_note = await welcome_permission_note(
                ctx.bot, chat_id_of(chat), locale
            )
            with contextlib.suppress(Exception):
                await safe_edit_cb(
                    q,
                    (
                        self.connected_blind_message(
                            locale, title=chat.title or "", chat_id=chat_id_of(chat)
                        )
                        if blind
                        else self.connected_message(
                            locale, title=chat.title or "", chat_id=chat_id_of(chat)
                        )
                    )
                    + welcome_note,
                    reply_markup=None,
                )
        elif action == self.cancel_callback:
            # * The callback data is a static literal, so a keyboard that
            # survived a failed edit (or a duplicate tap) can arrive after the
            # group was already connected. Leaving then would drop a live
            # federation group while its database row stays active. Require a
            # still-pending request and a disconnected group before acting.
            # * The pending row and the connected state are independent
            # * reads of the same chat; fetch them together.
            pending_r, connected_r = await asyncio.gather(
                db.groups_db.get_pending(chat_id_of(chat)),
                db.groups_db.is_connected(chat_id_of(chat), fresh=True),
                return_exceptions=True,
            )
            throw_if_cancelled((pending_r, connected_r))
            guard_failure = next(
                (
                    result
                    for result in (pending_r, connected_r)
                    if isinstance(result, BaseException)
                ),
                None,
            )
            if guard_failure is not None:
                log.error(
                    "cancel guard lookup failed for chat %d: %s",
                    chat_id_of(chat),
                    guard_failure,
                    exc_info=guard_failure,
                )
                return
            pending, still_connected = pending_r, connected_r
            if pending is None or still_connected:
                log.info(
                    "Ignoring stale connect cancel for chat=%d (pending=%s, connected=%s)",
                    chat_id_of(chat),
                    pending is not None,
                    still_connected,
                )
                return
            try:
                await db.groups_db.remove_pending(chat_id_of(chat))
            except Exception:
                log.exception(
                    "remove_pending failed for chat %d on cancel", chat_id_of(chat)
                )
            cancel_results = await asyncio.gather(
                safe_edit_cb(q, self.declined_message(locale), reply_markup=None),
                send_log(
                    ctx.bot,
                    group_connection_rejected_log(
                        chat_id_of(chat),
                        chat.title or "Unknown",
                        user.id,
                        display_name(user),
                    ),
                ),
                ctx.bot.leave_chat(chat_id_of(chat)),
                return_exceptions=True,
            )
            throw_if_cancelled(cancel_results)
            for label, result in zip(
                ("card edit", "rejection log", "leave"), cancel_results, strict=True
            ):
                if isinstance(result, BaseException):
                    log.warning(
                        "Join cancellation (%s) failed for chat=%d: %s",
                        label,
                        chat_id_of(chat),
                        result,
                    )
