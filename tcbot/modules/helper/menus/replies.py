# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Shared reply and help-text strings used across multiple command modules."""

from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict

from tcbot.modules.helper.rich.formats import divider, page_title
from tcbot.modules.helper.rich.table import table
from tcbot.utils.i18n import t
from tcbot.utils.text import esc

if TYPE_CHECKING:
    from collections.abc import Sequence


def outcome_card(
    title: str,
    rows: Sequence[tuple[str, object]],
    locale: str | None = None,
) -> str:
    """Render a moderation outcome as a real rich card.

    Labels are plain catalog text and are escaped here. Values are trusted
    rich fragments: escape dynamic values with ``t()`` or wrap helper markup
    in ``Safe`` before they arrive. The label/value table is headerless: the
    bold label is the column heading, matching the statistics panels and the
    audit logs.
    """
    rows_text: list[list[str]] = [[esc(label), str(cell)] for label, cell in rows]
    return (
        f"{page_title(title)}\n"
        f"{divider()}\n"
        f"{table([], rows_text, raw_cells=True, compact=True, striped=True)}"
    )


class HelpEntry(TypedDict):
    """Typed container for a module's user-facing help content."""

    name: str
    overview: str
    sections: list[tuple[str, str]]


# ──────────────────────── Target Syntax ─────────────────────────── #


def target_syntax(locale: str | None = None) -> str:
    """Target-syntax help body in the render locale."""
    return t("common.target.syntax", locale, plain=False)


def err_cannot_resolve(locale: str | None = None, *, plain: bool) -> str:
    """Cannot-resolve-target notice in the render locale."""
    return t("common.err.cannot_resolve", locale, plain=plain)


# ─────────────────────── Role / Auth Errors ─────────────────────── #


def err_role_verify(locale: str | None = None, *, plain: bool) -> str:
    """Group-role verification failure notice in the render locale."""
    return t("common.err.role_verify", locale, plain=plain)


def err_group_only(locale: str | None = None, *, plain: bool) -> str:
    """Group-only command refusal in the render locale."""
    return t("common.err.group_only", locale, plain=plain)


def err_supergroup_only(locale: str | None = None, *, plain: bool) -> str:
    """Refusal for a basic group that cannot enforce federation restrictions."""
    return t("common.err.supergroup_only", locale, plain=plain)


def err_no_connected_groups(locale: str | None = None, *, plain: bool) -> str:
    """Empty federation notice in the render locale."""
    return t("common.err.no_connected_groups", locale, plain=plain)


def err_group_not_found(locale: str | None = None, *, plain: bool) -> str:
    """Unknown-group notice in the render locale."""
    return t("common.err.group_not_found", locale, plain=plain)


def err_perm_expired(locale: str | None = None, *, plain: bool) -> str:
    """Expired-permission notice in the render locale."""
    return t("common.err.perm_expired", locale, plain=plain)


def err_unknown_role(locale: str | None = None, *, plain: bool) -> str:
    """Unknown-role notice in the render locale."""
    return t("common.err.unknown_role", locale, plain=plain)


# ───────────────────────── Server Errors ────────────────────────── #


def err_groups_load_failed(locale: str | None = None, *, plain: bool) -> str:
    """Group-list load failure notice in the render locale."""
    return t("common.err.groups_load_failed", locale, plain=plain)


def err_db_retry(locale: str | None = None, *, plain: bool) -> str:
    """Database-unreachable retry notice in the render locale."""
    return t("common.err.db_retry", locale, plain=plain)


# ──────────────────────── Context / Scope ───────────────────────── #
# * Rich-rendered bodies for help "Where" sections.


def context_bot_or_group(locale: str | None = None) -> str:
    """Scope body for commands usable from the bot PM or a federation group."""
    return t("common.context.bot_or_group", locale, plain=False)


def context_anyone(locale: str | None = None) -> str:
    """Anyone scope body in the render locale."""
    return t("common.context.anyone", locale, plain=False)


def where_connected_group(locale: str | None = None) -> str:
    """Connected-group scope body in the render locale."""
    return t("common.context.connected_group", locale, plain=False)


# ─────────────────────── Rate-limit replies ─────────────────────── #


