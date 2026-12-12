# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Wave regression coverage: harvest budget, flood handling, scrub, and config."""

from __future__ import annotations

import asyncio
import itertools
import logging
from types import SimpleNamespace
from typing import Any

import pytest
from pyrogram.errors import FloodWait

from tcbot import _env_list, cfg, parse_chat_id
from tcbot.database import mtproto, mtproto_harvest
from tcbot.utils.errors import redaction


def _run(coro: Any) -> Any:
    """Drive one coroutine to completion without relying on any async plugin."""
    return asyncio.run(coro)


class _FloodWait(FloodWait):
    """Telegram FloodWait double with a five-second wait."""

    def __init__(self) -> None:
        super().__init__(5)


class _FloodingClient:
    """MTProto client double whose user lookup always hits FloodWait."""

    is_connected = True

    async def get_users(self, _user_id: int) -> Any:
        raise _FloodWait()


class _EndlessHarvestClient:
    """MTProto client double yielding an unbounded member stream, never touching the network."""

    def __init__(self) -> None:
        self.is_connected = True

    async def get_chat_members(self, _chat_id: int, limit: int = 0) -> Any:
        for uid in itertools.count(1):
            yield SimpleNamespace(
                user=SimpleNamespace(
                    id=uid,
                    first_name=f"N{uid}",
                    username=None,
                    last_name=None,
                    is_bot=False,
                )
            )


def test_harvest_stops_at_timeslice_budget(
    monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    calls = {"n": 0}
    budget = mtproto_harvest._HARVEST_BUDGET_S

    def _fake_monotonic() -> float:
        calls["n"] += 1
        if calls["n"] <= 3:
            return 1000.0
        return 1000.0 + budget + 1.0

    # * monotonic is imported into the harvest module's namespace, so patch it there.
    monkeypatch.setattr(mtproto_harvest, "monotonic", _fake_monotonic)
    monkeypatch.setattr(mtproto, "_auth_dead", False)
    monkeypatch.setattr(mtproto, "_client", _EndlessHarvestClient())
    harvested: list[int] = []

    async def _harvest(
        uid: int,
        _uname: str | None,
        _fname: str,
        _lname: str | None = None,
        *,
        background: bool = False,
    ) -> bool:
        assert background is True
        harvested.append(uid)
        return True

    monkeypatch.setattr("tcbot.database.users_cache.harvest_user_identity", _harvest)
    with caplog.at_level(logging.WARNING, logger="tcbot.database.mtproto_harvest"):
        count = _run(mtproto_harvest.harvest_group_members(-1001, limit=1000))

    assert count == 2
    assert harvested == [1, 2]
    assert "timeslice" in caplog.text


def test_fetch_user_flood_wait_warns_and_returns_none(
    monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    # * is_bot_user shares _fetch_user with resolve_user, so one path suffices here.
    monkeypatch.setattr(mtproto, "_auth_dead", False)
    monkeypatch.setattr(mtproto, "_client", _FloodingClient())
    with caplog.at_level(logging.WARNING, logger="tcbot.database.mtproto"):
        assert _run(mtproto.resolve_user(42)) is None
    assert "FloodWait" in caplog.text


def test_scrub_secrets_redacts_exact_configured_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # * The double mirrors the current Configs fields: no webhook attribute,
    # * so exact redaction must still cover every configured secret.
    monkeypatch.setattr(
        redaction,
        "cfg",
        SimpleNamespace(
            bot_token="SENTINEL-BOT-TOKEN-xyz",
            database_url="SENTINEL-DATABASE-xyz",
            api_hash="SENTINEL-APIHASH-xyz",
            redis_url="SENTINEL-REDIS-xyz",
            sentry_dsn="SENTINEL-SENTRY-xyz",
        ),
    )
    for value in (
        "SENTINEL-BOT-TOKEN-xyz",
        "SENTINEL-DATABASE-xyz",
        "SENTINEL-APIHASH-xyz",
        "SENTINEL-REDIS-xyz",
        "SENTINEL-SENTRY-xyz",
    ):
        text = redaction._scrub_secrets(f"leak>>{value}<<done")
        assert value not in text
        assert "[REDACTED]" in text
        assert text.startswith("leak>>") and text.endswith("<<done")
    token_shaped = redaction._scrub_secrets("oops 999888:ABCDEFghij1234567890XY end")
    assert "999888:ABCDEFghij1234567890XY" not in token_shaped
    url_token = redaction._scrub_secrets(
        "GET https://api.telegram.org/bot999888:ABCDEFghij1234567890XY/getMe"
    )
    assert "999888:ABCDEFghij1234567890XY" not in url_token
    assert "[REDACTED_TOKEN]" in url_token
    database_shaped = redaction._scrub_secrets(
        "oops postgresql://user:hunter2@host/db end"
    )
    assert "hunter2" not in database_shaped
    assert "://[REDACTED]@" in database_shaped


def test_env_list_accepts_csv_and_literal_list_identically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TC_WAVE_LIST", "alpha, beta ,gamma")
    from_csv = _env_list("TC_WAVE_LIST")
    monkeypatch.setenv("TC_WAVE_LIST", '["alpha", "beta", "gamma"]')
    from_literal = _env_list("TC_WAVE_LIST")
    assert from_csv == ["alpha", "beta", "gamma"]
    assert from_literal == from_csv


def test_parse_chat_id_accepts_plain_and_thread_forms() -> None:
    assert parse_chat_id("-100123") == (-100123, None)
    assert parse_chat_id("-100123/42") == (-100123, 42)
    assert parse_chat_id("") == (0, None)
    assert parse_chat_id("not-a-chat") == (0, None)


def test_cfg_prefixes_is_immutable() -> None:
    first = cfg.prefixes
    with pytest.raises(AttributeError):
        first.append("__mutant__")  # type: ignore[attr-defined]
    assert "__mutant__" not in cfg.prefixes
