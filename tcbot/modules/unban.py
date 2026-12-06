# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Federation unban command entry point: validates permissions and delegates to unban_executor."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast

from tcbot import database as db
from tcbot.modules.helper import decorators, extraction, guards, identity, targets
from tcbot.modules.helper.context import Ctx, chat_id_of
from tcbot.modules.helper.guards import resolve_and_check
from tcbot.modules.helper.handlers import MessageHandler
from tcbot.modules.helper.locale import locale_for_update
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.pipelines.unban_executor import execute_unban
from tcbot.modules.helper.rich.reply_msg import reply_rich
from tcbot.modules.helper.scope import retire_moderation_flows
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger
from tcbot.utils.prefixes import build_prefixed_filters, parse_cmd_args

if TYPE_CHECKING:
    from tcbot.database.documents import BanDoc

log = get_logger(__name__)


# ────────────────────── Module & Help Message ───────────────────── #

__module_name__ = "Unban"


def get_help(locale: str | None = None) -> replies.HelpEntry:
    """Build this module's help entry in the given locale."""
    return replies.module_help(
        locale,
        name=__module_name__,
        overview=t("unbanning.help.overview", locale),
        commands=t("unbanning.help.commands.body", locale),
        who=replies.perm_dev_above(locale, plain=False),
        where=replies.context_bot_or_group(locale),
        what=t("unbanning.help.what.body", locale),
        examples=t("unbanning.help.examples.body", locale),
    )


__help__: replies.HelpEntry = get_help()


# ──────────────────── Command Unban </tcunban> ──────────────────── #