def rate_limit_text(wait_s: float, locale: str | None = None, *, plain: bool) -> str:
    """Single owner for the user-facing rate-limit retry notice.

    Used by the global command/callback limiter and every per-handler
    ``ratelimiter`` rejection so throttled users always see the same
    wording regardless of which bucket stopped them. Clamped to a minimum
    of 1 second: sub-second waits would otherwise render as the confusing
    "try again in 0 seconds".
    """
    return t(
        "common.limit.text",
        locale,
        wait=max(1, round(wait_s)),
        plain=plain,
    )


# ─────────────────────── Permission Tiers ───────────────────────── #


def perm_owner_only(locale: str | None = None, *, plain: bool) -> str:
    """Owner-only refusal in the render locale."""
    return t("common.perm.owner_only", locale, plain=plain)


def perm_staff_only(locale: str | None = None, *, plain: bool) -> str:
    """Staff-only notice in the render locale."""
    return t("common.perm.staff_only", locale, plain=plain)


def perm_dev_above(locale: str | None = None, *, plain: bool) -> str:
    """Developer-and-above notice in the render locale."""
    return t("common.perm.dev_above", locale, plain=plain)


def perm_moderator_above(locale: str | None = None, *, plain: bool) -> str:
    """Moderator-and-above notice in the render locale."""
    return t("common.perm.moderator_above", locale, plain=plain)


# ─────────────────────── Authorization refusals ─────────────────────── #
# * Full-sentence authorization refusals delivered as plain notices.


def refuse_owner_only(locale: str | None = None, *, plain: bool) -> str:
    """Owner-only command refusal in the render locale."""
    return t("common.refuse.owner_only", locale, plain=plain)


def refuse_staff_only(locale: str | None = None, *, plain: bool) -> str:
    """Staff-only command refusal in the render locale."""
    return t("common.refuse.staff_only", locale, plain=plain)


def refuse_mod_only(locale: str | None = None, *, plain: bool) -> str:
    """Developer-and-above command refusal in the render locale."""
    return t("common.refuse.mod_only", locale, plain=plain)


def refuse_basic_mod_only(locale: str | None = None, *, plain: bool) -> str:
    """Moderator-and-above command refusal in the render locale."""
    return t("common.refuse.basic_mod_only", locale, plain=plain)


def refuse_rank_insufficient(locale: str | None = None, *, plain: bool) -> str:
    """Insufficient-rank refusal in the render locale."""
    return t("common.refuse.rank_insufficient", locale, plain=plain)


def refuse_role_lookup(locale: str | None = None, *, plain: bool) -> str:
    """Role-lookup outage retry notice in the render locale."""
    return t("common.refuse.role_lookup", locale, plain=plain)


def refuse_anon_admin(locale: str | None = None, *, plain: bool) -> str:
    """Anonymous-admin refusal in the render locale."""
    return t("common.refuse.anon_admin", locale, plain=plain)


def refuse_outranked(role: str, locale: str | None = None, *, plain: bool) -> str:
    """Outrank refusal naming the target role in the render locale."""
    return t("common.refuse.outranked", locale, role=role, plain=plain)


def refuse_banned_executor(locale: str | None = None, *, plain: bool) -> str:
    """Federation-banned executor refusal in the render locale."""
    return t("common.refuse.banned_executor", locale, plain=plain)


# ─────────────────────── Action Defaults ────────────────────────── #


def no_reason(locale: str | None = None, *, plain: bool) -> str:
    """Default reason text in the render locale."""
    return t("common.action.no_reason", locale, plain=plain)


def display_reason(reason: str | None, locale: str | None = None) -> str:
    """Return the stored reason, or the localized fallback when it is blank.

    A skipped reason is stored empty so wording is never persisted as
    moderation data; every reader renders the fallback in its own locale.
    """
    text = (reason or "").strip()
    return text if text else t("common.action.no_reason", locale, plain=True)


