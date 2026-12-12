# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Single owner for Kurigram/Telegram error types, groupings, and predicates."""

from __future__ import annotations

import re
from datetime import timedelta

from pyrogram.errors import (
    AuthKeyDuplicated,
    AuthKeyUnregistered,
    BadRequest,
    BotMethodInvalid,
    BotResponseTimeout,
    ButtonUserInvalid,
    ButtonUserPrivacyRestricted,
    ChatWriteForbidden,
    Flood,
    Forbidden,
    MsgWaitTimeout,
    RPCError,
    SessionRevoked,
    Timedout,
    Unauthorized,
    UserIsBlocked,
)
from pyrogram.errors import Timeout as RPCTimeout
from sqlalchemy.exc import (
    DBAPIError,
    InterfaceError,
    OperationalError,
    SQLAlchemyError,
)
from sqlalchemy.exc import TimeoutError as SAPoolTimeout


class PollingConflictError(RuntimeError):
    """Another process is already polling the same bot identity."""


class UnresolvableTarget(RuntimeError):
    """A numeric user id cannot be resolved to an addressable Telegram peer.

    Kurigram raises a local ``PeerIdInvalid`` when a target has no cached full
    access hash and the lookup probe cannot supply one. No group can receive
    the action, so this is a terminal outcome, not a retryable failure or a
    benign no-op. Deciding it once avoids one failed RPC per federation group.
    """


# * Error groups shared by classification, dispatch, and operator messaging.
# * All code-420 RPCs share the Flood base; only matching FloodWait missed the
# * premium, slowmode, and other flood-family errors Kurigram can surface.
RATE_LIMIT_ERRORS: tuple[type[BaseException], ...] = (Flood,)
TELEGRAM_TIMEOUT_ERRORS: tuple[type[BaseException], ...] = (
    Timedout,
    RPCTimeout,
    MsgWaitTimeout,
    BotResponseTimeout,
)
TRANSPORT_TIMEOUT_ERRORS: tuple[type[BaseException], ...] = (
    TimeoutError,
    Timedout,
    RPCTimeout,
)
API_REFUSAL_ERRORS: tuple[type[BaseException], ...] = (BadRequest, Forbidden)
OWNER_ONLY_ERRORS: tuple[type[BaseException], ...] = (
    PollingConflictError,
    Unauthorized,
)
MTPROTO_AUTH_TYPE_NAMES: tuple[str, ...] = (
    "AuthKeyDuplicated",
    "AuthKeyNotFound",
    "AuthKeyUnregistered",
    "SessionRevoked",
)


_INVALID_BUTTON_USER_MARKERS: tuple[str, ...] = (
    "button_user_invalid",
    "buttonuserinvalid",
    "button_user_privacy_restricted",
    "buttonuserprivacyrestricted",
)


def is_invalid_button_user(exc: object) -> bool:
    """Return True for a stale or privacy-restricted user-profile button.

    Kurigram 2.2.28 exposes separate 400 classes for ``BUTTON_USER_INVALID``
    and ``BUTTON_USER_PRIVACY_RESTRICTED``. Durable records rebuild the
    refusal as text, so the marker check stays as a fallback.
    """
    if exc is None:
        return False
    if isinstance(exc, (ButtonUserInvalid, ButtonUserPrivacyRestricted)):
        return True
    text = str(exc).lower()
    return any(marker in text for marker in _INVALID_BUTTON_USER_MARKERS)


def is_bad_request(exc: object) -> bool:
    """Return True for a Telegram bad-request refusal."""
    return isinstance(exc, BadRequest)


def is_forbidden(exc: object) -> bool:
    """Return True for a Telegram forbidden refusal."""
    return isinstance(exc, Forbidden)


def is_rate_limit(exc: object) -> bool:
    """Return True for a Telegram flood-wait rate limit."""
    return isinstance(exc, RATE_LIMIT_ERRORS)


def is_telegram_timeout(exc: object) -> bool:
    """Match Kurigram's RPC timeout without claiming builtin timeouts.

    Python 3.11 made ``asyncio.TimeoutError`` an alias of the builtin, so an
    ``isinstance(exc, TimeoutError)`` branch would label database and worker
    deadlines as Telegram failures. Match the client's RPC timeout classes
    directly.
    """
    return isinstance(exc, TELEGRAM_TIMEOUT_ERRORS)


def is_api_refusal(exc: object) -> bool:
    """Return True for a service answer that proves the transport is healthy."""
    return isinstance(exc, API_REFUSAL_ERRORS)


