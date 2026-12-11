# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Residual delivery edges: disconnected deferral and system-run rank gate."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from pyrogram import raw

from tcbot import database as db
from tcbot.database import moderation_delivery
from tcbot.workers.enforcement import core as enforcement


@pytest.fixture(autouse=True)
def _ordinary_target(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep stored runs in these tests about ordinary users, not the Owner."""

    async def _is_owner(_user_id: int, *, fresh: bool = False) -> bool:
        _ = fresh
        return False

    monkeypatch.setattr(db.users_roles, "is_owner", _is_owner)

    async def _no_demote(*args: Any, **kwargs: Any) -> str | None:
        return None

    monkeypatch.setattr(enforcement, "demote_before_enforcement", _no_demote)


class _FakeBot:
    def __init__(self) -> None:
        self.unbanned: list[tuple[int, int]] = []
        self.banned: list[tuple[int, int]] = []
        self.restricted: list[tuple[int, int, Any]] = []
        self.peers: dict[int, Any] = {}

    async def resolve_peer(self, chat_id: int) -> Any:
        return self.peers.get(chat_id, raw.types.InputPeerChat(chat_id=chat_id))

    async def invoke(self, query: Any) -> Any:
        return None

    async def ban_chat_member(self, chat_id: int, user_id: int) -> None:
        self.banned.append((chat_id, user_id))

    async def unban_chat_member(self, chat_id: int, user_id: int) -> None:
        self.unbanned.append((chat_id, user_id))

    async def restrict_chat_member(
        self, chat_id: int, user_id: int, permissions: Any, **kwargs: Any
    ) -> None:
        self.restricted.append((chat_id, user_id, permissions))


def _wire_common(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    record: dict[str, Any] = {
        "cancelled": [],
        "completed_empty": [],
        "deferred": [],
        "released": [],
    }

    async def _requeue(*args: Any, **kwargs: Any) -> None:
        return None

    async def _no_candidates(limit: int = 50) -> dict[int, list[int]]:
        return {}

    async def _cancel(run_id: int, **kwargs: Any) -> None:
        record["cancelled"].append(run_id)

    async def _complete_empty(run_id: int) -> None:
        record["completed_empty"].append(run_id)

    async def _defer(run_ids: Any) -> int:
        record["deferred"].append(list(run_ids))
        return len(list(run_ids))

    async def _release(pairs: Any) -> int:
        record["released"].append(list(pairs))
        return 0

    monkeypatch.setattr(moderation_delivery, "requeue_stale_runs", _requeue)
    monkeypatch.setattr(
        moderation_delivery, "terminal_warn_clear_candidates", _no_candidates
    )
    monkeypatch.setattr(moderation_delivery, "cancel_run", _cancel)
    monkeypatch.setattr(moderation_delivery, "complete_empty_run", _complete_empty)
    monkeypatch.setattr(moderation_delivery, "defer_runs", _defer)
    monkeypatch.setattr(moderation_delivery, "release_claimed_targets", _release)
    return record


def test_an_empty_claim_with_retryable_rows_defers_instead_of_cancelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disconnected chats must not terminalize a revoke with dues retries."""
    record = _wire_common(monkeypatch)

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "revoke"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "action_id": 2,
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "revoked",
            "operation": "revoke",
            "expires_at": None,
            "server_now": datetime.now(UTC),
        }

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        return []

    async def _deliverable(run_id: int) -> bool:
        return False

    async def _disposition(run_id: int) -> tuple[int, int]:
        return (1, 1)

    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "has_deliverable_target", _deliverable)
    monkeypatch.setattr(moderation_delivery, "run_target_disposition", _disposition)

    asyncio.run(enforcement.run_once(_FakeBot()))  # type: ignore[arg-type]

    assert record["cancelled"] == []
    assert record["completed_empty"] == []
    assert record["deferred"] == [[1]]


def test_an_empty_claim_with_no_rows_still_completes_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run with no target rows at all keeps the empty-run closure."""
    record = _wire_common(monkeypatch)

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "revoke"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "action_id": 2,
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "revoked",
            "operation": "revoke",
            "expires_at": None,
            "server_now": datetime.now(UTC),
        }

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        return []

    async def _deliverable(run_id: int) -> bool:
        return False

    async def _disposition(run_id: int) -> tuple[int, int]:
        return (0, 0)

    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "has_deliverable_target", _deliverable)
    monkeypatch.setattr(moderation_delivery, "run_target_disposition", _disposition)

    asyncio.run(enforcement.run_once(_FakeBot()))  # type: ignore[arg-type]

    assert record["completed_empty"] == [1]
    assert record["cancelled"] == []


def _apply_world(
    monkeypatch: pytest.MonkeyPatch,
    *,
    action_origin: str,
    roles_in_order: list[str | None],
) -> tuple[_FakeBot, dict[str, Any]]:
    record = _wire_common(monkeypatch)
    role_calls = list(roles_in_order)

    async def _claim_runs(limit: int = 10) -> list[dict[str, object]]:
        return [{"id": 1, "action_id": 2, "operation": "apply"}]

    async def _load(run_id: int) -> dict[str, object]:
        return {
            "action_id": 2,
            "target_user_id": 9,
            "action_type": "ban",
            "action_status": "active",
            "action_origin": action_origin,
            "operation": "apply",
            "expires_at": None,
            "server_now": datetime.now(UTC),
            "requested_by_user_id": 7,
            "actor_user_id": 7,
            "run_idempotency_key": "moderation:2:apply:v1",
            "has_claimable_target": True,
        }

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        return role_calls.pop(0) if role_calls else None

    async def _demoted(*args: Any, **kwargs: Any) -> str | None:
        return "moderator"

    async def _targets(run_id: int, limit: int = 100) -> list[dict[str, object]]:
        record.setdefault("claimed", []).append(run_id)
        return [{"id": 3, "chat_id": -100, "attempt_count": 0}]

    async def _complete(target_id: int, **kwargs: Any) -> bool:
        return True

    async def _fan_out(coros: Any, **_kwargs: Any) -> list[Any]:
        return [await coro for coro in coros]

    monkeypatch.setattr(moderation_delivery, "claim_runs", _claim_runs)
    monkeypatch.setattr(moderation_delivery, "load_run_action", _load)
    monkeypatch.setattr(moderation_delivery, "claim_targets", _targets)
    monkeypatch.setattr(moderation_delivery, "complete_target", _complete)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(enforcement, "demote_before_enforcement", _demoted)
    monkeypatch.setattr(enforcement, "fan_out", _fan_out)
    return _FakeBot(), record


def test_an_automated_ban_skips_the_filing_rank_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A threshold ban delivers even when its triggering moderator lost rank."""
    # * Rank gate would read (None, moderator) and cancel; the live verify
    # * after the demote reads None, so delivery proceeds.
    bot, record = _apply_world(
        monkeypatch, action_origin="automated", roles_in_order=[None, None]
    )

    asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]

    assert bot.banned == [(-100, 9)]
    assert record["cancelled"] == []


def test_a_manual_ban_still_cancels_when_the_filer_no_longer_outranks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rank gate keeps its security meaning for genuine manual applies."""
    bot, record = _apply_world(
        monkeypatch, action_origin="manual", roles_in_order=[None, "moderator"]
    )

    asyncio.run(enforcement.run_once(bot))  # type: ignore[arg-type]

    assert bot.banned == []
    assert record["cancelled"] == [1]
    assert "claimed" not in record
