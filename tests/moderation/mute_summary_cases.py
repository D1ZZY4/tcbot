# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The mute outcome names the groups where the restriction did not land."""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace
from typing import Any

import pytest

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper.pipelines import mute_executor


class _Bot:
    def __init__(self) -> None:
        self.edits: list[str] = []

    async def edit_message_text(
        self, chat_id: Any, message_id: Any, rich_message: Any = None, **kwargs: Any
    ) -> None:
        self.edits.append(str(getattr(rich_message, "html", "") or rich_message))

    async def resolve_peer(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def restrict_chat_member(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def send_message(self, *args: Any, **kwargs: Any) -> Any:
        return object()


def test_a_partial_mute_names_the_failed_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    groups = [
        {"chat_id": 1, "title": "Landed"},
        {"chat_id": 2, "title": "Gone"},
    ]

    async def _locale(update: Any) -> str:
        return "en-US"

    async def _no_refusal(*args: Any, **kwargs: Any) -> None:
        return None

    async def _groups() -> list[dict[str, Any]]:
        return groups

    async def _no_ban(_user_id: int) -> None:
        return None

    async def _record(*args: Any, **kwargs: Any) -> tuple[int, int]:
        return 1, 24

    async def _demote(*args: Any, **kwargs: Any) -> None:
        return None

    async def _no_role(*args: Any, **kwargs: Any) -> None:
        # * The post-demote verify read must land on "no role" here; a
        # * failed read now aborts fail-closed before the record write.
        return None

    async def _no_delivery(*args: Any, **kwargs: Any) -> bool:
        return False

    async def _report(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "status": "partial",
            "targets": [
                {"status": "succeeded", "chat_id": 1},
                {
                    "status": "failed",
                    "chat_id": 2,
                    "title": "Gone",
                    "last_error_detail": "chat not found",
                },
            ],
        }

    async def _send_log(*args: Any, **kwargs: Any) -> None:
        return None

    # * The deployment's primary group would join the scope and change the
    # * total this test asserts; pin it off so the case stays hermetic.
    monkeypatch.setattr(mute_executor, "cfg", dataclasses.replace(cfg, main_group=0))
    monkeypatch.setattr(mute_executor, "locale_for_update", _locale)
    monkeypatch.setattr(mute_executor.guards, "enforcement_refusal", _no_refusal)
    monkeypatch.setattr(db.groups_db, "active_groups", _groups)
    monkeypatch.setattr(db.mutes_db, "record_mute", _record)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _no_ban)
    monkeypatch.setattr(mute_executor, "demote_before_enforcement", _demote)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _no_role)
    monkeypatch.setattr(mute_executor, "deliver_queued_run", _no_delivery)
    monkeypatch.setattr(db.moderation_delivery, "run_report", _report)
    monkeypatch.setattr(mute_executor, "send_log", _send_log)

    bot = _Bot()
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=1),
        effective_message=None,
    )
    meta = {
        "mute_target_id": 42,
        "mute_target_fname": "Target",
        "mute_admin_id": 7,
        "mute_admin_fname": "Admin",
        "mute_reason": "spam",
        "mute_duration": None,
        "mute_proof_msgs": None,
        "mute_prompt_chat": 1,
        "mute_prompt_id": 5,
    }

    asyncio.run(mute_executor.execute_mute(bot, update, meta))  # type: ignore[arg-type]

    assert bot.edits
    assert "Gone" in bot.edits[-1]
    assert "(1/2 applied)" in bot.edits[-1]


def test_a_failed_demote_verify_read_aborts_the_mute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient verify-read failure must not record a mute past a surviving role."""
    recorded: list[Any] = []

    async def _locale(update: Any) -> str:
        return "en-US"

    async def _no_refusal(*args: Any, **kwargs: Any) -> None:
        return None

    async def _groups() -> list[dict[str, Any]]:
        return [{"chat_id": 1, "title": "G"}]

    async def _no_ban(_user_id: int) -> None:
        return None

    async def _record(*args: Any, **kwargs: Any) -> tuple[int, int]:
        recorded.append(args)
        return 1, 24

    async def _demote(*args: Any, **kwargs: Any) -> None:
        return None

    async def _verify_fails(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("role store blip")

    monkeypatch.setattr(mute_executor, "cfg", dataclasses.replace(cfg, main_group=0))
    monkeypatch.setattr(mute_executor, "locale_for_update", _locale)
    monkeypatch.setattr(mute_executor.guards, "enforcement_refusal", _no_refusal)
    monkeypatch.setattr(db.groups_db, "active_groups", _groups)
    monkeypatch.setattr(db.mutes_db, "record_mute", _record)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _no_ban)
    monkeypatch.setattr(mute_executor, "demote_before_enforcement", _demote)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _verify_fails)

    bot = _Bot()
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=1),
        effective_message=None,
    )
    meta = {
        "mute_target_id": 42,
        "mute_target_fname": "Target",
        "mute_admin_id": 7,
        "mute_admin_fname": "Admin",
        "mute_reason": "spam",
        "mute_duration": None,
        "mute_proof_msgs": None,
        "mute_prompt_chat": 1,
        "mute_prompt_id": 5,
    }

    asyncio.run(mute_executor.execute_mute(bot, update, meta))  # type: ignore[arg-type]

    assert recorded == []
    assert bot.edits
