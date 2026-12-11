# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Enforcement worker: queued expiry revokes reach Telegram."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pyrogram import raw
from pyrogram.errors import BadRequest, PeerIdInvalid
from pyrogram.raw.types import RpcError

from tcbot import database as db
from tcbot.database import moderation_delivery, moderation_delivery_report
from tcbot.utils import circuit_breaker as _cb
from tcbot.workers.enforcement import core as enforcement
from tcbot.workers.enforcement import reporting


def _failed_target(detail: str, *, kind: str = "") -> dict[str, object]:
    """Build the ledger row shape the shared reporter classifies."""
    return {"last_error_detail": detail, "last_error_kind": kind}


@pytest.fixture(autouse=True)
def _target_is_not_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make stored runs in these tests concern ordinary users, not the Owner."""

    async def _is_owner(_user_id: int, *, fresh: bool = False) -> bool:
        _ = fresh
        return False

    monkeypatch.setattr(db.users_roles, "is_owner", _is_owner)

    async def _no_role(_user_id: int, *, fresh: bool = False) -> str | None:
        _ = fresh
        return None

    monkeypatch.setattr(db.users_roles, "get_effective_role", _no_role)

    async def _no_demote(*args: Any, **kwargs: Any) -> str | None:
        return None

    monkeypatch.setattr(enforcement, "demote_before_enforcement", _no_demote)


class _FakeBot:
    def __init__(self) -> None:
        self.unbanned: list[tuple[int, int]] = []
        self.banned: list[tuple[int, int]] = []
        self.restricted: list[tuple[int, int, Any]] = []
        self.restrict_until: list[Any] = []
        self.raw_queries: list[Any] = []
        self.peers: dict[int, Any] = {}

    async def resolve_peer(self, chat_id: int) -> Any:
        """Return the chat peer; unknown ids stay basic groups by default."""
        return self.peers.get(chat_id, raw.types.InputPeerChat(chat_id=chat_id))

    async def invoke(self, query: Any) -> Any:
        """Capture raw MTProto calls without contacting Telegram."""
        self.raw_queries.append(query)
        return None

    async def ban_chat_member(self, chat_id: int, user_id: int) -> None:
        self.banned.append((chat_id, user_id))

    async def unban_chat_member(self, chat_id: int, user_id: int) -> None:
        self.unbanned.append((chat_id, user_id))

    async def restrict_chat_member(
        self, chat_id: int, user_id: int, permissions: Any, **kwargs: Any
    ) -> None:
        self.restricted.append((chat_id, user_id, permissions))
        self.restrict_until.append(kwargs.get("until_date"))


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    *,
    action_type: str = "ban",
    action_status: str = "expired",
    result: object = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {"completed": []}

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "revoke"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": action_type,
            "action_status": action_status,
            "operation": "revoke",
        }

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        return [{"id": 3, "chat_id": -100, "attempt_count": 0}]

    async def _complete(target_id: int, **kwargs: Any) -> None:
        record["completed"].append((target_id, kwargs))

    async def _fan_out(coros: Any, **_kwargs: Any) -> list[object]:
        for coro in coros:
            if result is None:
                await coro
            else:
                coro.close()
        return [result]

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "complete_target", _complete)
    monkeypatch.setattr(enforcement, "fan_out", _fan_out)
    return record


def test_an_expired_ban_is_lifted(monkeypatch: pytest.MonkeyPatch) -> None:
    record = _wire(monkeypatch)
    bot = _FakeBot()

    asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]

    assert bot.unbanned == [(-100, 9)]
    assert record["completed"] == [
        (3, {"expected_attempt": 0, "status": "succeeded", "outcome": "succeeded"})
    ]


def test_an_active_ban_apply_is_delivered(monkeypatch: pytest.MonkeyPatch) -> None:
    """An apply run bans the target in every claimed chat."""
    completed: list[tuple[int, dict[str, Any]]] = []

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "apply"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "active",
            "operation": "apply",
            "expires_at": None,
        }

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        return [{"id": 3, "chat_id": -100, "attempt_count": 0}]

    async def _complete(target_id: int, **kwargs: Any) -> None:
        completed.append((target_id, kwargs))

    async def _fan_out(coros: Any, **_kwargs: Any) -> list[object]:
        for coro in coros:
            await coro
        return [None]

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "complete_target", _complete)
    monkeypatch.setattr(enforcement, "fan_out", _fan_out)
    bot = _FakeBot()

    asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]

    assert bot.banned == [(-100, 9)]
    assert completed == [
        (3, {"expected_attempt": 0, "status": "succeeded", "outcome": "succeeded"})
    ]


def test_an_unresolvable_target_is_cancelled_before_any_group_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One failed lookup must not become one failed RPC in every group."""
    claimed: list[int] = []
    cancelled: list[tuple[int, str]] = []

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "apply"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "active",
            "operation": "apply",
            "expires_at": None,
        }

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        claimed.append(run_id)
        return [{"id": 3, "chat_id": -100, "attempt_count": 0}]

    async def _cancel(
        run_id: int, *, error_detail: str = "", expected: bool = False
    ) -> None:
        cancelled.append((run_id, error_detail))

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "cancel_run", _cancel)

    bot = _FakeBot()

    async def _local_miss(_user_id: int) -> None:
        raise PeerIdInvalid()

    bot.resolve_peer = _local_miss  # type: ignore[method-assign]

    asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]

    assert claimed == []
    assert bot.banned == []
    assert len(cancelled) == 1
    assert "cannot resolve target user 9" in cancelled[0][1]


def test_a_server_peer_refusal_at_preflight_cancels_without_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real Telegram peer refusal is terminal, not an ERROR + requeue loop."""
    claimed: list[int] = []
    cancelled: list[str] = []

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "apply"}]

    async def _load(_run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "active",
            "operation": "apply",
            "expires_at": None,
        }

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        claimed.append(run_id)
        return []

    async def _cancel(
        run_id: int, *, error_detail: str = "", expected: bool = False
    ) -> None:
        cancelled.append(error_detail)

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _noop)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "cancel_run", _cancel)

    bot = _FakeBot()

    async def _server_miss(_user_id: int) -> None:
        raise PeerIdInvalid(
            raw_error=RpcError(error_code=400, error_message="PEER_ID_INVALID")
        )

    bot.resolve_peer = _server_miss  # type: ignore[method-assign]

    asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]

    assert claimed == []
    assert bot.banned == []
    assert len(cancelled) == 1
    assert "PEER_ID_INVALID" in cancelled[0]


def test_partial_durable_delivery_reaches_the_error_channel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A rights refusal is visible but is not an operator error incident."""
    with caplog.at_level(
        logging.WARNING,
        logger="tcbot.workers.enforcement",
    ):
        reporting.report_partial_failure(
            action="Mute",
            target_id=9,
            failed=2,
            total=5,
            run_id=77,
            failed_targets=[_failed_target("CHAT_ADMIN_REQUIRED")],
        )
    assert "2/5" in caplog.text
    assert "CHAT_ADMIN_REQUIRED" in caplog.text
    assert all(record.levelno < logging.ERROR for record in caplog.records)


