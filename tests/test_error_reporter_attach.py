# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""error_reporter.attach: negative IDs warn nothing, zero falls back to owner DM."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

from tcbot import __main__ as main_mod
from tcbot import database as db
from tcbot.modules.helper.pipelines.errors import report as error_reporter


def _attach(chat_id: int, caplog: Any) -> None:
    error_reporter.attach(object(), chat_id, None, owner_id=1)  # type: ignore[arg-type]
    # * Zero falls back to the owner DM (owner_id=1 in every attach above).
    assert error_reporter._chat_id == (chat_id if chat_id else 1)


def test_negative_chat_id_is_valid(caplog: Any) -> None:
    with caplog.at_level(logging.WARNING, logger="tcbot.error_reporter"):
        _attach(-1001234567890, caplog)

    assert "without a chat_id" not in caplog.text


def test_zero_chat_id_falls_back_to_owner(caplog: Any) -> None:
    with caplog.at_level(logging.WARNING, logger="tcbot.error_reporter"):
        _attach(0, caplog)

    assert "falling back" in caplog.text


def test_error_report_owner_prefers_the_stored_owner(
    monkeypatch: Any,
) -> None:
    """A transferred community must not send owner alerts to the old seed."""

    async def _owner(*, fresh: bool = False) -> int:
        _ = fresh
        return 42

    monkeypatch.setattr(db.users_roles, "get_owner_id", _owner)
    monkeypatch.setattr(main_mod, "cfg", SimpleNamespace(initial_owner_id=1))

    assert asyncio.run(main_mod._error_report_owner()) == 42


def test_error_report_owner_falls_back_to_the_configured_seed(
    monkeypatch: Any,
) -> None:
    """An unset or unreadable owner keeps the configured alert target."""

    async def _no_owner(*, fresh: bool = False) -> None:
        _ = fresh
        return

    monkeypatch.setattr(db.users_roles, "get_owner_id", _no_owner)
    monkeypatch.setattr(main_mod, "cfg", SimpleNamespace(initial_owner_id=1))

    assert asyncio.run(main_mod._error_report_owner()) == 1

    async def _broken(*, fresh: bool = False) -> int:
        _ = fresh
        raise RuntimeError("owner read down")

    monkeypatch.setattr(db.users_roles, "get_owner_id", _broken)

    assert asyncio.run(main_mod._error_report_owner()) == 1
