# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Identity classification and identity-aware moderation replies."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Literal, Protocol

from pyrogram import Client

from tcbot import database as db
from tcbot.modules.helper.context import Ctx, bot_identity
from tcbot.modules.helper.rich.button import (
    ANONYMOUS_BOT_ID,
    TELEGRAM_USER_ID,
)
from tcbot.modules.helper.rich.button import (
    mention_button as user_ref,
)
from tcbot.utils.dispatch import throw_if_cancelled
from tcbot.utils.i18n import Safe, t
from tcbot.utils.logger import get_logger
from tcbot.utils.text import esc
from tcbot.utils.transport import TELEGRAM_LOOKUP_TIMEOUT

log = get_logger(__name__)

# ───────────────────────────── Constants ────────────────────────────── #

# * The service account and GroupAnonymousClient have no addressable profile;
# * the mention button owner owns the same constants and excludes them.


def is_anon_admin(user: object) -> bool:
    """Return True when ``user`` is the anonymous admin placeholder.

    Single owner for the GroupAnonymousClient check. The placeholder appears
    as the sender when a real admin posts through "send message as group",
    so the true identity is unknown and every federation command must
    refuse it.
    """
    user_id = getattr(user, "id", None)
    return isinstance(user_id, int) and user_id == ANONYMOUS_BOT_ID


@dataclass(frozen=True)
class Person:
    """Resolved identity of one person for a log, card, or prompt.

    The numeric id is the identity key; the name and username are display
    data that may be missing. ``name`` is the only place that decides how the
    two name parts combine, so every surface shows the same person the same
    way and a placeholder never becomes a nickname.
    """

    user_id: int
    first_name: str = ""
    last_name: str = ""
    username: str | None = None

    @property
    def name(self) -> str:
        """First and last name without placeholders, or an empty string."""
        parts = [
            part.strip()
            for part in (self.first_name, self.last_name)
            if part and part.strip() and not db.users_cache.is_placeholder_name(part)
        ]
        if len(parts) == 2 and (
            parts[0] == parts[1] or parts[0].endswith(f" {parts[1]}")
        ):
            # * A carried value can already be the full name while the cache
            # * still supplies its surname; never render it twice.
            return parts[0]
        return " ".join(parts)