def test_an_unexpected_partial_delivery_reaches_the_error_channel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failure no classifier explains still ships an ERROR report."""
    with caplog.at_level(
        logging.ERROR,
        logger="tcbot.workers.enforcement",
    ):
        reporting.report_partial_failure(
            action="Mute",
            target_id=9,
            failed=2,
            total=5,
            run_id=77,
            failed_targets=[_failed_target("an unexplained storage failure")],
        )
    assert "2/5" in caplog.text
    assert "an unexplained storage failure" in caplog.text
    assert any(record.levelno == logging.ERROR for record in caplog.records)


def test_a_mixed_run_keeps_the_unexpected_failure_reportable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One genuine bug beside an ordinary rights loss must not be downgraded."""
    with caplog.at_level(
        logging.WARNING,
        logger="tcbot.workers.enforcement",
    ):
        reporting.report_partial_failure(
            action="Ban",
            target_id=9,
            failed=2,
            total=18,
            run_id=77,
            failed_targets=[
                _failed_target("CHAT_ADMIN_REQUIRED"),
                _failed_target("an unexpected storage failure"),
            ],
        )
    assert any(record.levelno == logging.ERROR for record in caplog.records)
    assert "an unexpected storage failure" in caplog.text


def test_all_expected_refusals_stay_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(
        logging.WARNING,
        logger="tcbot.workers.enforcement",
    ):
        reporting.report_partial_failure(
            action="Ban",
            target_id=9,
            failed=2,
            total=18,
            run_id=77,
            failed_targets=[
                _failed_target("CHAT_ADMIN_REQUIRED"),
                _failed_target("CHAT_WRITE_FORBIDDEN"),
            ],
        )
    assert all(record.levelno < logging.ERROR for record in caplog.records)


# * Bare-token fixtures cannot catch a regression in the anchored RPC matcher.
# * These are the exact ledger strings behind the two reported ban incidents.
_PEER_ID_REFUSAL = (
    "Telegram says: [400 PEER_ID_INVALID] - The peer id being used is invalid "
    "or not known yet. Make sure you meet the peer before interacting with it."
)
_CHAT_WRITE_REFUSAL = (
    "Telegram says: [403 CHAT_WRITE_FORBIDDEN] - You don't have rights to send "
    'messages in this chat. (caused by "channels.EditBanned")'
)


def test_a_stored_peer_refusal_stays_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A full [400 PEER_ID_INVALID] ledger detail is an expected refusal."""
    with caplog.at_level(
        logging.WARNING,
        logger="tcbot.workers.enforcement",
    ):
        reporting.report_partial_failure(
            action="Ban",
            target_id=9,
            failed=18,
            total=18,
            run_id=44,
            failed_targets=[_failed_target(_PEER_ID_REFUSAL)] * 18,
        )
    assert all(record.levelno < logging.ERROR for record in caplog.records)
    assert "18/18" in caplog.text
    assert "PEER_ID_INVALID" in caplog.text


def test_a_stored_chat_write_refusal_stays_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A 403 refusal with an EditBanned cause must not page operators."""
    with caplog.at_level(
        logging.WARNING,
        logger="tcbot.workers.enforcement",
    ):
        reporting.report_partial_failure(
            action="Ban",
            target_id=9,
            failed=2,
            total=18,
            run_id=45,
            failed_targets=[_failed_target(_CHAT_WRITE_REFUSAL)] * 2,
        )
    assert all(record.levelno < logging.ERROR for record in caplog.records)
    assert "2/18" in caplog.text
    assert "CHAT_WRITE_FORBIDDEN" in caplog.text


def test_both_stored_refusals_in_one_run_stay_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Mixing two real refusal shapes keeps the whole run non-incident."""
    with caplog.at_level(
        logging.WARNING,
        logger="tcbot.workers.enforcement",
    ):
        reporting.report_partial_failure(
            action="Ban",
            target_id=9,
            failed=2,
            total=18,
            run_id=46,
            failed_targets=[
                _failed_target(_PEER_ID_REFUSAL),
                _failed_target(_CHAT_WRITE_REFUSAL),
            ],
        )
    assert all(record.levelno < logging.ERROR for record in caplog.records)


def test_a_stored_refusal_beside_a_code_bug_is_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A real failure beside an expected refusal must still ship an ERROR."""
    with caplog.at_level(
        logging.WARNING,
        logger="tcbot.workers.enforcement",
    ):
        reporting.report_partial_failure(
            action="Ban",
            target_id=9,
            failed=2,
            total=18,
            run_id=47,
            failed_targets=[
                _failed_target(_PEER_ID_REFUSAL),
                _failed_target("an unexpected storage failure"),
            ],
        )
    assert any(record.levelno == logging.ERROR for record in caplog.records)
    assert "an unexpected storage failure" in caplog.text


def test_a_terminal_local_miss_stays_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A stored permanent miss stays quiet even without a three-digit code."""
    detail = (
        "Telegram cannot resolve target user 9 to an addressable peer: "
        "Telegram says: [None PEER_ID_INVALID] - The peer id being used is invalid."
    )
    with caplog.at_level(
        logging.WARNING,
        logger="tcbot.workers.enforcement",
    ):
        reporting.report_partial_failure(
            action="Ban",
            target_id=9,
            failed=1,
            total=18,
            run_id=48,
            failed_targets=[_failed_target(detail, kind="expected_cancel")],
        )
    assert all(record.levelno < logging.ERROR for record in caplog.records)


def test_an_internal_cancellation_is_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A defect that cancelled a run must still reach the error channel."""
    with caplog.at_level(
        logging.WARNING,
        logger="tcbot.workers.enforcement",
    ):
        reporting.report_partial_failure(
            action="Ban",
            target_id=9,
            failed=1,
            total=18,
            run_id=50,
            failed_targets=[
                _failed_target("the action carries no target", kind="cancelled")
            ],
        )
    assert any(record.levelno == logging.ERROR for record in caplog.records)


