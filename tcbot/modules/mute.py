# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Group mute and unmute command handlers: validates permissions and delegates to the mute pipeline."""

from __future__ import annotations

from tcbot.modules.helper import decorators, extraction, identity, targets
from tcbot.modules.helper.context import Ctx, chat_id_of, display_name
from tcbot.modules.helper.handlers import (
    ConversationHandler,
    MessageHandler,
)
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.pipelines.mod_action_steps import (
    WAITING_PROOF,
    WAITING_REASON,
    is_reason_too_long,
    parse_inline_reason,
    reason_too_long_text,
)
from tcbot.modules.helper.pipelines.mute_conversation import (
    mute_conversation,
    proof,
    reason,
)
from tcbot.modules.helper.pipelines.mute_executor import execute_unmute
from tcbot.modules.helper.rich.formats import code
from tcbot.modules.helper.rich.reply_msg import reply_rich, reply_rich_result
from tcbot.modules.helper.rich.style import esc
from tcbot.modules.helper.scope import flow_scope, retire_moderation_flows
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger
from tcbot.utils.prefixes import build_prefixed_filters
from tcbot.utils.time_and_date import (
    fmt_duration,
    looks_like_duration,
    parse_duration,
)

log = get_logger(__name__)


# * user_data keys for one mute flow; popped on prompt failure.
_MUTE_KEYS = (
    "mute_target_id",
    "mute_target_fname",
    "mute_duration",
    "mute_admin_id",
    "mute_admin_fname",
    "mute_prompt_chat",
    "mute_prompt_id",
    "mute_reason",
    "mute_extra_info",
    "mute_step",
)


# ────────────────────── Module & Help Message ───────────────────── #

__module_name__ = "Mute"


def get_help(locale: str | None = None) -> replies.HelpEntry:
    """Build this module's help entry in the given locale."""
    return replies.module_help(
        locale,
        name=__module_name__,
        overview=t("muting.help.overview", locale),
        commands=t("muting.help.commands.body", locale),
        who=replies.perm_moderator_above(locale, plain=False),
        where=replies.where_connected_group(locale),
        what=t("muting.help.what.body", locale),
        flow=t("muting.help.flow.body", locale),
        details=[
            (
                t("muting.help.time.title", locale, plain=True),
                t("muting.help.time.body", locale),
            )
        ],
        examples=t("muting.help.examples.body", locale),
    )


__help__: replies.HelpEntry = get_help()


# ───────────────────── Command Mute </tcmute> ───────────────────── #