def applied_summary(
    locale: str | None,
    key_prefix: str,
    *,
    total: int,
    failed: int,
    transient: Sequence[tuple[dict, BaseException]],
    pending: int = 0,
) -> str:
    """Build the fan-out applied-to line shared by ban and warn threshold ban.

    Renders the ``.empty`` / ``.none`` / ``.partial`` / ``.full`` templates
    under ``key_prefix`` with a sample of the failing groups so operators
    can name the missed chats. A run with deliveries still in flight renders
    ``.progress`` or ``.progress_clean``: the line never counts a pending
    group as applied, because the ledger has not seen the result yet.
    """
    if total == 0:
        return t(f"{key_prefix}.empty", locale)
    if pending > 0:
        done = max(0, total - failed - pending)
        if failed:
            sample = ", ".join(
                grp.get("title") or str(grp.get("chat_id", "?"))
                for grp, _ in transient[:3]
            )
            return t(
                f"{key_prefix}.progress",
                locale,
                done=done,
                total=total,
                failed=failed,
                pending=pending,
                sample=sample,
                more="" if len(transient) <= 3 else " ...",
            )
        return t(
            f"{key_prefix}.progress_clean",
            locale,
            done=done,
            total=total,
            pending=pending,
        )
    if failed == total:
        sample = ", ".join(
            grp.get("title") or str(grp.get("chat_id", "?")) for grp, _ in transient[:5]
        )
        return t(
            f"{key_prefix}.none",
            locale,
            total=total,
            sample=sample,
            more=" ..." if len(transient) > 5 else "",
        )
    if failed > 0:
        sample = ", ".join(
            grp.get("title") or str(grp.get("chat_id", "?")) for grp, _ in transient[:3]
        )
        return t(
            f"{key_prefix}.partial",
            locale,
            done=total - failed,
            total=total,
            failed=failed,
            sample=sample,
            more=" ..." if len(transient) > 3 else "",
        )
    return t(f"{key_prefix}.full", locale, total=total)


# ────────────── Help-section header labels ───────────────────────── #
# * Raw labels: section buttons show them plain, section titles escape
# * them via bold().


def sec_commands(locale: str | None = None) -> str:
    """Commands section label in the render locale."""
    return t("common.section.commands", locale, plain=True)


def sec_who(locale: str | None = None) -> str:
    """Who section label in the render locale."""
    return t("common.section.who", locale, plain=True)


def sec_where(locale: str | None = None) -> str:
    """Where section label in the render locale."""
    return t("common.section.where", locale, plain=True)


def sec_what(locale: str | None = None) -> str:
    """Return the What section label in the render locale."""
    return t("common.section.what", locale, plain=True)


def sec_flow(locale: str | None = None) -> str:
    """Flow section label in the render locale."""
    return t("common.section.flow", locale, plain=True)


def sec_examples(locale: str | None = None) -> str:
    """Examples section label in the render locale."""
    return t("common.section.examples", locale, plain=True)


def sec_target(locale: str | None = None) -> str:
    """Target section label in the render locale."""
    return t("common.section.target", locale, plain=True)


# ─────────── Help-section constructor helpers ──────────────────── #


def who_section(perm: str, locale: str | None = None) -> tuple[str, str]:
    """Build a 'Who can use' section entry."""
    return (sec_who(locale), perm)


def where_section(ctx: str, locale: str | None = None) -> tuple[str, str]:
    """Build a 'Where to use' section entry."""
    return (sec_where(locale), ctx)


def target_section(locale: str | None = None) -> tuple[str, str]:
    """Build a standard 'Target syntax' section entry."""
    return (sec_target(locale), target_syntax(locale))


# ─────────────────────── Module help assembly ─────────────────────── #


def module_help(
    locale: str | None,
    *,
    name: str,
    overview: str,
    commands: str,
    who: str,
    where: str,
    what: str | None = None,
    flow: str | None = None,
    details: Sequence[tuple[str, str]] = (),
    target: bool = True,
    examples: str | None = None,
) -> HelpEntry:
    """Assemble the help entry of one command module.

    Single owner of the section order: the commands, the audience, the
    place, the explanation, the flow, the module's own detail sections,
    the target syntax, and the examples. Two modules that mean the same
    thing therefore render the same shape, and a section cannot drift
    into a different place when a module adds one.

    ``details`` carries the module-specific sections: the per-command
    bodies and any topic the module explains in its own words.
    """
    sections: list[tuple[str, str]] = [
        (sec_commands(locale), commands),
        who_section(who, locale),
        where_section(where, locale),
    ]
    if what is not None:
        sections.append((sec_what(locale), what))
    if flow is not None:
        sections.append((sec_flow(locale), flow))
    sections.extend(details)
    if target:
        sections.append(target_section(locale))
    if examples is not None:
        sections.append((sec_examples(locale), examples))
    return {"name": name, "overview": overview, "sections": sections}