def test_a_permanent_failure_cannot_hide_a_code_bug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The stored kind downgrades a refusal, never an unexplained failure."""
    with caplog.at_level(
        logging.WARNING,
        logger="tcbot.workers.enforcement",
    ):
        reporting.report_partial_failure(
            action="Ban",
            target_id=9,
            failed=2,
            total=18,
            run_id=49,
            failed_targets=[
                _failed_target("CHAT_WRITE_FORBIDDEN", kind="permanent"),
                _failed_target("an unexpected storage failure", kind="RuntimeError"),
            ],
        )
    assert any(record.levelno == logging.ERROR for record in caplog.records)
    assert "an unexpected storage failure" in caplog.text


def test_a_fully_delivered_run_is_not_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(
        logging.ERROR,
        logger="tcbot.workers.enforcement",
    ):
        reporting.report_partial_failure(
            action="Ban",
            target_id=9,
            failed=0,
            total=5,
            run_id=77,
            failed_targets=[],
        )
    assert caplog.text == ""


def test_a_deferred_ban_demotes_a_staff_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A queued apply strips a role gained after the decision was filed."""
    demoted: list[tuple[int, str]] = []

    async def _demote(
        bot: Any,
        target_id: int,
        target_fname: str,
        *,
        trigger: str,
        **kwargs: Any,
    ) -> str | None:
        demoted.append((target_id, trigger))
        return "admin"

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "apply"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "active",
            "operation": "apply",
            "expires_at": None,
        }

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        return [{"id": 3, "chat_id": -100, "attempt_count": 0}]

    async def _complete(target_id: int, **kwargs: Any) -> None:
        return None

    async def _fan_out(coros: Any, **_kwargs: Any) -> list[object]:
        for coro in coros:
            await coro
        return [None]

    monkeypatch.setattr(enforcement, "demote_before_enforcement", _demote)
    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "complete_target", _complete)
    monkeypatch.setattr(enforcement, "fan_out", _fan_out)
    bot = _FakeBot()

    asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]

    assert demoted == [(9, "ban")]
    assert bot.banned == [(-100, 9)]


def test_a_deferred_ban_without_a_deliverable_target_keeps_the_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run whose groups all disconnected must not strip the target's role."""
    demoted: list[int] = []

    async def _demote(*args: Any, **kwargs: Any) -> str | None:
        demoted.append(1)
        return "admin"

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "apply"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "active",
            "operation": "apply",
            "expires_at": None,
            "has_claimable_target": False,
        }

    async def _no_target(*args: Any, **kwargs: Any) -> list[dict[str, object]]:
        return []

    async def _empty_run(run_id: int) -> None:
        return None

    async def _has_deliverable(run_id: int) -> bool:
        return True

    monkeypatch.setattr(enforcement, "demote_before_enforcement", _demote)
    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _no_target)
    monkeypatch.setattr(moderation_delivery, "complete_empty_run", _empty_run)
    monkeypatch.setattr(moderation_delivery, "has_deliverable_target", _has_deliverable)
    bot = _FakeBot()

    asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]

    assert demoted == []
    assert bot.banned == []


@pytest.mark.asyncio
async def test_a_deferred_apply_cancels_when_the_target_became_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late promotion to Owner still refuses the queued enforcement."""
    cancelled: list[str] = []

    async def _demote(*args: Any, **kwargs: Any) -> str:
        return "owner"

    async def _claim_run(run_id: int) -> dict[str, object] | None:
        return {"id": 1, "action_id": 2, "operation": "apply"}

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "mute",
            "action_status": "active",
            "operation": "apply",
            "expires_at": None,
        }

    async def _no_target(*args: Any, **kwargs: Any) -> list[dict[str, object]]:
        raise AssertionError("no enforcement target may be claimed")

    async def _cancel(
        run_id: int, *, error_detail: str, expected: bool = False
    ) -> None:
        cancelled.append(error_detail)

    monkeypatch.setattr(enforcement, "demote_before_enforcement", _demote)
    monkeypatch.setattr(moderation_delivery, "claim_run", _claim_run)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _no_target)
    monkeypatch.setattr(moderation_delivery, "cancel_run", _cancel)

    bot = _FakeBot()
    await enforcement.deliver_queued_run(bot, 1)  # type: ignore[arg-type]

    assert bot.restricted == []
    assert len(cancelled) == 1
    assert "Owner" in cancelled[0]


@pytest.mark.asyncio
async def test_a_target_promoted_to_owner_is_not_enforced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored apply run refuses a now-protected target before any claim."""
    cancelled: list[tuple[int, str]] = []

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_run(run_id: int) -> dict[str, object] | None:
        return {"id": 1, "action_id": 2, "operation": "apply"}

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "active",
            "operation": "apply",
            "expires_at": None,
        }

    async def _no_target(*args: Any, **kwargs: Any) -> list[dict[str, object]]:
        raise AssertionError("no enforcement target may be claimed")

    async def _cancel(
        run_id: int, *, error_detail: str, expected: bool = False
    ) -> None:
        cancelled.append((run_id, error_detail))

    async def _owner(_user_id: int, *, fresh: bool = False) -> bool:
        assert fresh is True
        return True

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_run", _claim_run)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _no_target)
    monkeypatch.setattr(moderation_delivery, "cancel_run", _cancel)
    monkeypatch.setattr(db.users_roles, "is_owner", _owner)

    bot = _FakeBot()
    await enforcement.deliver_queued_run(bot, 1)  # type: ignore[arg-type]

    assert bot.banned == []
    assert bot.restricted == []
    assert len(cancelled) == 1
    assert "Owner" in cancelled[0][1]


