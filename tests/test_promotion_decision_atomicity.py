# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Promotion approval keeps the request claim and the role grant atomic."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from tcbot.database import queues_db, users_roles

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


class _Result:
    """Minimal cursor result carrying only the affected row count."""

    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class _Session:
    """Session double that records the statements inside the unit of work."""

    def __init__(self, claim_rows: int, owner_row: int | None = 1) -> None:
        self.statements: list[Any] = []
        self.claim_rows = claim_rows
        self.owner_row = owner_row
        self._executed = 0

    async def execute(self, statement: Any, params: Any = None) -> _Result:
        """Answer the advisory lock first, then the request claim."""
        self.statements.append(statement)
        self._executed += 1
        if self._executed == 1:
            return _Result(0)
        return _Result(self.claim_rows)

    async def scalar(self, statement: Any) -> int | None:
        """Return the Owner row the grant transaction re-checks."""
        return self.owner_row


def _install(
    monkeypatch: pytest.MonkeyPatch,
    *,
    claim_rows: int = 1,
    grant_error: Exception | None = None,
    owner_row: int | None = 1,
) -> tuple[list[_Session], list[tuple[Any, int, int, dict[str, Any]]], list[int]]:
    """Replace the transaction owner and the role writer with doubles."""
    sessions: list[_Session] = []
    grants: list[tuple[Any, int, int, dict[str, Any]]] = []
    invalidated: list[int] = []

    async def _run_transaction(
        op: Callable[[Any], Awaitable[bool]],
    ) -> bool:
        sess = _Session(claim_rows, owner_row)
        sessions.append(sess)
        return await op(sess)

    async def _grant(
        sess: Any,
        user_id: int,
        promoted_by: int,
        **kwargs: Any,
    ) -> None:
        grants.append((sess, user_id, promoted_by, kwargs))
        if grant_error is not None:
            raise grant_error

    def _invalidate(user_id: int) -> None:
        invalidated.append(user_id)

    monkeypatch.setattr(queues_db, "run_transaction", _run_transaction)
    monkeypatch.setattr(users_roles, "assign_admin_in_session", _grant)
    monkeypatch.setattr(users_roles, "invalidate_role_cache", _invalidate)
    return sessions, grants, invalidated


def test_approval_and_grant_share_one_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The role write uses the session that claimed the request."""
    sessions, grants, invalidated = _install(monkeypatch)

    granted = asyncio.run(
        queues_db.resolve_and_grant_admin(
            "req-1",
            42,
            1,
            expected_role="moderator",
            expect_no_role=False,
        )
    )

    assert granted is True
    assert len(sessions) == 1
    # * The advisory lock and the request claim run in that session.
    assert len(sessions[0].statements) == 2
    assert len(grants) == 1
    grant_session, target, reviewer, kwargs = grants[0]
    assert grant_session is sessions[0]
    assert (target, reviewer) == (42, 1)
    assert kwargs == {"expected_role": "moderator", "expect_no_role": False}
    assert invalidated == [42]


def test_a_failed_grant_propagates_without_publishing_a_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A role change during the decision keeps the request claimable."""
    sessions, grants, invalidated = _install(
        monkeypatch, grant_error=ValueError("role changed before the grant")
    )

    with pytest.raises(ValueError, match="role changed"):
        asyncio.run(queues_db.resolve_and_grant_admin("req-1", 42, 1))

    assert len(sessions) == 1
    assert len(grants) == 1
    assert invalidated == []


def test_a_lost_claim_does_not_grant_a_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent decision wins without writing any role."""
    sessions, grants, invalidated = _install(monkeypatch, claim_rows=0)

    granted = asyncio.run(queues_db.resolve_and_grant_admin("req-1", 42, 1))

    assert granted is False
    assert len(sessions) == 1
    assert grants == []
    assert invalidated == []


def test_a_reviewer_who_lost_ownership_cannot_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transfer that landed before the transaction re-check refuses the grant."""
    sessions, grants, invalidated = _install(monkeypatch, owner_row=None)

    granted = asyncio.run(queues_db.resolve_and_grant_admin("req-1", 42, 1))

    assert granted is False
    assert len(sessions) == 1
    # * Only the advisory lock ran; the claim was never attempted.
    assert len(sessions[0].statements) == 1
    assert grants == []
    assert invalidated == []