@decorators.ratelimiter(decorators.THROTTLE_MODERATION)
@decorators.basic_mod_only
@decorators.log_execution
async def cmd_mute(ctx: Ctx) -> int:
    """Entry point for the mute flow.

    Resolves the target, parses an optional duration token from the inline
    arguments, runs identity and role checks in parallel, demotes any
    federation role, then opens the reason/proof conversation (an inline
    reason skips the reason prompt and goes straight to proof collection).
    Returns ``ConversationHandler.END`` on validation failure.
    """
    resolved = await targets.resolve_mod_target(
        ctx,
        action="mute",
        min_role="moderator",
        allow_private=False,
        log_prefix="cmd_mute",
    )
    if resolved is None or ctx.user_data is None:
        return ConversationHandler.END
    msg = resolved.msg
    admin = resolved.admin
    locale = resolved.locale
    target_id = resolved.target_id
    target_fname = resolved.target_name
    has_explicit_target = resolved.has_explicit_target
    raw_args = resolved.args

    remaining_args = list(raw_args[1:] if has_explicit_target else raw_args)
    # * A reply may restate the quoted user before the duration. The
    # * resolver keeps the reply when the token names the same account, so
    # * without this strip the target token would be mistaken for reason
    # * text and the mute would silently become permanent.
    reply_sender = (
        msg.reply_to_message.from_user if msg.reply_to_message is not None else None
    )
    target_username = getattr(reply_sender, "username", None) or resolved.ident.username
    if (
        not has_explicit_target
        and remaining_args
        and extraction.restates_reply_target(
            remaining_args[0], target_id, target_username
        )
    ):
        remaining_args.pop(0)

    duration = None
    if remaining_args:
        # * A duration-shaped token that the parser rejects (beyond the
        # * 366-day cap or a zero value) must stop the command. Leaving it in
        # * the reason would silently create a permanent mute while the help
        # * said the token named a finite duration.
        token = remaining_args[0]
        parsed = parse_duration(token)
        if parsed is not None:
            duration = parsed
            remaining_args.pop(0)
        elif looks_like_duration(token):
            await reply_rich(
                msg,
                t(
                    "muting.note.bad_duration",
                    locale,
                    dur=token,
                    user=Safe(
                        identity.display_ref(target_id, target_fname, locale=locale)
                    ),
                ),
                log_label="cmd_mute bad-duration",
            )
            return ConversationHandler.END

    inline_reason = parse_inline_reason(
        remaining_args,
        has_explicit_target=False,
        # * Reply path only (see bans.py): strip a restated target ID.
        # * Uses the shape check, not the hardcoded False above, so the
        # * explicit path (target already popped into remaining_args) can
        # * never strip a reason token that happens to match.
        reply_target_id=target_id if not has_explicit_target else None,
    )
    # * Fail fast on overlong inline reasons with the shared cap and text,
    # * before any prompt is sent or state is stored. The check runs before
    # * the demote below so an aborted command never strips a role,
    # * matching /tcban and /tckick.
    if inline_reason and is_reason_too_long(inline_reason):
        await reply_rich(
            msg,
            reason_too_long_text(len(inline_reason), locale),
            log_label="cmd_mute reason-too-long",
        )
        return ConversationHandler.END

    # * The demote runs at enforcement time, not here: the reason and proof
    # * steps are still cancelable, and a demote that lands on a cancelled
    # * flow strips a federation role and tells the target they were
    # * muted without anything ever happening to them.
    target_mention = identity.display_ref(target_id, target_fname, locale=locale)
    dur_str = esc(fmt_duration(duration, locale))
    extra_info = f"{code(str(target_id))}: {dur_str}"

    if not await retire_moderation_flows(ctx):
        await reply_rich(
            msg,
            t("banning.state.reentry", locale, plain=True),
            log_label="cmd_mute re-entry",
        )
        return ConversationHandler.END
    scope = flow_scope(ctx)
    scope.update(
        {
            "mute_target_id": target_id,
            "mute_target_fname": target_fname or str(target_id),
            "mute_duration": duration,
            "mute_admin_id": admin.id,
            "mute_admin_fname": display_name(admin),
            "mute_prompt_chat": chat_id_of(msg.chat),
            "mute_reason": "",
            "mute_extra_info": extra_info,
        }
    )

    if inline_reason:
        scope["mute_reason"] = inline_reason
        try:
            prompt = await reply_rich_result(
                msg,
                proof.noted_prompt(
                    "mute",
                    inline_reason,
                    target_mention,
                    extra_info=extra_info,
                    locale=locale,
                ),
                reply_markup=proof.keyboard(locale),
            )
            scope["mute_prompt_id"] = prompt.id
            scope["mute_step"] = "proof"
        except Exception as exc:
            log.debug("cmd_mute proof-prompt send failed: %s", exc)
            for key in _MUTE_KEYS:
                scope.pop(key, None)
            return ConversationHandler.END
        return WAITING_PROOF

    try:
        prompt = await reply_rich_result(
            msg,
            reason.prompt(target_mention, "mute", extra_info=extra_info, locale=locale),
            reply_markup=reason.keyboard(locale),
        )
        scope["mute_prompt_id"] = prompt.id
    except Exception as exc:
        log.debug("cmd_mute reason-prompt send failed: %s", exc)
        for key in _MUTE_KEYS:
            scope.pop(key, None)
        return ConversationHandler.END
    return WAITING_REASON


# ─────────────────── Command Unmute </tcunmute> ─────────────────── #


@decorators.ratelimiter(decorators.THROTTLE_MODERATION)
@decorators.basic_mod_only
@decorators.log_execution
async def cmd_unmute(ctx: Ctx) -> None:
    """Remove the chat restriction from the target and restore messaging rights.

    Resolves the target, runs identity and role checks in parallel (mirroring
    ``cmd_mute``), optionally emits a staff-action notice, then delegates to
    ``execute_unmute``.
    """
    await targets.run_staff_action(
        ctx,
        action="unmute",
        min_role="moderator",
        log_prefix="cmd_unmute",
        execute=execute_unmute,
    )


# ──────────────────────────── Handlers ──────────────────────────── #

_MUTE_CMDS = build_prefixed_filters("tcmute") | build_prefixed_filters("tcm")
_UNMUTE_CMDS = (
    build_prefixed_filters("tcunmute")
    | build_prefixed_filters("tcunm")
    | build_prefixed_filters("tcum")
)

__handlers__ = [
    mute_conversation(cmd_mute, _MUTE_CMDS, escape_filter=_UNMUTE_CMDS),
    MessageHandler(_UNMUTE_CMDS, cmd_unmute),
]