@pytest.mark.asyncio
async def test_an_unresolved_role_defers_the_apply_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed role read must fail closed without losing the durable run."""
    deferred: list[int] = []

    async def _claim_run(run_id: int) -> dict[str, object] | None:
        return {"id": 1, "action_id": 2, "operation": "apply"}

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "active",
            "operation": "apply",
            "expires_at": None,
        }

    async def _no_target(*args: Any, **kwargs: Any) -> list[dict[str, object]]:
        raise AssertionError("no enforcement target may be claimed")

    async def _defer(run_ids: list[int]) -> int:
        deferred.extend(run_ids)
        return len(run_ids)

    async def _broken_role(_user_id: int, *, fresh: bool = False) -> bool:
        raise RuntimeError("role store unavailable")

    monkeypatch.setattr(moderation_delivery, "claim_run", _claim_run)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _no_target)
    monkeypatch.setattr(moderation_delivery, "defer_runs", _defer)
    monkeypatch.setattr(db.users_roles, "is_owner", _broken_role)

    bot = _FakeBot()
    await enforcement.deliver_queued_run(bot, 1)  # type: ignore[arg-type]

    assert bot.banned == []
    assert deferred == [1]


def _wire_apply(
    monkeypatch: pytest.MonkeyPatch, *, origin: str, results: list[object]
) -> tuple[list[tuple[int, list[int]]], list[Any]]:
    """Stub an apply run and capture warn cleanup for its landed chats."""
    cleared: list[tuple[int, list[int]]] = []
    completed: list[Any] = []

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "apply"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "active",
            "action_origin": origin,
            "operation": "apply",
            "expires_at": None,
        }

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        return [
            {"id": 3, "chat_id": -100, "attempt_count": 0},
            {"id": 4, "chat_id": -200, "attempt_count": 0},
        ]

    async def _complete(target_id: int, **kwargs: Any) -> None:
        completed.append((target_id, kwargs))

    async def _clear(user_id: int, chat_ids: Any) -> int:
        cleared.append((user_id, list(chat_ids)))
        return len(chat_ids)

    async def _fan_out(coros: Any, **_kwargs: Any) -> list[object]:
        for coro, result in zip(coros, results, strict=True):
            if result is None:
                await coro
            else:
                coro.close()
        return list(results)

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "complete_target", _complete)
    monkeypatch.setattr(db.warns_db, "clear_warns_for_chats", _clear)
    monkeypatch.setattr(enforcement, "fan_out", _fan_out)
    return cleared, completed


def test_automated_ban_apply_clears_warns_for_landed_chats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deferred threshold ban clears each chat as Telegram accepts it."""
    cleared, _ = _wire_apply(
        monkeypatch, origin="automated", results=[None, RuntimeError("network down")]
    )

    asyncio.run(enforcement.run_once(_FakeBot()))  # type: ignore[arg-type]

    assert cleared == [(9, [-100])]


def test_a_manual_ban_apply_does_not_clear_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a warn-threshold ban owns the corresponding warning cleanup."""
    cleared, _ = _wire_apply(monkeypatch, origin="manual", results=[None, None])

    asyncio.run(enforcement.run_once(_FakeBot()))  # type: ignore[arg-type]

    assert cleared == []


def test_an_active_mute_apply_keeps_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An apply run restricts the chat until the stored decision expiry."""
    deadline = datetime.now(UTC) + timedelta(hours=1)

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "apply"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "mute",
            "action_status": "active",
            "operation": "apply",
            "expires_at": deadline,
            "server_now": datetime.now(UTC),
        }

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        return [{"id": 3, "chat_id": -100, "attempt_count": 0}]

    async def _complete(target_id: int, **kwargs: Any) -> None:
        return None

    async def _fan_out(coros: Any, **_kwargs: Any) -> list[object]:
        for coro in coros:
            await coro
        return [None]

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "complete_target", _complete)
    monkeypatch.setattr(enforcement, "fan_out", _fan_out)
    bot = _FakeBot()

    asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]

    assert len(bot.restricted) == 1
    assert bot.restricted[0][2].can_send_messages is False
    assert bot.restrict_until == [deadline]


def test_an_apply_that_outlived_its_deadline_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delayed apply must not restrict a target past the stored deadline."""
    cancelled: list[int] = []
    claimed: list[int] = []
    deadline = datetime.now(UTC) - timedelta(minutes=1)

    async def _report(run_id: int) -> dict[str, object]:
        return {}

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "apply"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "mute",
            "action_status": "active",
            "operation": "apply",
            "expires_at": deadline,
            "server_now": datetime.now(UTC),
        }

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        claimed.append(run_id)
        return [{"id": 3, "chat_id": -100, "attempt_count": 0}]

    async def _cancel(run_id: int, **kwargs: Any) -> None:
        cancelled.append(run_id)

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "cancel_run", _cancel)
    monkeypatch.setattr(moderation_delivery, "run_report", _report)
    bot = _FakeBot()

    asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]

    assert cancelled == [1]
    assert claimed == []
    assert bot.restricted == []


def test_a_stale_apply_repairs_the_chats_it_already_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revoke that lands mid-run must stop the apply and lift its chats.

    The apply and the revoke are separate runs, so the chunk that was already
    in flight can land after the revoke committed. The post-chunk read sees the
    new action state, queues a durable corrective revoke for the landed chats,
    and never claims the next chunk.
    """
    loads = 0
    repaired: list[tuple[int, list[int], str]] = []
    cancelled: list[tuple[int, str]] = []
    claimed: list[int] = []

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "apply"}]

    async def _load(run_id: int) -> dict[str, object]:
        nonlocal loads
        loads += 1
        return {
            "action_id": 2,
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "active" if loads <= 2 else "revoked",
            "operation": "apply",
            "expires_at": None,
            "server_now": datetime.now(UTC),
        }

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        claimed.append(run_id)
        return [{"id": 3, "chat_id": -100, "attempt_count": 0}]

    async def _complete(target_id: int, **kwargs: Any) -> bool:
        return True

    async def _repair(action_id: int, chat_ids: Any, *, token: str) -> int:
        repaired.append((action_id, list(chat_ids), token))
        return 5

    async def _cancel(
        run_id: int, *, error_detail: str, expected: bool = False
    ) -> None:
        cancelled.append((run_id, error_detail))

    async def _defer(run_ids: list[int]) -> int:
        return len(run_ids)

    async def _release(pairs: Any) -> int:
        return 0

    async def _fan_out(coros: Any, **kwargs: Any) -> list[Any]:
        return [await coro for coro in coros]

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "complete_target", _complete)
    monkeypatch.setattr(moderation_delivery, "queue_stale_apply_revoke", _repair)
    monkeypatch.setattr(moderation_delivery, "cancel_run", _cancel)
    monkeypatch.setattr(moderation_delivery, "defer_runs", _defer)
    monkeypatch.setattr(moderation_delivery, "release_claimed_targets", _release)
    monkeypatch.setattr(enforcement, "fan_out", _fan_out)
    bot = _FakeBot()

    asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]

    assert bot.banned == [(-100, 9)]
    assert claimed == [1]
    assert repaired == [(2, [-100], "1")]
    assert len(cancelled) == 1
    assert "unsupported 'apply' run" in cancelled[0][1]


