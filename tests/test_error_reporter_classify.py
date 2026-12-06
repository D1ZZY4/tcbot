# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Error classification: circuit labels and hints distinguish the service."""

from __future__ import annotations

import logging

import pytest
from pyrogram.errors import (
    BadRequest,
    ChatAdminRequired,
    ChatWriteForbidden,
    OffsetPeerIdInvalid,
    PeerIdInvalid,
)
from pyrogram.session.session import AuthKeyNotFound
from sqlalchemy.exc import OperationalError

from tcbot.modules.helper.pipelines.errors import classify, exceptions
from tcbot.modules.helper.pipelines.errors.exceptions import (
    AuthKeyDuplicated,
    Timedout,
)
from tcbot.modules.helper.pipelines.errors.exceptions import (
    RPCTimeout as Timeout,
)
from tcbot.utils.circuit_breaker import CircuitOpenError


def test_database_circuit_label() -> None:
    exc = CircuitOpenError("Circuit [postgres] is OPEN; call rejected.")
    assert classify._classify(exc) == "[~] PostgreSQL Circuit Open"


def test_telegram_circuit_label() -> None:
    exc = CircuitOpenError("Circuit [telegram] is OPEN; call rejected.")
    assert classify._classify(exc) == "[~] Circuit Open"


def test_database_label_case_insensitive() -> None:
    exc = CircuitOpenError("Circuit [PostgreSQL] is OPEN; call rejected.")
    assert classify._classify(exc) == "[~] PostgreSQL Circuit Open"


def test_dispatch_circuit_message_labels_telegram() -> None:
    # * The dispatch raise site spells the circuit inline without brackets.
    exc = CircuitOpenError("Telegram circuit is OPEN; call skipped.")
    assert classify._classify(exc) == "[~] Circuit Open"


def test_database_hint_distinct_and_ordered() -> None:
    database_hint = classify._action_hint("[~] PostgreSQL Circuit Open")
    telegram_hint = classify._action_hint("[~] Circuit Open")
    assert "PostgreSQL" in database_hint
    assert "Telegram" in telegram_hint
    assert database_hint != telegram_hint
    # * The database marker must sit ahead of the generic Circuit Open
    # * marker so the longer label matches the specific hint first.
    markers = [marker for marker, _ in classify._ACTION_HINTS]
    assert markers.index("PostgreSQL Circuit Open") < markers.index("Circuit Open")


def test_a_database_error_is_labelled_as_such() -> None:
    """A database failure carries the database label, not the code-bug label."""
    exc = OperationalError("SELECT 1", {}, Exception("connection refused"))
    assert classify._classify(exc) == "[DB] Database Error"


def test_builtin_timeout_is_not_labelled_as_a_telegram_failure() -> None:
    """A database or worker deadline must point at the deadline, not Telegram."""
    exc = TimeoutError("database call timed out")
    label = classify._classify(exc)
    assert label == "[~] Async Timeout"
    assert "deadline" in classify._action_hint(label).lower()
    assert "Telegram" not in label


@pytest.mark.parametrize("exc_type", [Timedout, Timeout])
def test_rpc_timeout_keeps_the_telegram_label(exc_type: type[Exception]) -> None:
    """The client's real timeout classes must not fall through to API Error.

    A locally defined stand-in used to match the old misspelled name and hid
    this defect, so the check uses the installed client's classes directly.
    """
    exc = exc_type("rpc call timed out")
    assert classify._classify(exc) == "[~] Telegram Timed Out"
    assert "retry the action" in classify._action_hint(classify._classify(exc)).lower()


def test_an_invalid_profile_button_gets_a_specific_label_and_hint() -> None:
    """A stale user-profile button is not a generic bad call argument."""
    exc = BadRequest(
        "Telegram says: [400 BUTTON_USER_INVALID] - The user_id passed to "
        "inputKeyboardButtonUserProfile is invalid!"
    )
    label = classify._classify(exc)
    assert label == "[!] Telegram User Profile Button Invalid"
    hint = classify._action_hint(label).lower()
    assert "mention" in hint
    assert "call arguments" not in hint


def test_a_stored_telegram_refusal_is_not_a_code_bug() -> None:
    """A rebuilt partial-delivery error keeps the real operator guidance.

    Queued enforcement stores the Telegram refusal as text and reconstructs
    an exception for the report. A plain RuntimeError was labelled a code bug,
    so an operator was told to fix the source instead of re-promoting the bot.
    """
    exc = RuntimeError(
        "Telegram says: [403 CHAT_WRITE_FORBIDDEN] - You don't have rights "
        'to send messages in this chat. (caused by "channels.EditBanned")'
    )
    label = classify._classify(exc)
    assert label == "[!] Telegram Chat Write Forbidden"
    hint = classify._action_hint(label).lower()
    assert "member permissions" in hint
    assert "re-promote" not in hint


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (ChatAdminRequired(), "[!] Telegram Permission Denied"),
        (ChatWriteForbidden(), "[!] Telegram Chat Write Forbidden"),
    ],
)
def test_a_missing_right_is_not_reported_as_a_bad_call(
    exc: BaseException, expected: str
) -> None:
    """An admin-right loss and a chat posting refusal keep distinct guidance."""
    label = classify._classify(exc)
    assert label == expected
    hint = classify._action_hint(label).lower()
    if isinstance(exc, ChatAdminRequired):
        assert "admin right" in hint
    else:
        assert "member permissions" in hint
    assert "call arguments" not in hint