def is_unauthorized(exc: object) -> bool:
    """Return True for an invalid or revoked bot token."""
    return isinstance(exc, Unauthorized)


# * Normalized RPC names for refusals no retry can fix: the bot lost a right
# * or the membership the operation needs. Kurigram maps some of these to
# * 400 BadRequest and some to 403 Forbidden, so matching on the class alone
# * would split one operator-facing condition across two labels.
PERMISSION_DENIAL_MARKERS: tuple[str, ...] = (
    "CHATADMINREQUIRED",
    "NOTENOUGHRIGHTS",
    "RIGHTFORBIDDEN",
)
# * A chat-level posting refusal has its own label, so it is matched
# * separately from the missing-right markers above.
CHAT_WRITE_FORBIDDEN_MARKER: str = "CHATWRITEFORBIDDEN"
_TARGET_ADMIN_MARKER: str = "USERADMININVALID"


def matches_permission_denial(normalized_upper: str) -> bool:
    """Return True when normalized text carries a permission-denial marker.

    Single owner for the marker match: the live exception predicate and the
    stored-text classifier both read this tuple, so a new refusal code cannot
    land in one and be missed by the other.
    """
    return any(
        marker in normalized_upper
        for marker in (*PERMISSION_DENIAL_MARKERS, CHAT_WRITE_FORBIDDEN_MARKER)
    )


def is_permission_denial(exc: object) -> bool:
    """Return True for a Telegram refusal caused by missing rights."""
    if not is_api_refusal(exc):
        return False
    text = "".join(ch for ch in str(exc).upper() if ch.isalnum())
    return matches_permission_denial(text)


def is_target_admin_refusal(exc: object) -> bool:
    """Return True when Telegram refuses because the target is an admin.

    This is a target-state refusal, not a missing bot right: re-promoting the
    bot cannot make an administrator restrictable. It stays an expected
    operational refusal, but it must not borrow the permission-denial label.
    """
    if not is_api_refusal(exc):
        return False
    text = "".join(ch for ch in str(exc).upper() if ch.isalnum())
    return _TARGET_ADMIN_MARKER in text


# * One owner for "is this an expected operational refusal" so the error
# * reporter and the enforcement classifier cannot disagree. Pagination and
# * raw-free local peer misses carry PEER_ID_INVALID in their text but are
# * code incidents, not expected group outcomes.
_EXPECTED_REFUSAL_TYPES: tuple[type[BaseException], ...] = (
    UnresolvableTarget,
    UserIsBlocked,
    BotMethodInvalid,
    ChatWriteForbidden,
)
_EXPECTED_REFUSAL_MARKERS: tuple[str, ...] = (
    "CHATADMINREQUIRED",
    "CHATWRITEFORBIDDEN",
    "RIGHTFORBIDDEN",
    "NOTENOUGHRIGHTS",
    "USERADMININVALID",
    "BANNEDRIGHTSINVALID",
    "CHANNELPRIVATE",
    "CHANNELINVALID",
    "BOTWASKICKED",
    "BOTISNOTAMEMBER",
    "PEERIDINVALID",
    "USERNOTPARTICIPANT",
    "USERNOTFOUND",
    "USERIDINVALID",
    "CHATNOTFOUND",
    "PARTICIPANTIDINVALID",
    "INPUTUSERDEACTIVATED",
    "USERISBOT",
    "USERISANONYMOUS",
    # * A stale or already-answered callback query has no live answer slot.
    # * That is a benign lifecycle outcome, not a code incident.
    "QUERYIDINVALID",
)


_RPC_TOKEN_RE = re.compile(r"\[\s*\d{3}\s+([A-Z][A-Z0-9_]*)\s*\]")
_EXPECTED_REFUSAL_TOKENS = frozenset(_EXPECTED_REFUSAL_MARKERS)


def matches_expected_refusal_token(text: str | None) -> bool:
    """Match an anchored RPC token or an exact whole refusal code.

    Plain ledger details and ordinary exceptions that merely mention a
    marker in prose must not be suppressed as operational refusals.
    """
    if not text:
        return False
    token = _RPC_TOKEN_RE.search(text)
    if token is not None:
        return "".join(ch for ch in token.group(1) if ch.isalnum()) in (
            _EXPECTED_REFUSAL_TOKENS
        )
    return "".join(ch for ch in text.strip().upper() if ch.isalnum()) in (
        _EXPECTED_REFUSAL_TOKENS
    )