def test_a_stale_revoke_reapplies_to_the_chats_it_already_lifted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A superseding ban landing mid-revoke must stop the next chunk.

    The first revoke chunk lifts the restriction in one chat. Before the
    second chunk, the post-chunk re-read sees the newer active ban: the
    worker queues a corrective re-apply for the lifted chat, cancels the
    stale revoke, and never claims another target.
    """
    loads = 0
    reapplied: list[tuple[int, list[int], str]] = []
    cancelled: list[tuple[int, str]] = []
    claimed: list[int] = []

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "revoke"}]

    async def _load(run_id: int) -> dict[str, object]:
        nonlocal loads
        loads += 1
        superseded = loads > 2
        return {
            "action_id": 2,
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "revoked",
            "operation": "revoke",
            "expires_at": None,
            "server_now": datetime.now(UTC),
            "newer_active": superseded,
            "active_ban": superseded,
            "newer_action_id": 8 if superseded else None,
            "active_ban_action_id": 8 if superseded else None,
        }

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        claimed.append(run_id)
        return [{"id": 3, "chat_id": -100, "attempt_count": 0}]

    async def _complete(target_id: int, **kwargs: Any) -> bool:
        return True

    async def _reapply(action_id: int, chat_ids: Any, *, token: str) -> int:
        reapplied.append((action_id, list(chat_ids), token))
        return 6

    async def _cancel(
        run_id: int, *, error_detail: str, expected: bool = False
    ) -> None:
        cancelled.append((run_id, error_detail))

    async def _defer(run_ids: list[int]) -> int:
        return len(run_ids)

    async def _release(pairs: Any) -> int:
        return 0

    async def _fan_out(coros: Any, **kwargs: Any) -> list[Any]:
        return [await coro for coro in coros]

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "complete_target", _complete)
    monkeypatch.setattr(moderation_delivery, "queue_corrective_apply", _reapply)
    monkeypatch.setattr(moderation_delivery, "cancel_run", _cancel)
    monkeypatch.setattr(moderation_delivery, "defer_runs", _defer)
    monkeypatch.setattr(moderation_delivery, "release_claimed_targets", _release)
    monkeypatch.setattr(enforcement, "fan_out", _fan_out)
    bot = _FakeBot()

    asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]

    assert bot.unbanned == [(-100, 9)]
    assert claimed == [1]
    assert reapplied == [(8, [-100], "1")]
    assert len(cancelled) == 1


def test_a_mute_with_under_30s_left_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Telegram reads a sub-30s restriction as forever, so never apply one."""
    cancelled: list[int] = []
    claimed: list[int] = []
    deadline = datetime.now(UTC) + timedelta(seconds=10)

    async def _report(run_id: int) -> dict[str, object]:
        return {}

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "apply"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "mute",
            "action_status": "active",
            "operation": "apply",
            "expires_at": deadline,
            "server_now": datetime.now(UTC),
        }

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        claimed.append(run_id)
        return [{"id": 3, "chat_id": -100, "attempt_count": 0}]

    async def _cancel(run_id: int, **kwargs: Any) -> None:
        cancelled.append(run_id)

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "cancel_run", _cancel)
    monkeypatch.setattr(moderation_delivery, "run_report", _report)
    bot = _FakeBot()

    asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]

    assert cancelled == [1]
    assert claimed == []
    assert bot.restricted == []


def test_an_expired_mute_is_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    _wire(monkeypatch, action_type="mute")
    bot = _FakeBot()

    asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]

    assert len(bot.restricted) == 1
    chat_id, user_id, permissions = bot.restricted[0]
    assert (chat_id, user_id) == (-100, 9)
    assert permissions.can_send_messages is True


def test_a_benign_telegram_refusal_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _wire(monkeypatch, result=BadRequest("USER_NOT_PARTICIPANT"))

    asyncio.run(enforcement.run_once(_FakeBot()))  # type: ignore[arg-type]

    assert record["completed"][0][1]["status"] == "skipped"


def test_a_missing_admin_right_is_a_terminal_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A demoted bot did not apply the action and retrying cannot fix it."""
    record = _wire(monkeypatch, result=BadRequest("CHAT_ADMIN_REQUIRED"))

    asyncio.run(enforcement.run_once(_FakeBot()))  # type: ignore[arg-type]

    outcome = record["completed"][0][1]
    assert outcome["status"] == "failed"
    assert outcome["outcome"] == "failed"
    assert outcome["error_kind"] == "permanent"
    assert outcome.get("retry_after") is None


def test_a_transient_failure_gets_a_bounded_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _wire(monkeypatch, result=RuntimeError("network down"))

    asyncio.run(enforcement.run_once(_FakeBot()))  # type: ignore[arg-type]

    status = record["completed"][0][1]
    # * A retry is a failed attempt with a due deadline: the target trigger
    # * refuses in_progress -> pending, which would strand the target.
    assert status["status"] == "failed"
    assert status["outcome"] == "failed"
    assert status["retry_after"] is not None


def test_a_revoke_with_a_newer_active_decision_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retried revoke must not lift a restriction that was reinstated.

    The ban was revoked, the unban run was queued, and a new ban landed
    before the worker retried the old delivery. Applying the stale revoke
    would unban the target while the new decision is active.
    """
    cancelled: list[int] = []

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "revoke"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "revoked",
            "operation": "revoke",
            "newer_active": True,
        }

    async def _cancel(run_id: int, **kwargs: Any) -> None:
        cancelled.append(run_id)

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "cancel_run", _cancel)
    bot = _FakeBot()

    asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]

    assert cancelled == [1]
    assert bot.unbanned == []