def test_a_stored_missing_right_gets_the_same_label() -> None:
    exc = RuntimeError("Telegram says: [400 CHAT_ADMIN_REQUIRED] - not an admin")
    assert classify._classify(exc) == "[!] Telegram Permission Denied"


def test_a_target_admin_refusal_keeps_its_own_label() -> None:
    """An unrestrictable administrator is not a missing bot right."""
    live = BadRequest(
        "Telegram says: [400 USER_ADMIN_INVALID] - The target is an administrator"
    )
    stored = RuntimeError(
        "Telegram says: [400 USER_ADMIN_INVALID] - The target is an administrator"
    )

    for exc in (live, stored):
        label = classify._classify(exc)
        assert label == "[!] Telegram Target Admin Refusal"
        hint = classify._action_hint(label).lower()
        assert "administrator" in hint
        assert "re-promote" not in hint

    assert exceptions.is_permission_denial(live) is False
    assert exceptions.is_expected_telegram_refusal(live) is True


@pytest.mark.parametrize(
    "exc",
    [
        ValueError("USER_NOT_FOUND: config key missing"),
        RuntimeError("invalid config value for CHAT_NOT_FOUND setting"),
        TypeError("BOT_WAS_KICKED flag must be a bool"),
        BadRequest("USER_NOT_FOUND: config key missing"),
    ],
)
def test_a_marker_in_unrelated_text_is_not_suppressed(exc: BaseException) -> None:
    assert exceptions.is_expected_telegram_refusal(exc) is False
    assert classify._is_benign(exc) is False


@pytest.mark.parametrize(
    "text",
    [
        "Telegram says: [400 USER_NOT_FOUND] - no such user",
        "Telegram says: [403 CHAT_WRITE_FORBIDDEN] - no rights",
        "USER_NOT_FOUND",
        # * Exact ledger strings from the reported ban incidents. The cause
        # * suffix must not hide the anchored token from the severity matcher.
        "Telegram says: [400 PEER_ID_INVALID] - The peer id being used is "
        "invalid or not known yet. Make sure you meet the peer before "
        "interacting with it.",
        "Telegram says: [403 CHAT_WRITE_FORBIDDEN] - You don't have rights to "
        'send messages in this chat. (caused by "channels.EditBanned")',
    ],
)
def test_an_anchored_rpc_token_is_still_suppressed(text: str) -> None:
    assert exceptions.is_expected_telegram_refusal(RuntimeError(text)) is True
    assert exceptions.matches_expected_refusal_token(text) is True
    assert classify._is_benign(RuntimeError(text)) is True


def test_pagination_and_local_peer_miss_stay_reportable() -> None:
    assert exceptions.is_expected_telegram_refusal(OffsetPeerIdInvalid()) is False
    assert exceptions.is_expected_telegram_refusal(PeerIdInvalid()) is False


def test_benign_suppresses_connectivity_and_circuit() -> None:
    outage = OperationalError("SELECT 1", {}, Exception("connection refused"))
    assert classify._benign(outage) is True
    assert classify._benign(CircuitOpenError("Circuit [postgres] is OPEN")) is True
    assert classify._benign(CircuitOpenError("Circuit [telegram] is OPEN")) is True
    assert classify._benign(RuntimeError("bug")) is False


def test_owner_only_and_benign_filters_unchanged() -> None:
    assert classify._owner_only(classify.PollingConflictError("c")) is True
    assert classify._owner_only(OperationalError("s", {}, Exception("x"))) is False
    assert classify._benign(None) is False


def test_mtproto_auth_key_labels_operator_action() -> None:
    for exc in (AuthKeyNotFound("gone"), AuthKeyDuplicated("dup")):
        assert classify._classify(exc) == "[~] MTProto Auth Key Invalidated"
        assert "mtproto_state" in classify._action_hint(classify._classify(exc))
        assert classify._benign(exc) is False


class SessionRevoked(Exception):
    """Stand-in for the Kurigram exception, matched by type name."""


def test_revoked_session_is_an_auth_failure_not_a_code_bug() -> None:
    exc = SessionRevoked("session revoked")
    assert classify._classify(exc) == "[~] MTProto Auth Key Invalidated"
    assert "mtproto_state" in classify._action_hint(classify._classify(exc))


class _CatalogError(Exception):
    sqlstate = "3D000"


def test_invalid_catalog_is_reported_not_suppressed_as_an_outage() -> None:
    exc = OperationalError("SELECT 1", {}, _CatalogError("database does not exist"))
    assert classify._benign(exc) is False
    assert classify._classify(exc) == "[DB] Database Error"


def _record(
    message: str, name: str = "tcbot.modules.helper.decorators.tracing"
) -> logging.LogRecord:
    return logging.LogRecord(name, logging.ERROR, "test.py", 1, message, (), None)


def test_log_noise_only_matches_the_execution_tracer() -> None:
    assert classify._log_noise(_record("[cmd_x] uid=1 raised after 12.3ms")) is True
    assert classify._log_noise(_record("Worker raised after 12.3ms")) is False
    assert classify._log_noise(_record("[cmd_x] uid=1 ok (12.3ms)")) is False
    # * A genuine report whose text merely looks like a tracer line still ships.
    assert (
        classify._log_noise(
            _record("[cmd_x] uid=1 raised after 12.3ms", name="tcbot.test")
        )
        is False
    )
