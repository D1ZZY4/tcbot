# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The pre-enforcement demote re-checks the executor against the live role."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tcbot import database as db
from tcbot.modules.helper.pipelines import demote_actions


def test_demote_is_skipped_when_the_executor_no_longer_outranks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A moderator who lost rank must not strip an Admin promoted mid-window."""

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        return "admin" if user_id == 42 else "moderator"

    calls: list[int] = []

    async def _execute(*args: Any, **kwargs: Any) -> bool:
        calls.append(1)
        return True

    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(demote_actions.Demote, "execute", _execute)

    role = asyncio.run(
        demote_actions.demote_before_enforcement(
            object(),  # type: ignore[arg-type]
            42,
            "Target",
            trigger="kick",
            executor_id=7,
            executor_fname="Moderator",
        )
    )

    assert role == "admin"
    assert calls == []


def test_demote_runs_when_the_executor_still_outranks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Owner may remove the role the target holds at the mutation point."""

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        return "admin" if user_id == 42 else "owner"

    calls: list[str] = []

    async def _execute(
        _bot: Any,
        _target_id: int,
        _target_fname: str,
        role: str,
        *_args: Any,
        **_kwargs: Any,
    ) -> bool:
        calls.append(role)
        return True

    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(demote_actions.Demote, "execute", _execute)

    role = asyncio.run(
        demote_actions.demote_before_enforcement(
            object(),  # type: ignore[arg-type]
            42,
            "Target",
            trigger="ban",
            executor_id=1,
            executor_fname="Owner",
        )
    )

    assert role == "admin"
    assert calls == ["admin"]


def test_demote_is_skipped_when_the_executor_role_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed executor read fails closed instead of removing a role."""

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        if user_id == 42:
            return "admin"
        raise RuntimeError("role store down")

    calls: list[int] = []

    async def _execute(*args: Any, **kwargs: Any) -> bool:
        calls.append(1)
        return True

    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(demote_actions.Demote, "execute", _execute)

    role = asyncio.run(
        demote_actions.demote_before_enforcement(
            object(),  # type: ignore[arg-type]
            42,
            "Target",
            trigger="mute",
            executor_id=7,
            executor_fname="Moderator",
        )
    )

    assert role == "admin"
    assert calls == []


def test_demote_retry_rechecks_outrank_against_the_live_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A promotion during the demote must not be stripped on the retry.

    The first conditional revoke clears no row because the target was
    promoted from Moderator to Admin in the window. The retry targets the
    higher live role, so the executor (Developer) must outrank Admin before
    a second demote may run; it does not, so the live role is returned and
    the caller's post-demote gate refuses the enforcement.
    """
    target_reads = 0

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        nonlocal target_reads
        if user_id == 42:
            target_reads += 1
            return "moderator" if target_reads == 1 else "admin"
        return "developer"

    calls: list[str] = []

    async def _execute(
        _bot: Any,
        _target_id: int,
        _target_fname: str,
        role: str,
        *_args: Any,
        **_kwargs: Any,
    ) -> bool:
        calls.append(role)
        return False

    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(demote_actions.Demote, "execute", _execute)
    monkeypatch.setattr(
        demote_actions.db.users_cache, "is_placeholder_name", lambda _n: False
    )

    role = asyncio.run(
        demote_actions.demote_before_enforcement(
            object(),  # type: ignore[arg-type]
            42,
            "Target",
            trigger="ban",
            executor_id=7,
            executor_fname="Developer",
        )
    )

    assert role == "admin"
    assert calls == ["moderator"]