def test_a_kick_repair_is_cancelled_when_a_ban_is_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repairing a stranded kick must not lift a federation ban."""
    cancelled: list[int] = []

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 5, "action_id": 6, "operation": "reconcile"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "kick",
            "action_status": "completed",
            "operation": "reconcile",
            "active_ban": True,
        }

    async def _cancel(run_id: int, **kwargs: Any) -> None:
        cancelled.append(run_id)

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "cancel_run", _cancel)
    bot = _FakeBot()

    asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]

    assert cancelled == [5]
    assert bot.unbanned == []


def test_the_shared_recovery_uses_legal_target_transitions() -> None:
    """Stale targets are released by the one SQL recovery shared with pg_cron.

    The function writes a failed target with a due retry, never ``pending``:
    the target trigger accepts in_progress -> succeeded|skipped|failed only.
    """
    assert (
        "reconcile_stuck_enforcement_targets"
        in moderation_delivery._STALE_RECOVERY.text
    )
    assert "make_interval" in moderation_delivery._STALE_RECOVERY.text
    assert "status = 'pending'" not in moderation_delivery._REQUEUE_RUNS.text


def test_a_due_retry_requeues_its_run() -> None:
    """A run that closed on a retryable failure must reopen when due.

    The target can only be claimed through a running run, so the run
    statement has to pick up failed targets whose deadline arrived.
    """
    sql = moderation_delivery._REQUEUE_RUNS.text
    assert "t.status = 'failed'" in sql
    assert "t.next_retry_at <= now()" in sql
    assert "cc.is_active" in sql


def test_a_delivery_outcome_keeps_pending_groups_out_of_applied() -> None:
    """The target rows decide the result, not the failure subtraction.

    A group that was requested but has no target row (it disconnected
    during the proof window) is still part of the total and counts as
    pending, so the summary cannot claim a complete delivery.
    """
    report = {
        "status": "running",
        "targets": [
            {"status": "succeeded"},
            {"status": "failed"},
            {"status": "in_progress"},
        ],
    }

    outcome = moderation_delivery_report.delivery_outcome(report, 9)

    assert (outcome.total, outcome.applied, outcome.failed, outcome.pending) == (
        9,
        1,
        1,
        7,
    )
    assert moderation_delivery_report.report_settled(report) is False


def test_an_unreadable_report_is_not_a_successful_delivery() -> None:
    outcome = moderation_delivery_report.delivery_outcome(None, 4)

    assert (outcome.total, outcome.applied, outcome.failed, outcome.pending) == (
        4,
        0,
        0,
        4,
    )


def test_a_kick_repair_run_lifts_the_second_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reconcile run for a kick unbans the chat the kick could not release."""
    completed: list[tuple[int, dict[str, Any]]] = []
    restored: list[int] = []

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 5, "action_id": 6, "operation": "reconcile"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "action_id": 6,
            "target_user_id": 9,
            "action_type": "kick",
            "action_status": "failed",
            "operation": "reconcile",
        }

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        return [{"id": 7, "chat_id": -100, "attempt_count": 0}]

    async def _complete(target_id: int, **kwargs: Any) -> None:
        completed.append((target_id, kwargs))

    async def _restore(action_id: int) -> bool:
        restored.append(action_id)
        return True

    async def _fan_out(coros: Any, **_kwargs: Any) -> list[object]:
        for coro in coros:
            await coro
        return [None]

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "complete_target", _complete)
    monkeypatch.setattr(db.kicks_db, "mark_kick_completed", _restore)
    monkeypatch.setattr(enforcement, "fan_out", _fan_out)
    bot = _FakeBot()

    asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]

    assert bot.unbanned == [(-100, 9)]
    assert completed == [
        (7, {"expected_attempt": 0, "status": "succeeded", "outcome": "succeeded"})
    ]
    assert restored == [6]


def test_an_empty_kick_reconcile_does_not_close_the_failed_kick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No delivered unban means the kick stays failed and visible."""
    restored: list[int] = []

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 5, "action_id": 6, "operation": "reconcile"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "action_id": 6,
            "target_user_id": 9,
            "action_type": "kick",
            "action_status": "failed",
            "operation": "reconcile",
        }

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        return []

    async def _empty(run_id: int) -> None:
        return None

    async def _has_deliverable(run_id: int) -> bool:
        return True

    async def _restore(action_id: int) -> bool:
        restored.append(action_id)
        return True

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "complete_empty_run", _empty)
    monkeypatch.setattr(moderation_delivery, "has_deliverable_target", _has_deliverable)
    monkeypatch.setattr(db.kicks_db, "mark_kick_completed", _restore)

    asyncio.run(enforcement.run_once(_FakeBot()))  # type: ignore[arg-type]

    assert restored == []


def test_a_reconcile_run_for_another_action_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cancelled: list[int] = []

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 5, "action_id": 6, "operation": "reconcile"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "active",
            "operation": "reconcile",
        }

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(
        moderation_delivery,
        "cancel_run",
        lambda run_id, **kwargs: _record(cancelled, run_id),
    )

    asyncio.run(enforcement.run_once(_FakeBot()))  # type: ignore[arg-type]

    assert cancelled == [5]


def test_deliver_queued_run_reports_a_lost_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        moderation_delivery, "claim_run", lambda run_id: _async_value(None)
    )

    delivered = asyncio.run(
        enforcement.deliver_queued_run(_FakeBot(), 5)  # type: ignore[arg-type]
    )

    assert delivered is False


def test_a_run_for_an_active_action_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cancelled: list[int] = []
    monkeypatch.setattr(
        moderation_delivery,
        "claim_runs",
        lambda limit=10: _async_value([{"id": 1, "action_id": 2}]),
    )
    monkeypatch.setattr(
        moderation_delivery,
        "requeue_stale_runs",
        lambda *args, **kwargs: _async_none(),
    )
    monkeypatch.setattr(
        moderation_delivery,
        "load_run_action",
        lambda run_id: _async_value(
            {
                "target_user_id": 9,
                "action_type": "ban",
                "action_status": "active",
            }
        ),
    )
    monkeypatch.setattr(
        moderation_delivery,
        "cancel_run",
        lambda run_id, **kwargs: _record(cancelled, run_id),
    )
    monkeypatch.setattr(
        moderation_delivery,
        "claim_targets",
        lambda *args, **kwargs: _async_value([]),
    )

    asyncio.run(enforcement.run_once(_FakeBot()))  # type: ignore[arg-type]

    assert cancelled == [1]


def test_one_failed_run_does_not_stop_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken run must not leave the rest of the claimed batch unprocessed."""
    loaded: list[int] = []

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [
            {"id": 1, "action_id": 2, "operation": "revoke"},
            {"id": 2, "action_id": 3, "operation": "revoke"},
        ]

    async def _load(run_id: int) -> dict[str, object]:
        loaded.append(run_id)
        if run_id == 1:
            raise RuntimeError("the first run is broken")
        return {
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "expired",
            "operation": "revoke",
        }

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        return [{"id": 3, "chat_id": -100, "attempt_count": 0}]

    completed: list[int] = []

    async def _complete(target_id: int, **kwargs: Any) -> None:
        completed.append(target_id)

    async def _fan_out(coros: Any, **_kwargs: Any) -> list[object]:
        for coro in coros:
            await coro
        return [None]

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "complete_target", _complete)
    monkeypatch.setattr(enforcement, "fan_out", _fan_out)

    asyncio.run(enforcement.run_once(_FakeBot()))  # type: ignore[arg-type]

    # * Run 2 loads at the gate, once at the pre-claim re-read, and once
    # * more at the post-chunk re-read that confirms its action state.
    assert loaded == [1, 2, 2, 2]
    assert completed == [3]


