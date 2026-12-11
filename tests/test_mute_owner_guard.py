# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The protected-target gate runs once, before the durable mute is committed."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from tcbot import database as db
from tcbot.modules.helper.pipelines import mute_executor


class _FakeBot:
    def __init__(self) -> None:
        self.edits: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.restricts: list[tuple[Any, ...]] = []

    async def edit_message_text(self, *args: Any, **kwargs: Any) -> object:
        self.edits.append((args, kwargs))
        return object()

    async def restrict_chat_member(self, *args: Any, **kwargs: Any) -> bool:
        self.restricts.append(args)
        return True

    async def send_message(self, *args: Any, **kwargs: Any) -> object:
        return object()


class _FakeChat:
    id = 22


@pytest.fixture(autouse=True)
def _no_active_ban(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide the mute path with a target that has no active ban."""

    async def _none(_user_id: int) -> None:
        return None

    monkeypatch.setattr(db.bans_db, "get_active_ban", _none)


class _FakeUpdate:
    effective_chat = _FakeChat()


def _meta() -> dict[str, Any]:
    return {
        "mute_target_id": 33,
        "mute_admin_id": 1,
        "mute_target_fname": "Target",
        "mute_reason": "spam",
        "mute_duration": timedelta(hours=1),
        "mute_proof_msgs": None,
        "mute_prompt_chat": 22,
        "mute_prompt_id": 44,
    }


def test_a_target_promoted_to_owner_before_the_write_stops_the_mute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pre-write Owner verdict must leave no mute record and no delivery."""

    async def _locale(_update: Any) -> str:
        return "en-US"

    async def _groups() -> list[dict[str, Any]]:
        return [{"chat_id": 101, "title": "Group A"}]

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        return "moderator" if user_id == 1 else None

    async def _demote(*args: Any, **kwargs: Any) -> str:
        return "owner"

    written: list[tuple[Any, ...]] = []
    delivered: list[int] = []
    prompts: list[list[Any]] = []

    async def _record(*args: Any, **kwargs: Any) -> tuple[int, int]:
        written.append(args)
        return 1, 55

    async def _deliver(_bot: Any, run_id: int) -> bool:
        delivered.append(run_id)
        return True

    async def _prompt(*args: Any, **kwargs: Any) -> None:
        prompts.append(list(args))

    monkeypatch.setattr(mute_executor, "locale_for_update", _locale)
    monkeypatch.setattr(db.groups_db, "active_groups", _groups)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(mute_executor, "demote_before_enforcement", _demote)
    monkeypatch.setattr(db.mutes_db, "record_mute", _record)
    monkeypatch.setattr(mute_executor, "deliver_queued_run", _deliver)
    monkeypatch.setattr(mute_executor, "safe_edit_message", _prompt)

    bot = _FakeBot()
    asyncio.run(
        mute_executor.execute_mute(
            bot,  # type: ignore[arg-type]
            _FakeUpdate(),  # type: ignore[arg-type]
            _meta(),  # type: ignore[arg-type]
        )
    )

    assert written == []
    assert delivered == []
    assert bot.restricts == []
    assert len(prompts) == 1
    assert "refuse.mute.owner" not in str(prompts[0])


def test_an_executor_demoted_during_the_gate_cannot_file_a_mute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The demote gate's awaits must be covered by a fresh rank check."""

    async def _locale(_update: Any) -> str:
        return "en-US"

    async def _groups() -> list[dict[str, Any]]:
        return [{"chat_id": 101, "title": "Group A"}]

    state = {"executor": "moderator"}

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        return state["executor"] if user_id == 1 else None

    async def _demote(*args: Any, **kwargs: Any) -> str | None:
        state["executor"] = "user"
        return None

    written: list[tuple[Any, ...]] = []

    async def _record(*args: Any, **kwargs: Any) -> tuple[int, int]:
        written.append(args)
        return 1, 55

    async def _prompt(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(mute_executor, "locale_for_update", _locale)
    monkeypatch.setattr(db.groups_db, "active_groups", _groups)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(mute_executor, "demote_before_enforcement", _demote)
    monkeypatch.setattr(db.mutes_db, "record_mute", _record)
    monkeypatch.setattr(mute_executor, "safe_edit_message", _prompt)

    bot = _FakeBot()
    asyncio.run(
        mute_executor.execute_mute(
            bot,  # type: ignore[arg-type]
            _FakeUpdate(),  # type: ignore[arg-type]
            _meta(),  # type: ignore[arg-type]
        )
    )

    assert written == []
    assert bot.restricts == []


def test_a_late_owner_verdict_cannot_hide_a_committed_mute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A post-commit owner verdict must not suppress the queued delivery.

    The mute decision and its durable run are written together. Once that
    write succeeds, a later protected-target check cannot retract the run,
    so the executor must not return as if the action had been refused. The
    only authoritative gate is the one before the decision write.
    """

    async def _locale(_update: Any) -> str:
        return "en-US"

    async def _groups() -> list[dict[str, Any]]:
        return [{"chat_id": 101, "title": "Group A"}]

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        return "moderator" if user_id == 1 else None

    gate_calls: list[int] = []

    async def _demote(*args: Any, **kwargs: Any) -> str:
        gate_calls.append(1)
        # * The first call is the pre-write gate; a second call models the
        # * late promotion that the old post-write check claimed to stop.
        return "moderator" if len(gate_calls) == 1 else "owner"

    written: list[tuple[Any, ...]] = []

    async def _record(*args: Any, **kwargs: Any) -> tuple[int, int]:
        written.append(args)
        return 1, 55

    delivered: list[int] = []

    async def _deliver(_bot: Any, run_id: int) -> bool:
        delivered.append(run_id)
        return True

    async def _report(run_id: int) -> dict[str, Any]:
        return {
            "id": run_id,
            "target_count": 1,
            "failed_count": 0,
            "succeeded_count": 1,
            "skipped_count": 0,
            "targets": [
                {"chat_id": 101, "status": "succeeded", "title": "Group A"},
            ],
        }

    async def _send_log(*args: Any, **kwargs: Any) -> object:
        return object()

    monkeypatch.setattr(mute_executor, "locale_for_update", _locale)
    monkeypatch.setattr(db.groups_db, "active_groups", _groups)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(mute_executor, "demote_before_enforcement", _demote)
    monkeypatch.setattr(db.mutes_db, "record_mute", _record)
    monkeypatch.setattr(mute_executor, "deliver_queued_run", _deliver)
    monkeypatch.setattr(db.moderation_delivery, "run_report", _report)
    monkeypatch.setattr(mute_executor, "send_log", _send_log)

    bot = _FakeBot()
    asyncio.run(
        mute_executor.execute_mute(
            bot,  # type: ignore[arg-type]
            _FakeUpdate(),  # type: ignore[arg-type]
            _meta(),  # type: ignore[arg-type]
        )
    )

    assert len(gate_calls) == 1
    assert len(written) == 1
    assert delivered == [55]
    assert bot.restricts == []


def test_a_role_surviving_the_demote_gate_stops_the_mute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful verify read that still finds a role refuses the write."""

    async def _locale(_update: Any) -> str:
        return "en-US"

    async def _groups() -> list[dict[str, Any]]:
        return [{"chat_id": 101, "title": "Group A"}]

    state = {"target": None}

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        if user_id == 1:
            return "moderator"
        return state["target"]

    async def _demote(*args: Any, **kwargs: Any) -> str:
        state["target"] = "moderator"
        return "moderator"

    written: list[tuple[Any, ...]] = []

    async def _record(*args: Any, **kwargs: Any) -> tuple[int, int]:
        written.append(args)
        return 1, 55

    async def _prompt(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(mute_executor, "locale_for_update", _locale)
    monkeypatch.setattr(db.groups_db, "active_groups", _groups)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(mute_executor, "demote_before_enforcement", _demote)
    monkeypatch.setattr(db.mutes_db, "record_mute", _record)
    monkeypatch.setattr(mute_executor, "safe_edit_message", _prompt)

    bot = _FakeBot()
    asyncio.run(
        mute_executor.execute_mute(
            bot,  # type: ignore[arg-type]
            _FakeUpdate(),  # type: ignore[arg-type]
            _meta(),  # type: ignore[arg-type]
        )
    )

    assert written == []
    assert bot.restricts == []


def test_an_in_transaction_ban_refusal_stops_the_mute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ActiveBanPresent from the write maps to the banned-target notice."""

    async def _locale(_update: Any) -> str:
        return "en-US"

    async def _groups() -> list[dict[str, Any]]:
        return [{"chat_id": 101, "title": "Group A"}]

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        return "moderator" if user_id == 1 else None

    async def _demote(*args: Any, **kwargs: Any) -> None:
        return None

    async def _record(*args: Any, **kwargs: Any) -> tuple[int, int]:
        raise db.mutes_db.ActiveBanPresent(33)

    delivered: list[int] = []
    prompts: list[list[Any]] = []

    async def _deliver(_bot: Any, run_id: int) -> bool:
        delivered.append(run_id)
        return True

    async def _prompt(*args: Any, **kwargs: Any) -> None:
        prompts.append(list(args))

    monkeypatch.setattr(mute_executor, "locale_for_update", _locale)
    monkeypatch.setattr(db.groups_db, "active_groups", _groups)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(mute_executor, "demote_before_enforcement", _demote)
    monkeypatch.setattr(db.mutes_db, "record_mute", _record)
    monkeypatch.setattr(mute_executor, "deliver_queued_run", _deliver)
    monkeypatch.setattr(mute_executor, "safe_edit_message", _prompt)

    bot = _FakeBot()
    asyncio.run(
        mute_executor.execute_mute(
            bot,  # type: ignore[arg-type]
            _FakeUpdate(),  # type: ignore[arg-type]
            _meta(),  # type: ignore[arg-type]
        )
    )

    assert delivered == []
    assert bot.restricts == []
    assert len(prompts) == 1
    assert "active federation ban" in str(prompts[0])


def test_the_entry_ban_and_group_reads_settle_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ban read waits on the group read, so only concurrency completes."""

    async def _setup() -> tuple[_FakeBot, list[tuple[Any, ...]], list[int]]:
        gate = asyncio.Event()

        async def _locale(_update: Any) -> str:
            return "en-US"

        async def _ban(user_id: int) -> None:
            # * The executor's own-ban read in the enforcement verdict is
            # * clean and immediate; only the target read waits on the
            # * group read, which is the settle-together property under test.
            if user_id == 1:
                return
            await asyncio.wait_for(gate.wait(), timeout=2)

        async def _groups() -> list[dict[str, Any]]:
            gate.set()
            return [{"chat_id": 101, "title": "Group A"}]

        async def _role(user_id: int, *, fresh: bool = False) -> str | None:
            return "moderator" if user_id == 1 else None

        async def _demote(*args: Any, **kwargs: Any) -> None:
            return None

        written: list[tuple[Any, ...]] = []

        async def _record(*args: Any, **kwargs: Any) -> tuple[int, int]:
            written.append(args)
            return 1, 55

        delivered: list[int] = []

        async def _deliver(_bot: Any, run_id: int) -> bool:
            delivered.append(run_id)
            return True

        async def _report(run_id: int) -> dict[str, Any]:
            return {
                "id": run_id,
                "target_count": 1,
                "failed_count": 0,
                "succeeded_count": 1,
                "skipped_count": 0,
                "targets": [
                    {"chat_id": 101, "status": "succeeded", "title": "Group A"},
                ],
            }

        async def _send_log(*args: Any, **kwargs: Any) -> object:
            return object()

        monkeypatch.setattr(mute_executor, "locale_for_update", _locale)
        monkeypatch.setattr(db.bans_db, "get_active_ban", _ban)
        monkeypatch.setattr(db.groups_db, "active_groups", _groups)
        monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
        monkeypatch.setattr(mute_executor, "demote_before_enforcement", _demote)
        monkeypatch.setattr(db.mutes_db, "record_mute", _record)
        monkeypatch.setattr(mute_executor, "deliver_queued_run", _deliver)
        monkeypatch.setattr(db.moderation_delivery, "run_report", _report)
        monkeypatch.setattr(mute_executor, "send_log", _send_log)

        bot = _FakeBot()
        await mute_executor.execute_mute(
            bot,  # type: ignore[arg-type]
            _FakeUpdate(),  # type: ignore[arg-type]
            _meta(),  # type: ignore[arg-type]
        )
        return bot, written, delivered

    bot, written, delivered = asyncio.run(_setup())

    assert len(written) == 1
    assert delivered == [55]
    assert bot.restricts == []
