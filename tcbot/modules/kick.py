# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Group kick command entry point: validates permissions and delegates to kick_executor."""

from __future__ import annotations

from tcbot.modules.helper import decorators, identity, targets
from tcbot.modules.helper.context import Ctx, chat_id_of
from tcbot.modules.helper.handlers import ConversationHandler
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.pipelines.kick_conversation import (
    kick_conversation,
    proof,
    reason,
)
from tcbot.modules.helper.pipelines.mod_action_steps import (
    WAITING_PROOF,
    WAITING_REASON,
    is_reason_too_long,
    parse_inline_reason,
    reason_too_long_text,
)
from tcbot.modules.helper.rich.reply_msg import reply_rich, reply_rich_result
from tcbot.modules.helper.scope import flow_scope, retire_moderation_flows
from tcbot.utils.i18n import t
from tcbot.utils.logger import get_logger
from tcbot.utils.prefixes import build_prefixed_filters

log = get_logger(__name__)


# * user_data keys for one kick flow; popped on prompt failure.
_KICK_KEYS = (
    "kick_target_id",
    "kick_target_name",
    "kick_prompt_chat",
    "kick_prompt_id",
    "kick_step",
)


# ────────────────────── Module & Help Message ───────────────────── #

__module_name__ = "Kick"


def get_help(locale: str | None = None) -> replies.HelpEntry:
    """Build this module's help entry in the given locale."""
    return replies.module_help(
        locale,
        name=__module_name__,
        overview=t("kicking.help.overview", locale),
        commands=t("kicking.help.commands.body", locale),
        who=replies.perm_moderator_above(locale, plain=False),
        where=replies.where_connected_group(locale),
        what=t("kicking.help.what.body", locale),
        flow=t("kicking.help.flow.body", locale),
        examples=t("kicking.help.examples.body", locale),
    )


__help__: replies.HelpEntry = get_help()


# ───────────────────── Command Kick </tckick> ───────────────────── #


@decorators.ratelimiter(decorators.THROTTLE_MODERATION)
@decorators.basic_mod_only
@decorators.log_execution
async def cmd_kick(ctx: Ctx) -> int:
    """Entry point for the kick flow.

    Resolves the target, runs identity and role checks in parallel, demotes
    any federation role, then either executes an immediate kick (with inline
    reason) or opens the reason/proof conversation. Returns
    ``ConversationHandler.END`` on validation failure.
    """
    # * Kick is a current-chat ban-then-unban: Telegram rejects it in private
    # * chats ("Can't ban members in private chats"), so the shared resolver
    # * refuses private origins up front via allow_private=False; it also
    # * blocks disconnected groups from kicking in a non-federation chat.
    resolved = await targets.resolve_mod_target(
        ctx,
        action="kick",
        min_role="moderator",
        allow_private=False,
        log_prefix="cmd_kick",
    )
    if resolved is None or ctx.user_data is None:
        return ConversationHandler.END
    msg = resolved.msg
    locale = resolved.locale
    target_id = resolved.target_id
    target_name = resolved.target_name
    has_explicit_target = resolved.has_explicit_target
    args = resolved.args

    inline_reason = parse_inline_reason(
        args,
        has_explicit_target=has_explicit_target,
        # * Reply path only (see bans.py): strip a restated target ID.
        reply_target_id=target_id if not has_explicit_target else None,
    )

    # * Fail fast on overlong inline reasons with the shared cap and text,
    # * before any role I/O or demote work.
    if inline_reason and is_reason_too_long(inline_reason):
        await reply_rich(
            msg,
            reason_too_long_text(len(inline_reason), locale),
            log_label="cmd_kick reason-too-long",
        )
        return ConversationHandler.END

    # * The demote runs at enforcement time, not here: the reason and proof
    # * steps are still cancelable, and a demote that lands on a cancelled
    # * flow strips a federation role and tells the target they were
    # * kicked without anything ever happening to them.

    if not await retire_moderation_flows(ctx):
        await reply_rich(
            msg,
            t("banning.state.reentry", locale, plain=True),
            log_label="cmd_kick re-entry",
        )
        return ConversationHandler.END
    scope = flow_scope(ctx)
    scope.update(
        {
            "kick_target_id": target_id,
            "kick_target_name": target_name or str(target_id),
            "kick_prompt_chat": chat_id_of(msg.chat),
        }
    )

    target_mention = identity.display_ref(target_id, target_name, locale=locale)

    if inline_reason:
        scope["kick_reason"] = inline_reason
        try:
            prompt = await reply_rich_result(
                msg,
                proof.noted_prompt(
                    "kick", inline_reason, target_mention, locale=locale
                ),
                reply_markup=proof.keyboard(locale),
            )
            scope["kick_prompt_id"] = prompt.id
            scope["kick_step"] = "proof"
        except Exception as exc:
            log.debug("cmd_kick proof-prompt reply failed: %s", exc)
            for key in (*_KICK_KEYS, "kick_reason"):
                scope.pop(key, None)
            return ConversationHandler.END
        return WAITING_PROOF

    try:
        prompt = await reply_rich_result(
            msg,
            reason.prompt(target_mention, "kick", locale=locale),
            reply_markup=reason.keyboard(locale),
        )
        scope["kick_prompt_id"] = prompt.id
    except Exception as exc:
        log.debug("cmd_kick reason-prompt reply failed: %s", exc)
        for key in _KICK_KEYS:
            scope.pop(key, None)
        return ConversationHandler.END
    return WAITING_REASON


# ──────────────────────────── Handlers ──────────────────────────── #

_KICK_CMDS = build_prefixed_filters("tckick") | build_prefixed_filters("tck")

__handlers__ = [kick_conversation(cmd_kick, _KICK_CMDS)]