async def _async_value(value: Any) -> Any:
    return value


async def _async_none() -> None:
    return None


async def _record(target: list[int], value: int) -> None:
    target.append(value)


def test_an_open_telegram_circuit_does_not_consume_target_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Queued work waits while Telegram is known to be unreachable."""

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    claimed: list[int] = []

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        claimed.append(limit)
        return []

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)

    _cb.telegram.reset()
    for _ in range(_cb.telegram._failure_threshold):
        _cb.telegram.record_failure()
    try:
        asyncio.run(enforcement.run_once(_FakeBot()))  # type: ignore[arg-type]
        assert claimed == []
    finally:
        _cb.telegram.reset()


def test_a_half_open_circuit_claims_only_its_single_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Skipped fan-out slots must not consume the targets' retry budget.

    A HALF_OPEN breaker admits one Telegram call. Claiming a full batch makes
    every other slot fail without a delivery, which would exhaust the budget
    across the federation. Only the probe is claimed; the rest stay queued.
    """

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    claimed_runs: list[int] = []
    claimed_targets: list[int] = []

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        claimed_runs.append(limit)
        return [{"id": 1, "action_id": 2, "operation": "revoke"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "expired",
            "operation": "revoke",
        }

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        claimed_targets.append(limit)
        return [{"id": 3, "chat_id": -100, "attempt_count": 0}]

    async def _complete(target_id: int, **kwargs: Any) -> None:
        return None

    async def _fan_out(
        coros: Any, *, probe_reserved: bool = False, **_kwargs: Any
    ) -> list[object]:
        assert probe_reserved is True
        for coro in coros:
            await coro
        return [None] * len(coros)

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "complete_target", _complete)
    monkeypatch.setattr(enforcement, "fan_out", _fan_out)

    _cb.telegram.reset()
    _cb.telegram._state = _cb.CircuitState.HALF_OPEN
    try:
        asyncio.run(enforcement.run_once(_FakeBot()))  # type: ignore[arg-type]
    finally:
        _cb.telegram.reset()

    assert claimed_runs == [1]
    assert claimed_targets == [1]


def test_a_mid_run_recovery_probe_is_left_to_the_next_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that starts CLOSED must not acquire a probe it cannot settle.

    Recovery can arrive between two chunks. Delegating that newly acquired
    probe to a fan-out slot lets a cancellation strand it, because the tick
    that started the run never reserved a probe and cannot release it. The
    run stops at the recovery boundary and the next tick owns the probe.
    """

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "revoke"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "expired",
            "operation": "revoke",
        }

    claimed: list[int] = []

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        claimed.append(limit)
        return [
            {"id": 10 + index, "chat_id": -100 - index, "attempt_count": 0}
            for index in range(limit)
        ]

    async def _complete(target_id: int, **kwargs: Any) -> None:
        return None

    async def _defer(*args: Any, **kwargs: Any) -> None:
        return None

    async def _resolve(*args: Any, **kwargs: Any) -> None:
        return None

    async def _fan_out(
        coros: Any, *, probe_reserved: bool = False, **_kwargs: Any
    ) -> list[object]:
        assert probe_reserved is False
        for coro in coros:
            coro.close()
        _cb.telegram._state = _cb.CircuitState.HALF_OPEN
        return [None] * len(coros)

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "complete_target", _complete)
    monkeypatch.setattr(moderation_delivery, "defer_runs", _defer)
    monkeypatch.setattr(enforcement.telegram_actions, "resolve_target", _resolve)
    monkeypatch.setattr(enforcement, "fan_out", _fan_out)

    _cb.telegram.reset()
    try:
        asyncio.run(enforcement.run_once(_FakeBot()))  # type: ignore[arg-type]
        assert len(claimed) == 1
        assert _cb.telegram._half_open_probe_in_flight is False
    finally:
        _cb.telegram.reset()


def test_an_immediate_delivery_leaves_the_run_queued_on_an_open_circuit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision just filed must not burn a retry without a delivery.

    The caller delivers its run immediately after committing. When the
    breaker is OPEN no slot reaches Telegram, so claiming the run would
    record failed attempts for a call the worker never made.
    """
    claimed: list[int] = []

    async def _claim_run(run_id: int) -> dict[str, object] | None:
        claimed.append(run_id)
        return {"id": run_id}

    monkeypatch.setattr(moderation_delivery, "claim_run", _claim_run)

    _cb.telegram.reset()
    for _ in range(_cb.telegram._failure_threshold):
        _cb.telegram.record_failure()
    try:
        delivered = asyncio.run(
            enforcement.deliver_queued_run(_FakeBot(), 7)  # type: ignore[arg-type]
        )
    finally:
        _cb.telegram.reset()

    assert delivered is False
    assert claimed == []


def test_join_admin_right_loss_is_a_warning_not_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(
        logging.WARNING,
        logger="tcbot.workers.enforcement",
    ):
        benign = reporting.report_join_enforcement_failure(
            action="Ban on join",
            user_id=42,
            chat_id=-100,
            exc=BadRequest("Telegram says: [400 USER_NOT_PARTICIPANT]"),
        )
        refused = reporting.report_join_enforcement_failure(
            action="Ban on join",
            user_id=42,
            chat_id=-100,
            exc=BadRequest("Telegram says: [400 CHAT_ADMIN_REQUIRED]"),
        )
    assert benign is True
    assert refused is False
    assert any("refused" in record.getMessage() for record in caplog.records)
    assert all(record.levelno < logging.ERROR for record in caplog.records)


