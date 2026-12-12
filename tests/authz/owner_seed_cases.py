# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The initial Owner seed fails the boot instead of booting leaderless."""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace
from typing import Any

import pytest

from tcbot import __main__ as main_mod
from tcbot import cfg
from tcbot import database as db
from tcbot.database import users_roles


def test_the_seed_raises_when_no_owner_survives_a_failed_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A swallowed seed failure must surface, not boot without an Owner."""

    async def _no_owners() -> int:
        return 0

    async def _tx_down(_work: Any) -> Any:
        raise RuntimeError("transaction down")

    async def _no_owner(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(users_roles, "_owner_count", _no_owners)
    monkeypatch.setattr(users_roles, "run_transaction", _tx_down)
    monkeypatch.setattr(users_roles, "get_owner_id", _no_owner)

    with pytest.raises(RuntimeError, match="no active owner exists"):
        asyncio.run(users_roles.ensure_initial_owner(4242))


def test_the_seed_succeeds_when_a_concurrent_instance_won(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A re-read that finds an owner after a failed transaction is success."""

    async def _no_owners() -> int:
        return 0

    async def _tx_down(_work: Any) -> Any:
        raise RuntimeError("transaction down")

    async def _found_owner(*_args: Any, **_kwargs: Any) -> int:
        return 777

    monkeypatch.setattr(users_roles, "_owner_count", _no_owners)
    monkeypatch.setattr(users_roles, "run_transaction", _tx_down)
    monkeypatch.setattr(users_roles, "get_owner_id", _found_owner)

    asyncio.run(users_roles.ensure_initial_owner(4242))


async def _ok(*_args: Any, **_kwargs: Any) -> None:
    return None


def _wire_init(monkeypatch: pytest.MonkeyPatch, *, seed_fails: bool) -> list[str]:
    calls: list[str] = []

    async def _seed(_initial_id: int) -> None:
        calls.append("seed")
        if seed_fails:
            raise RuntimeError("seed down")

    async def _connect() -> None:
        return None

    async def _owner_id(*_args: Any, **_kwargs: Any) -> int:
        return 4242

    async def _mtproto_start() -> bool:
        calls.append("mtproto_start")
        return True

    def _register(_client: Any) -> None:
        calls.append("register")

    monkeypatch.setattr(main_mod, "ensure_loaded", lambda: None)
    monkeypatch.setattr(main_mod, "connect", _connect)
    monkeypatch.setattr(db.groups_db, "ensure_destinations", _ok)
    monkeypatch.setattr(db.users_roles, "ensure_initial_owner", _seed)
    monkeypatch.setattr(db.groups_db, "ensure_primary_group", _ok)
    monkeypatch.setattr(main_mod.redis_client, "connect_if_configured", _ok)
    monkeypatch.setattr(main_mod, "register_handlers", _register)
    monkeypatch.setattr(main_mod.mtproto_mod, "start", _mtproto_start)
    monkeypatch.setattr(main_mod.report, "attach", lambda *a, **k: None)
    monkeypatch.setattr(main_mod.report, "set_owner", lambda *_a: None)
    monkeypatch.setattr(db.users_roles, "get_owner_id", _owner_id)
    return calls


def _client() -> Any:
    async def _get_chat(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(type=SimpleNamespace(value="supergroup"))

    return SimpleNamespace(
        me=SimpleNamespace(id=999, first_name="Bot", username="testbot"),
        get_chat=_get_chat,
    )


def test_a_failed_owner_seed_is_fatal_before_handler_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured seed that cannot land stops the boot before dispatch."""
    calls = _wire_init(monkeypatch, seed_fails=True)

    with pytest.raises(RuntimeError, match="seed down"):
        asyncio.run(main_mod.init_shared_subsystems(_client()))

    assert "register" not in calls
    assert "mtproto_start" not in calls


def test_an_unconfigured_seed_failure_stays_non_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no configured seed id, a failed seed only warns (test seam)."""
    calls = _wire_init(monkeypatch, seed_fails=True)
    monkeypatch.setattr(main_mod, "cfg", dataclasses.replace(cfg, initial_owner_id=0))

    asyncio.run(main_mod.init_shared_subsystems(_client()))

    assert "register" in calls
