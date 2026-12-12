# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Promotion and role-change prompt surfaces."""

from __future__ import annotations

from tcbot import database as db
from tcbot.modules.helper import buttons, identity
from tcbot.modules.helper.context import Ctx
from tcbot.modules.helper.guards import outranks
from tcbot.modules.helper.pipelines.promote_steps import Promote
from tcbot.modules.helper.rich.reply_msg import reply_rich
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger

log = get_logger(__name__)


async def role_change_prompt(
    ctx: Ctx,
    *,
    executor_role: str | None,
    target_id: int,
    target_fname: str | None,
    locale: str | None,
) -> None:
    """Show the role-change picker for an already-roled target."""
    msg = ctx.effective_message
    admin = ctx.effective_user
    if msg is None or admin is None:
        return
    try:
        current_role = await db.users_roles.get_effective_role(target_id, fresh=True)
    except Exception:
        log.warning("role_change_prompt role lookup failed for target=%d", target_id)
        await reply_rich(
            msg,
            t("admins.error.role_lookup_failed", locale, plain=True),
            log_label="role_change_prompt role-lookup",
        )
        return
    if current_role == "owner":
        await reply_rich(
            msg,
            t("admins.promote.target_is_owner", locale, plain=True),
            log_label="role_change_prompt owner-target",
        )
        return
    target_ref = Safe(identity.display_ref(target_id, target_fname, locale=locale))
    # * A change needs a role to move from. Naming a default role here would
    # * claim the target holds one, so the prompt points at /tcpromote instead.
    if current_role is None:
        await reply_rich(
            msg,
            t("admins.role_change.no_role", locale, user=target_ref),
            log_label="role_change_prompt no-role",
        )
        return
    if executor_role != "owner" and not outranks(executor_role, current_role):
        await reply_rich(
            msg,
            t("admins.role_change.not_outranked", locale, plain=True),
            log_label="role_change_prompt not-outranked",
        )
        return
    available = Promote.available_roles_for(executor_role)
    if not available:
        await reply_rich(
            msg,
            t("admins.error.no_assign_perms", locale, plain=True),
            log_label="role_change_prompt no-perms",
        )
        return
    await reply_rich(
        msg,
        t(
            "admins.role_change.picker",
            locale,
            user=target_ref,
            role=db.users_roles.role_label(current_role),
        ),
        log_label="role_change_prompt picker",
        reply_markup=buttons.role_change_btn(
            target_id, available, current_role, locale, executor_id=admin.id
        ),
    )