def is_local_peer_miss_or_pagination(exc: object) -> bool:
    """Return True for a peer error that is a code incident, not a refusal.

    A raw-free ``PeerIdInvalid`` means no request reached Telegram; an
    ``OffsetPeerIdInvalid`` is a pagination argument bug. Both contain a peer
    marker in their text, so one type-aware owner settles every classifier.
    """
    if not isinstance(exc, BaseException):
        return False
    if type(exc).__name__ == "OffsetPeerIdInvalid":
        return True
    return type(exc).__name__ == "PeerIdInvalid" and getattr(exc, "raw", None) is None


def is_expected_telegram_refusal(exc: object) -> bool:
    """Return True for a refusal no code change or retry can fix.

    This is the single predicate the error reporter uses to keep expected
    group outcomes out of the incident channel while the ledger and user
    summaries still show them. A bare local ``PeerIdInvalid`` is excluded:
    no request reached Telegram, so it is a defect, not a no-op.
    """
    if not isinstance(exc, BaseException):
        return False
    if is_local_peer_miss_or_pagination(exc):
        return False
    if isinstance(exc, _EXPECTED_REFUSAL_TYPES):
        return True
    return matches_expected_refusal_token(str(exc))


# * A user who never started the bot, blocked it, or cannot receive its
# * messages is an expected DM outcome, not a missing chat admin right.
_USER_UNREACHABLE_TYPES: tuple[type[BaseException], ...] = (
    UserIsBlocked,
    BotMethodInvalid,
    ChatWriteForbidden,
)


def is_user_unreachable(exc: object) -> bool:
    """Return True when a direct message cannot reach its target user."""
    if exc is None:
        return False
    if isinstance(exc, _USER_UNREACHABLE_TYPES):
        return True
    text = "".join(ch for ch in str(exc).upper() if ch.isalnum())
    return any(
        marker in text
        for marker in ("USERISBLOCKED", "BOTMETHODINVALID", "CHATWRITEFORBIDDEN")
    )


# * A hostile or extreme server value must not pin a durable row beyond a day;
# * the worker still retries on the next tick after that ceiling.
_MAX_FLOOD_WAIT_S: int = 24 * 60 * 60


def flood_wait_delay(exc: object) -> timedelta | None:
    """Return the bounded delay Telegram asked for, or None for other errors.

    Kurigram's code-420 family carries the wait on the ``seconds``
    property. Only that property is trusted: sibling classes such as
    ``PremiumSubActiveUntil`` expose a timestamp through ``value`` instead,
    and reading it as a duration would invent a day-long wait. A durable
    worker must schedule its next attempt after that deadline instead of
    retrying on a fixed, shorter interval.
    """
    if not is_rate_limit(exc):
        return None
    seconds = getattr(exc, "seconds", None)
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return None
    if seconds <= 0:
        return None
    return timedelta(seconds=min(int(seconds), _MAX_FLOOD_WAIT_S))


def is_rpc_error(exc: object) -> bool:
    """Return True for any Kurigram RPC error."""
    return isinstance(exc, RPCError)


def is_owner_only(exc: object) -> bool:
    """Return True for errors that must only reach the owner DM."""
    return isinstance(exc, OWNER_ONLY_ERRORS)


def is_mtproto_auth_error(exc: object) -> bool:
    """Return True for a dead MTProto session reported by Telegram."""
    return type(exc).__name__ in MTPROTO_AUTH_TYPE_NAMES


def is_auth_key_duplicated(exc: object) -> bool:
    """Check whether *exc* is Telegram's 406 AUTH_KEY_DUPLICATED."""
    return isinstance(exc, AuthKeyDuplicated)


def is_auth_key_not_found(exc: object) -> bool:
    """Check whether *exc* is Telegram's transport 404 AUTH_KEY_NOT_FOUND.

    Kurigram raises this from the session receive worker when the server
    reports the auth key is gone. It is a ``TransportError`` subclass, not
    an ``RPCError``, so it is detected in its own module.
    """
    try:
        from pyrogram.session.session import AuthKeyNotFound  # noqa: PLC0415
    except ImportError:
        return type(exc).__name__ == "AuthKeyNotFound"
    return isinstance(exc, AuthKeyNotFound)