def test_join_unexpected_failure_still_reports(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(
        logging.ERROR,
        logger="tcbot.workers.enforcement",
    ):
        result = reporting.report_join_enforcement_failure(
            action="Ban on join",
            user_id=42,
            chat_id=-100,
            exc=RuntimeError("an unexpected storage failure"),
        )
    assert result is False
    assert any(record.levelno == logging.ERROR for record in caplog.records)


@pytest.mark.asyncio
async def test_a_deferred_apply_cancels_when_the_filer_no_longer_outranks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A target promoted past the filing executor stops the queued apply."""
    cancelled: list[str] = []
    demoted: list[int] = []

    async def _claim_run(run_id: int) -> dict[str, object] | None:
        return {"id": 1, "action_id": 2, "operation": "apply"}

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "active",
            "operation": "apply",
            "expires_at": None,
            "requested_by_user_id": 5,
        }

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        _ = fresh
        return {5: "moderator", 9: "admin"}.get(user_id)

    async def _demote(*args: Any, **kwargs: Any) -> str | None:
        demoted.append(1)
        return "admin"

    async def _no_target(*args: Any, **kwargs: Any) -> list[dict[str, object]]:
        raise AssertionError("no enforcement target may be claimed")

    async def _cancel(
        run_id: int, *, error_detail: str, expected: bool = False
    ) -> None:
        cancelled.append(error_detail)

    monkeypatch.setattr(moderation_delivery, "claim_run", _claim_run)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _no_target)
    monkeypatch.setattr(moderation_delivery, "cancel_run", _cancel)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(enforcement, "demote_before_enforcement", _demote)

    bot = _FakeBot()
    await enforcement.deliver_queued_run(bot, 1)  # type: ignore[arg-type]

    assert demoted == []
    assert bot.banned == []
    assert len(cancelled) == 1
    assert "no longer outranks" in cancelled[0]


@pytest.mark.asyncio
async def test_a_surviving_role_defers_the_deferred_apply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A demote that leaves rank in place defers instead of delivering."""
    deferred: list[int] = []
    cancelled: list[int] = []

    async def _claim_run(run_id: int) -> dict[str, object] | None:
        return {"id": 1, "action_id": 2, "operation": "apply"}

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "active",
            "operation": "apply",
            "expires_at": None,
        }

    async def _demote(*args: Any, **kwargs: Any) -> str:
        return "admin"

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        _ = fresh
        return "admin" if user_id == 9 else None

    async def _no_target(*args: Any, **kwargs: Any) -> list[dict[str, object]]:
        raise AssertionError("no enforcement target may be claimed")

    async def _defer(run_ids: list[int]) -> int:
        deferred.extend(run_ids)
        return len(run_ids)

    async def _cancel(run_id: int, **kwargs: Any) -> None:
        cancelled.append(run_id)

    monkeypatch.setattr(moderation_delivery, "claim_run", _claim_run)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _no_target)
    monkeypatch.setattr(moderation_delivery, "defer_runs", _defer)
    monkeypatch.setattr(moderation_delivery, "cancel_run", _cancel)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(enforcement, "demote_before_enforcement", _demote)

    bot = _FakeBot()
    await enforcement.deliver_queued_run(bot, 1)  # type: ignore[arg-type]

    assert bot.banned == []
    assert deferred == [1]
    assert cancelled == []


@pytest.mark.asyncio
async def test_an_apply_expiring_during_the_demote_gate_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pre-claim re-read catches a decision that expired while demoting."""
    cancelled: list[str] = []
    loads = 0
    deadline = datetime.now(UTC) + timedelta(hours=1)

    async def _claim_run(run_id: int) -> dict[str, object] | None:
        return {"id": 1, "action_id": 2, "operation": "apply"}

    async def _load(run_id: int) -> dict[str, object]:
        nonlocal loads
        loads += 1
        return {
            "target_user_id": 9,
            "action_type": "mute",
            "action_status": "active",
            "operation": "apply",
            "expires_at": deadline,
            "server_now": datetime.now(UTC)
            if loads == 1
            else deadline + timedelta(hours=1),
        }

    async def _report(run_id: int) -> dict[str, object]:
        return {"targets": []}

    async def _no_target(*args: Any, **kwargs: Any) -> list[dict[str, object]]:
        raise AssertionError("no enforcement target may be claimed")

    async def _cancel(
        run_id: int, *, error_detail: str, expected: bool = False
    ) -> None:
        cancelled.append(error_detail)

    monkeypatch.setattr(moderation_delivery, "claim_run", _claim_run)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "run_report", _report)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _no_target)
    monkeypatch.setattr(moderation_delivery, "cancel_run", _cancel)

    bot = _FakeBot()
    await enforcement.deliver_queued_run(bot, 1)  # type: ignore[arg-type]

    assert bot.restricted == []
    assert len(cancelled) == 1
    assert "expired before its delivery" in cancelled[0]


def test_an_automated_ban_replays_warn_clearing_for_landed_chats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restart between settlement and warn clearing replays the clear."""
    cleared: list[tuple[int, list[int]]] = []

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "apply"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "active",
            "action_origin": "automated",
            "operation": "apply",
            "expires_at": None,
        }

    async def _report(run_id: int) -> dict[str, object]:
        return {"targets": [{"status": "succeeded", "chat_id": -100}]}

    async def _clear(user_id: int, chat_ids: Any) -> int:
        cleared.append((user_id, list(chat_ids)))
        return len(chat_ids)

    async def _no_targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        return []

    async def _empty(run_id: int) -> None:
        return None

    async def _has_deliverable(run_id: int) -> bool:
        return True

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "run_report", _report)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _no_targets)
    monkeypatch.setattr(moderation_delivery, "complete_empty_run", _empty)
    monkeypatch.setattr(moderation_delivery, "has_deliverable_target", _has_deliverable)
    monkeypatch.setattr(db.warns_db, "clear_warns_for_chats", _clear)

    asyncio.run(enforcement.run_once(_FakeBot()))  # type: ignore[arg-type]

    assert cleared == [(9, [-100])]