async def person_for(
    user_id: int,
    *,
    name: str | None = None,
    username: str | None = None,
) -> Person:
    """Resolve a Person from the mention cache, with carried values winning.

    One cached read, no network: callers that already hold part of the
    identity (a resolved name, a callback's username) pass it and only the
    missing fields come from the cache. A carried placeholder never beats a
    real cached name. A failed read degrades to the carried values instead of
    raising on a display path.
    """
    try:
        data = await db.users_cache.get_person_data(user_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("Person lookup failed for %d: %s", user_id, exc)
        data = db.users_cache.PersonData("", None, None)
    carried = name if name and not db.users_cache.is_placeholder_name(name) else ""
    return Person(
        user_id=user_id,
        first_name=carried or data.first_name,
        last_name=data.last_name or "",
        username=username or data.username,
    )


def person_cell(
    person: Person,
    locale: str | None = None,
    *,
    unknown: str | None = None,
    mention_url: bool = True,
) -> str:
    """Render one person as a mention button plus a visible @username.

    The button label is the full name; the username is shown as text because
    a button URL does not tell a reader what the account is. When no real name
    is known the username (if any) becomes the label, so it is never repeated.
    """
    label = person.name
    if not label:
        label = f"@{person.username}" if person.username else ""
    fallback = unknown or t("common.action.unknown_user", locale, plain=True)
    rendered = user_ref(
        person.user_id,
        label or fallback,
        username=person.username,
        mention_url=mention_url,
    )
    if person.username and person.name:
        rendered += f" @{esc(person.username)}"
    return rendered


IdentityKind = Literal[
    "self",  # the executor targeted themselves
    "this_bot",  # this bot is the target
    "other_bot",  # any other Telegram bot
    "telegram",  # Telegram service account
    "anon_admin",  # GroupAnonymousClient
    "owner",  # the federation Owner
    "admin",  # federation Admin (staff)
    "developer",  # federation Developer (custom role)
    "moderator",  # federation Moderator (custom role)
    "user",  # regular user, no federation role
]


@dataclass(frozen=True)
class Identity:
    """Resolved identity for a moderation target."""

    kind: IdentityKind
    target_id: int
    fname: str
    username: str | None = None
    # * The fresh role read classify already paid for. Callers that need
    # * the role for a rank comparison in the same invocation reuse it
    # * instead of paying a second fresh read back to back.
    role: str | None = None

    @property
    def role_label(self) -> str | None:
        """Public-facing role label or ``None`` for non-staff identities."""
        return (
            db.users_roles.ROLE_LABEL.get(self.kind)
            if self.kind in db.users_roles.ROLE_LABEL
            else None
        )


# ────────────────────────── Resolution ──────────────────────────── #


async def classify(
    bot: Client,
    executor_id: int,
    target_id: int,
    target_fname: str | None = None,
    *,
    target_is_bot: bool | None = None,
) -> Identity:
    """Return an :class:`Identity` for ``target_id`` relative to ``executor_id``.

    The name read and the role read are independent, so they run in
    parallel and the total latency is one round trip rather than two, even
    when the role is ultimately unused (self, bot, and Telegram targets
    return before any role check).

    The role is read fresh rather than from the cache. The protected-target
    refusals are keyed on the role kind, so a cached role could show a
    Owner as an ordinary user for the whole cache TTL and let the action
    reach its prompt.

    A role-lookup failure is raised, never degraded. The protected-target
    refusals are keyed on the role kind, so a target that resolved to
    ``"user"`` because of a database outage would silently lose the
    protection that keeps a Owner from being moderated. Callers already
    treat a failure as a refusal, so raising keeps the classification
    fail-closed without asking every caller for a second role read.
    Cancellation always propagates.
    """
    # * These are independent reads; run them in parallel. The role is read
    # * fresh: the refusal table is keyed on the role kind, so a cached
    # * role could show a Owner as an ordinary user for the whole cache
    # * TTL and let the action reach its prompt.
    # * return_exceptions=True keeps the two failure modes apart: the name
    # * lookup is display-only and degrades, the role lookup decides
    # * whether the action is allowed and must not.
    mention_data, role_result = await asyncio.gather(
        db.users_cache.get_user_mention_data(target_id),
        db.users_roles.get_effective_role(target_id, fresh=True),
        return_exceptions=True,
    )
    throw_if_cancelled((mention_data, role_result))
    if isinstance(role_result, BaseException):
        # ! CRITICAL: Never degrade an unresolved role into "no role".
        # ! The refusal table is keyed on the role kind, so a degraded
        # ! classification would let a database outage turn a Owner
        # ! into an ordinary user and bypass the protection.
        raise role_result
    (cached_fname, target_username) = (
        mention_data if not isinstance(mention_data, BaseException) else (None, None)
    )
    role = role_result
    # * Override fname when it looks like a fallback: missing, the legacy
    # * "User <id>" format, or a bare numeric string returned by _best_name().
    if db.users_cache.is_placeholder_name(target_fname):
        target_fname = cached_fname
    # * The numeric id is the identity key, never a nickname. Leave the name
    # * empty; the refusal renderer substitutes the localized unknown label.
    target_fname = target_fname or ""

    if target_id == executor_id:
        return Identity("self", target_id, target_fname, target_username, role=role)
    if target_id == (await bot_identity(bot)).id:
        return Identity("this_bot", target_id, target_fname, target_username, role=role)
    if target_id == TELEGRAM_USER_ID:
        return Identity("telegram", target_id, target_fname, target_username, role=role)
    if target_id == ANONYMOUS_BOT_ID:
        return Identity(
            "anon_admin", target_id, target_fname, target_username, role=role
        )
    if target_is_bot:
        return Identity(
            "other_bot", target_id, target_fname, target_username, role=role
        )

    if role == "owner":
        return Identity("owner", target_id, target_fname, target_username, role=role)
    if role == "admin":
        return Identity("admin", target_id, target_fname, target_username, role=role)
    if role == "developer":
        return Identity(
            "developer", target_id, target_fname, target_username, role=role
        )
    if role == "moderator":
        return Identity(
            "moderator", target_id, target_fname, target_username, role=role
        )
    return Identity("user", target_id, target_fname, target_username, role=role)


def _line(ident: Identity, locale: str | None = None) -> str:
    """Build the canonical mention chunk for an identity.

    Delegates to :func:`display_ref` so a numeric or legacy placeholder name
    never becomes a nickname, matching every prompt and outcome card.
    """
    return display_ref(ident.target_id, ident.fname, ident.username, locale)


def display_label(name: str | None, locale: str | None = None) -> str:
    """Return a plain display label that is never a numeric placeholder.

    A quote author, an audit field, or any surface that cannot carry a
    profile button still needs the same rule the mention renderer applies:
    a resolved name is used verbatim, and a missing, numeric, or legacy
    ``User <id>`` fallback becomes the localized unknown label.
    """
    if name and not db.users_cache.is_placeholder_name(name):
        return name
    return t("common.action.unknown_user", locale, plain=True)


def display_ref(
    target_id: int,
    name: str | None,
    username: str | None = None,
    locale: str | None = None,
    *,
    mention_url: bool = True,
) -> str:
    """Render a person reference without ever using the numeric id as a name.

    ``extract_target`` and the profile readers fall back to the decimal id
    when no name can be resolved. Every user-facing prompt and outcome must
    pass that fallback through the same placeholder check the audit logs and
    panels use, so the localized unknown label replaces it while the id keeps
    its own field. A private-chat surface can pass ``mention_url=False`` to
    avoid a profile button Telegram would refuse.
    """
    return user_ref(
        target_id,
        display_label(name, locale),
        username=username,
        mention_url=mention_url,
    )


async def verify_not_bot(ctx: Ctx, target_id: int, bot: Client | None) -> bool | None:
    """Return True when the target is verified human, False when verified bot.

    ``None`` means indeterminate (membership probe failed or absent and
    MTProto down or unknown). Ownership transfer and Admin grants fail
    closed on ``None``: a bot owner bricks the federation, and an
    unverified Admin grant could hand the governing tier to a bot account,
    so both refuse rather than proceed on the benefit of the doubt.
    Subrole grants keep the best-effort ``is_proven_bot`` gate, where
    off-group promotions of unknown targets stay allowed by design.
    Cancellation propagates.
    """
    msg = getattr(ctx, "effective_message", None)
    reply = getattr(msg, "reply_to_message", None) if msg is not None else None
    sender = getattr(reply, "from_user", None) if reply is not None else None
    if sender is not None and sender.id == target_id:
        return not bool(sender.is_bot)
    chat = getattr(ctx, "effective_chat", None)
    if (
        bot is not None
        and chat is not None
        and getattr(getattr(chat, "type", None), "value", getattr(chat, "type", None))
        != "private"
    ):
        try:
            member = await asyncio.wait_for(
                bot.get_chat_member(chat.id, target_id),
                timeout=TELEGRAM_LOOKUP_TIMEOUT,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug(
                "bot verification member probe failed for %d in %d: %s",
                target_id,
                chat.id,
                exc,
            )
        else:
            user = getattr(member, "user", None)
            if user is not None:
                return not bool(user.is_bot)
    hit = await _mtproto_bot_hit(target_id)
    if hit is None:
        return None
    return not bool(hit)


async def _mtproto_bot_hit(target_id: int) -> bool | None:
    """Return whether the target is a bot account, or None when unknown.

    The lookup runs against the shared MTProto session, which is down
    whenever the bot runs without it. An outage is an unknown answer,
    never an exception: ownership transfer and Admin grants fail closed
    on unknown, and the subrole promotion gate treats unknown as "not
    proven a bot".
    """
    try:
        return await db.mtproto.is_bot_user(target_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("MTProto bot lookup failed for %d: %s", target_id, exc)
        return None


async def is_proven_bot(ctx: Ctx, target_id: int, bot: Client | None) -> bool:
    """Return True only when the target is verified to be a bot account.

    Best-effort by design and only ever positive: a quoted sender names
    itself for free, otherwise one bounded membership probe runs in the
    current chat, then one MTProto peer lookup. Unknown (lookup failure,
    target absent, MTProto down) returns False so legitimate subrole
    promotions of off-group users keep working, and it never raises: a
    moderator gets a reply either way. Admin grants and ownership
    transfer use :func:`verify_not_bot` directly and fail closed on
    unknown, because there a bot target would receive the governing tier
    or brick the federation.
    """
    return (await verify_not_bot(ctx, target_id, bot)) is False


async def bot_grant_refusal(
    ctx: Ctx,
    target_id: int,
    bot: Client | None,
    role: str | None,
    locale: str | None,
) -> str | None:
    """Return the refusal text when a role grant must not proceed.

    A proven bot refuses every tier. An indeterminate verdict (the target
    cannot be proven human) refuses only the governing Admin tier, where
    handing rank to a bot account needs certainty; subrole grants keep the
    best-effort gate so off-group promotions survive lookup outages. A
    ``None`` role (the picker has not chosen yet) defers the indeterminate
    check to the callback that carries the concrete tier.
    """
    verdict = await verify_not_bot(ctx, target_id, bot)
    if verdict is False:
        return t("admins.error.bot_target", locale, plain=True)
    if verdict is None and role == "admin":
        return t("common.err.role_verify", locale, plain=True)
    return None


class _MemberLookup(Protocol):
    """Anything exposing the ``get_chat_member`` coroutine ``can_manage_group`` needs.

    Structural instead of ``Client`` so test doubles and the real client both
    satisfy it; the bot is only used for the bounded membership probe.
    """

    async def get_chat_member(self, chat_id: int, user_id: int) -> object: ...


async def can_manage_group(
    bot: _MemberLookup, chat_id: int, user_id: int, *, fresh: bool = False
) -> bool:
    """Return True when ``user_id`` may manage federation settings for a group.

    Granted to federation staff, or to the group's Telegram creator. Both
    lookups fail closed: a staff-role or membership failure denies, so an
    outage never grants. Cancellation always propagates.

    The federation-staff branch additionally requires the staffer to be free
    of an active federation ban: demote-before-enforcement is best-effort,
    so a banned holder can keep a role row, and rank alone must not admit
    it here (disconnect, group locale) any more than it admits moderation
    commands. A failed ban read denies the staff branch. The Telegram
    creator branch stays independent of federation state: a federation ban
    removes federation authority, not Telegram group ownership, so a
    creator manages their own group either way.

    With ``fresh=True`` the staff check reads the effective role directly
    from the database so a demotion in another process is never hidden for up
    to the 60 s role TTL. Enforcement callers use it; display-only callers
    keep the cached fast path.
    """
    # * The staff and own-ban reads are independent; gather them so the
    # * staff branch costs one round trip.
    staff_r, ban_r = await asyncio.gather(
        db.users_roles.is_staff(user_id, fresh=fresh),
        db.bans_db.get_active_ban(user_id),
        return_exceptions=True,
    )
    throw_if_cancelled((staff_r, ban_r))
    if isinstance(staff_r, BaseException):
        raise staff_r
    if staff_r:
        if isinstance(ban_r, BaseException):
            log.warning("group manage ban lookup failed for %d: %s", user_id, ban_r)
            return False
        if ban_r is None:
            return True
        log.warning("group manage refused for banned staff holder %d", user_id)
        # * Fall through to the creator probe: Telegram ownership is a
        # * separate authority from federation staff rank.
    try:
        member = await asyncio.wait_for(
            bot.get_chat_member(chat_id, user_id), timeout=TELEGRAM_LOOKUP_TIMEOUT
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug(
            "group permission member check failed for %d/%d: %s", chat_id, user_id, exc
        )
        return False
    status = getattr(member, "status", None)
    return getattr(status, "value", status) == "owner"


# ────────────────── Per-action witty refusals ───────────────────── #
# * Each action/kind pair lives in identity.toml [refuse.<action>].
# * ``user`` and lower-rank staff are never returned here; those go
# * through the normal moderation flow. The reply is one short
# * professional-but-friendly line.
# * Staff roles (admin/developer/moderator) are intentionally absent from the
# * ban/kick/mute tables: those entries demote the target via
# * Demote.execute before enforcing, so refusing here would make the
# * documented demote unreachable.
# * ``other_bot`` is absent from the same three rows because a bot can hold
# * no federation role to demote and Telegram lets a moderator ban or mute
# * one like any other member. The warn table keeps the bot refusal,
# * because a bot accumulating federation warnings is meaningless.


# * Which (action, kind) pairs refuse, mirroring the old per-action tables.
# * Structure only (the prose lives in identity.toml); ``user`` and
# * lower-rank staff are never listed here and flow through normally.
_REFUSE_KEYS: dict[str, frozenset[IdentityKind]] = {
    "ban": frozenset({"self", "this_bot", "telegram", "anon_admin", "owner"}),
    "kick": frozenset({"self", "this_bot", "telegram", "anon_admin", "owner"}),
    "mute": frozenset({"self", "this_bot", "telegram", "anon_admin", "owner"}),
    "warn": frozenset(
        {"self", "this_bot", "telegram", "other_bot", "anon_admin", "owner"}
    ),
    "unban": frozenset(
        {
            "self",
            "this_bot",
            "telegram",
            "anon_admin",
            "owner",
            "admin",
            "developer",
            "moderator",
        }
    ),
    "unmute": frozenset(
        {"self", "this_bot", "telegram", "other_bot", "anon_admin", "owner"}
    ),
    "promote": frozenset(
        {
            "self",
            "this_bot",
            "telegram",
            "other_bot",
            "anon_admin",
            "owner",
            "admin",
        }
    ),
    "demote": frozenset(
        {"self", "this_bot", "telegram", "other_bot", "anon_admin", "owner"}
    ),
    "unwarn": frozenset(
        {"self", "this_bot", "telegram", "other_bot", "anon_admin", "owner"}
    ),
    "resetwarns": frozenset(
        {"self", "this_bot", "telegram", "other_bot", "anon_admin", "owner"}
    ),
}


def refuse_message(
    action: str, ident: Identity, locale: str | None = None
) -> str | None:
    """Return a witty refusal line for ``action`` against ``ident``, or ``None``.

    ``None`` means the action is allowed against this identity and the caller
    should proceed with the normal moderation flow.
    """
    if ident.kind not in _REFUSE_KEYS.get(action, frozenset()):
        return None
    return t(
        f"identity.refuse.{action}.{ident.kind}",
        locale,
        line=Safe(_line(ident, locale)),
    )


def refuse_role(
    action: str,
    role: str,
    target_id: int,
    fname: str,
    locale: str | None = None,
) -> str | None:
    """Return the refusal notice for a target that holds the federation *role*.

    The identity classification and the role read are two separate fresh
    reads, so they can disagree when the target is promoted between them.
    Rendering the notice from the role itself keeps the caller free of a
    synthesised identity, and the refusal still fails safe.
    """
    if role not in _REFUSE_KEYS.get(action, frozenset()):
        return None
    label = display_ref(target_id, fname, locale=locale)
    return t(
        f"identity.refuse.{action}.{role}",
        locale,
        line=Safe(label),
    )


# ─────────── Recognition notes (read-only views) ──────────────── #
# * Single owner for "who is this?" copy on read-only surfaces such as
# * /check: moderation entries use refuse_message/staff_notice instead, so
# * no caller builds these lines inline. Staff and Owner are absent on
# * purpose: the profile Role line already labels them.
_PROFILE_NOTE_KINDS: frozenset[IdentityKind] = frozenset(
    {"this_bot", "self", "telegram", "anon_admin"}
)


def profile_note_for_kind(kind: IdentityKind, locale: str | None = None) -> str | None:
    """Return a recognition note for a special identity kind, or ``None``."""
    if kind not in _PROFILE_NOTE_KINDS:
        return None
    return t(f"identity.note.{kind}", locale)


async def recognition_note(
    bot: Client, executor_id: int, target_id: int, locale: str | None = None
) -> str | None:
    """Return the read-only view's recognition note without a role read.

    Only the four special kinds produce a note. Role-dependent kinds are
    already labelled by the profile's Role line, so resolving them here
    would pay for a fresh database read whose result is never displayed.
    """
    kind: IdentityKind | None
    if target_id == executor_id:
        kind = "self"
    elif target_id == (await bot_identity(bot)).id:
        kind = "this_bot"
    elif target_id == TELEGRAM_USER_ID:
        kind = "telegram"
    elif target_id == ANONYMOUS_BOT_ID:
        kind = "anon_admin"
    else:
        return None
    return profile_note_for_kind(kind, locale)


# ─────────────── Staff heads-up (action proceeds) ───────────────── #
# * For warn / unwarn / unmute / resetwarns on staff targets, the action
# * proceeds but we surface a short heads-up so the executor knows the
# * target is staff; useful when an Admin is cleaning up a stale record.


def staff_notice(
    action: str,
    ident: Identity,
    community_name: str,
    locale: str | None = None,
) -> str | None:
    """Return a heads-up line when acting on staff, or ``None`` otherwise."""
    if ident.kind not in db.users_roles.STAFF_ROLES:
        return None
    return t(
        "identity.staff.notice",
        locale,
        line=Safe(_line(ident, locale)),
        community=community_name,
        role=ident.role_label or ident.kind,
        action=action,
    )