# * Database exception predicates. These are pure functions of SQLAlchemy
# * exception types, so they live in this leaf module: the error classifier
# * and the database engine both consume them, and the database layer must
# * stay above this one. SQLSTATEs that prove the server answered and
# * refused the statement are not connection failures.
_NON_CONNECTION_SQLSTATES: frozenset[str] = frozenset(
    {
        "40001",  # serialization_failure
        "40P01",  # deadlock_detected
        "55P03",  # lock_not_available
        "57014",  # query_canceled (statement timeout)
        "3D000",  # invalid_catalog_name
        "28000",  # invalid_authorization_specification
        "28P01",  # invalid_password
    }
)


def is_connection_error(exc: BaseException) -> bool:
    """Return True when the database link itself failed.

    A dropped connection, a refused socket, or a driver timeout is a
    connection failure. A constraint violation or a syntax error is not:
    the server answered, so the statement was wrong and retrying it
    would fail the same way. A server-side cancellation or lock refusal
    also proves the link is healthy, so it is not counted here.
    """
    orig = getattr(exc, "orig", None)
    sqlstate = str(getattr(orig, "sqlstate", "") or getattr(orig, "pgcode", "") or "")
    if sqlstate in _NON_CONNECTION_SQLSTATES:
        return False
    if isinstance(exc, (OperationalError, InterfaceError)):
        return True
    if isinstance(exc, DBAPIError):
        if orig is not None and isinstance(orig, (ConnectionError, TimeoutError)):
            return True
        if getattr(exc, "connection_invalidated", False):
            return True
    return False


def is_pool_timeout(exc: BaseException) -> bool:
    """Return True when the connection pool ran out before the timeout.

    The pool ran out, not the database: the server is reachable but every
    connection was busy. SQLAlchemy raises its own ``TimeoutError`` for
    this, which inherits from ``SQLAlchemyError`` alone, so the builtin
    ``TimeoutError`` check misses it.
    """
    return isinstance(exc, SAPoolTimeout)


def is_database_error(exc: BaseException) -> bool:
    """Return True when the exception was raised by the database layer."""
    return isinstance(exc, SQLAlchemyError)


def is_session_revoked(exc: object) -> bool:
    """Check whether Telegram no longer accepts the stored auth key.

    ``SESSION_REVOKED`` means another client terminated the session and
    ``AUTH_KEY_UNREGISTERED`` means Telegram has no record of the key. Both
    are recoverable by a fresh bot-token login, unlike a duplication.
    """
    return isinstance(exc, (SessionRevoked, AuthKeyUnregistered))


def is_global_auth_death(exc: object) -> bool:
    """Return True when the shared MTProto session itself is dead.

    Every delivery rides the one bot session, so any 401 subclass
    (revoked, unregistered, invalid), a duplicated auth key, or a
    transport auth-key-not-found means the session as a whole cannot
    proceed: parking plus deferral is the path, never per-target
    terminal failure or attempt burn. ``FrozenMethodInvalid`` is
    excluded: a frozen account is an operator action, not a dead key.
    The type-name match covers errors rebuilt from stored records,
    whose class identity did not survive serialization.
    """
    return (
        isinstance(exc, (Unauthorized, AuthKeyDuplicated))
        or is_auth_key_not_found(exc)
        or is_mtproto_auth_error(exc)
    )


__all__ = [
    "API_REFUSAL_ERRORS",
    "CHAT_WRITE_FORBIDDEN_MARKER",
    "MTPROTO_AUTH_TYPE_NAMES",
    "OWNER_ONLY_ERRORS",
    "PERMISSION_DENIAL_MARKERS",
    "RATE_LIMIT_ERRORS",
    "TELEGRAM_TIMEOUT_ERRORS",
    "TRANSPORT_TIMEOUT_ERRORS",
    "PollingConflictError",
    "UnresolvableTarget",
    "flood_wait_delay",
    "is_api_refusal",
    "is_auth_key_duplicated",
    "is_auth_key_not_found",
    "is_bad_request",
    "is_connection_error",
    "is_database_error",
    "is_expected_telegram_refusal",
    "is_forbidden",
    "is_global_auth_death",
    "is_invalid_button_user",
    "is_mtproto_auth_error",
    "is_owner_only",
    "is_permission_denial",
    "is_pool_timeout",
    "is_rate_limit",
    "is_rpc_error",
    "is_session_revoked",
    "is_target_admin_refusal",
    "is_telegram_timeout",
    "is_unauthorized",
    "is_user_unreachable",
    "matches_expected_refusal_token",
    "matches_permission_denial",
]
