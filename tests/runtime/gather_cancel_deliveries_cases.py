# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Cancellation propagates through the real moderated delivery gathers."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from tcbot.modules.helper.pipelines import warn_executor, warn_manage
from tests.authz.role_assignment_rules_cases import _bot


def test_warn_manage_delivery_cancellation_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled log send must abort unwarn after the warning was removed."""

    async def _locale(*args: object, **kwargs: object) -> str:
        return "en-US"

    async def _count(*args: object, **kwargs: object) -> int:
        return 1

    async def _removed(*args: object, **kwargs: object) -> bool:
        return True

    async def _reply(*args: object, **kwargs: object) -> None:
        return None

    async def _cancelled_log(*args: object, **kwargs: object) -> None:
        raise asyncio.CancelledError

    async def _role(uid: int, *, fresh: bool = False) -> str | None:
        return "moderator" if uid == 1 else None

    # * The executor re-checks the pair before removing the warning; supply
    # * a current role so this test reaches the delivery gather it names.
    monkeypatch.setattr(warn_executor.db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(warn_manage, "locale_for_update", _locale)
    monkeypatch.setattr(warn_executor.db.warns_db, "warn_count", _count)
    monkeypatch.setattr(warn_executor.db.warns_db, "remove_last_warn", _removed)
    monkeypatch.setattr(warn_manage, "reply_rich", _reply)
    monkeypatch.setattr(warn_manage, "send_log", _cancelled_log)

    ctx = SimpleNamespace(
        bot=_bot(),
        effective_message=SimpleNamespace(text="/tcunwarn 42"),
        effective_chat=SimpleNamespace(id=-100, title="Group"),
        effective_user=SimpleNamespace(id=1, first_name="Admin"),
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(warn_manage.execute_unwarn(ctx, 42, "Target"))  # type: ignore[arg-type]