@decorators.ratelimiter(decorators.THROTTLE_MODERATION)
@decorators.mod_only
@decorators.log_execution
async def cmd_unban(ctx: Ctx) -> None:
    """Lift the federation ban on a target user after identity and refusal checks.

    Speculatively pre-fetches the active ban record in parallel with identity
    classification so that ``execute_unban`` skips a redundant DB round-trip when
    the refusal check passes.
    """
    locale = await locale_for_update(ctx)
    msg = ctx.effective_message
    admin = ctx.effective_user
    if msg is None or admin is None or msg.chat is None:
        return
    if not await retire_moderation_flows(ctx):
        await reply_rich(
            msg,
            t("banning.state.reentry", locale, plain=True),
            log_label="cmd_unban re-entry",
        )
        return
    if not await targets.require_moderation_supergroup(
        msg, locale, log_prefix="cmd_unban"
    ):
        return
    if not await guards.require_federation_origin(
        msg,
        chat_id=chat_id_of(msg.chat),
        chat_type=msg.chat.type,
        locale=locale,
        allow_private=True,
        log_label="cmd_unban origin",
    ):
        return
    args = parse_cmd_args(msg.text)
    target_id, target_fname = await extraction.extract_target(ctx, args, ctx.bot)
    if not target_id:
        await reply_rich(
            msg,
            replies.err_cannot_resolve(locale, plain=True),
            log_label="unban no-target",
        )
        return
    # * Unban executes once with no confirmation prompt, so a typed token
    # * that did not verify must refuse instead of lifting the quoted ban.
    if extraction.first_arg_looks_like_target(
        args
    ) and await targets.refuse_unverified_explicit_token(
        msg, args[0], target_id, locale=locale, action="unban"
    ):
        return

    # * Classify, pre-fetch the active ban record, and run the
    # * executor-vs-target rank check in parallel. All three depend only on
    # * already-resolved IDs so there is no need to wait for them sequentially.
    # * return_exceptions=True prevents a DB failure from aborting the others.
    # * The rank check (min_role="developer") prevents a low-rank mod from
    # * unbanning an Owner or Admin -- unbanning a higher-ranked target would
    # * silently invert the role-vs-state invariant because unban also clears
    # * all active bans for the user, which is irreversible.
    ident, pre_ban, role_result = await asyncio.gather(
        identity.classify(ctx.bot, admin.id, target_id, target_fname or str(target_id)),
        db.bans_db.get_active_ban(target_id),
        resolve_and_check(msg, admin.id, target_id, min_role="developer"),
        return_exceptions=True,
    )
    throw_if_cancelled((ident, pre_ban, role_result))
    if isinstance(ident, BaseException):
        # * gather(return_exceptions=True) captured this as a value, so there
        # * is no active exception for log.exception to report.
        log.error("identity.classify failed in cmd_unban: %s", ident, exc_info=ident)
        await reply_rich(
            msg,
            replies.err_role_verify(locale, plain=True),
            log_label="unban classify-fail",
        )
        return
    if isinstance(pre_ban, BaseException):
        log.error(
            "get_active_ban speculative pre-fetch failed for user=%d: %s",
            target_id,
            pre_ban,
            exc_info=pre_ban,
        )
        pre_ban = None
    if isinstance(role_result, BaseException):
        log.error(
            "resolve_and_check failed in cmd_unban: %s",
            role_result,
            exc_info=role_result,
        )
        await reply_rich(
            msg,
            replies.err_role_verify(locale, plain=True),
            log_label="unban rank-check-fail",
        )
        return
    if role_result == (None, None):
        # * resolve_and_check already replied and rejected (insufficient rank
        # * or target outranks executor); end the handler.
        return

    staff_roles = db.users_roles.STAFF_ROLES
    refusal = identity.refuse_message("unban", ident, locale)
    # * Hard identity refusals (self, bot, telegram, anon_admin, owner)
    # * always block, regardless of federation role.
    if refusal is not None and ident.kind not in staff_roles:
        await reply_rich(msg, refusal, log_label="unban refusal")
        return

    # * Federation staff-ness comes from the fail-closed role read
    # * (resolve_and_check), not from identity.classify. Keying the staff
    # * branch off the classification kind would skip the
    # * demote-before-unban cleanup below.
    target_role = role_result[1] if isinstance(role_result, tuple) else None
    is_staff_target = target_role in staff_roles or (
        refusal is not None and ident.kind in staff_roles
    )

    if is_staff_target:
        # * Staff targets are never federation-bannable, so "nothing to undo"
        # * is normally the right reply. Exception: the target was re-promoted
        # * while banned (race or manual grant); then the active ban blocks
        # * cleanup and greeting-time demote never runs (a banned-everywhere
        # * user cannot rejoin to trigger it). Fall through to execute_unban,
        # * which reads the live role at the mutation point and demotes only
        # * after the executor-versus-target rank gate. The speculative
        # * pre-fetch above may have failed, so re-read; a failed re-read
        # * keeps the refusal rather than continuing with no proven ban.
        # * Reconstruct a refusal when classify degraded (refusal is None) so
        # * the "nothing to undo" reply below stays a real message. The
        # * classification and the role read are two separate fresh reads,
        # * so they can disagree when the target is promoted between them.
        if refusal is None and target_role in staff_roles:
            refusal = identity.refuse_role(
                "unban",
                target_role,
                target_id,
                target_fname or str(target_id),
                locale,
            )
        ban_record = pre_ban
        if ban_record is None:
            try:
                ban_record = await db.bans_db.get_active_ban(target_id)
            except Exception:
                log.exception(
                    "unban staff re-read failed for target=%d; keeping refusal",
                    target_id,
                )
                ban_record = None
        if ban_record is None:
            # * A role-less target has no refusal line. Send the shared no-record
            # * notice instead of an empty payload, which the rich transport drops.
            notice = refusal or t(
                "unbanning.note.no_record",
                locale,
                user=Safe(identity.display_ref(target_id, target_fname, locale=locale)),
            )
            await reply_rich(msg, notice, log_label="unban refusal")
            return
    try:
        await execute_unban(
            ctx,
            target_id,
            target_fname or str(target_id),
            pre_ban=cast("BanDoc | None", pre_ban),
        )
    except Exception:
        # * Fail closed with a retry reply instead of crashing out silently:
        # * the re-fetch inside execute_unban is unguarded when the
        # * speculative pre-fetch above failed, so an outage would
        # * otherwise end with no operator feedback.
        log.exception("execute_unban failed for target=%s", target_id)
        await reply_rich(
            msg,
            replies.err_db_retry(locale, plain=True),
            log_label="unban DB-fail",
        )


# ──────────────────────────── Handlers ──────────────────────────── #

_UNBAN_CMDS = build_prefixed_filters("tcunban") | build_prefixed_filters("tcunb")

__handlers__ = [MessageHandler(_UNBAN_CMDS, cmd_unban)]
