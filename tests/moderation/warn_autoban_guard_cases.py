# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Warn threshold ban fails closed when the target role lookup blows up."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from tcbot import database as db
from tcbot.modules.helper.pipelines import warn_executor
from tcbot.modules.helper.pipelines.proof_post import ProofUpload


class _FakeMsg:
    """Message double recording replies."""

    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply_text(self, text: str, **kwargs: Any) -> object:
        self.replies.append(text)
        return object()


def _boom(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("must not run on role-lookup failure")


def test_threshold_ban_aborts_on_role_lookup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _locale(_update: Any) -> str:
        return "en-US"

    async def _role_lookup(user_id: int, *, fresh: bool = False) -> object:
        raise RuntimeError("db blip")

    msg = _FakeMsg()
    _update = SimpleNamespace(
        effective_message=msg,
        effective_chat=SimpleNamespace(id=22, title="Group", type="supergroup"),
        effective_user=SimpleNamespace(id=1, first_name="Admin"),
    )
    ctx = SimpleNamespace(
        bot=SimpleNamespace(),
        user_data={},
        effective_message=msg,
        effective_chat=_update.effective_chat,
        effective_user=_update.effective_user,
    )

    async def _add_warn(*args: Any, **kwargs: Any) -> int:
        return 3

    async def _executor_ban(user_id: int) -> None:
        # * The verdict reads the executor's own ban alongside the failing
        # * roles; only the executor (id 1, clean) may reach the assertion
        # * stub, the target ban read must never run.
        if user_id == 1:
            return
        raise AssertionError("must not run on role-lookup failure")

    monkeypatch.setattr(warn_executor, "locale_for_update", _locale)
    monkeypatch.setattr(db.warns_db, "add_warn", _add_warn)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role_lookup)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _executor_ban)
    monkeypatch.setattr(db.groups_db, "active_groups", _boom)

    asyncio.run(
        warn_executor.execute_warn(
            ctx,  # type: ignore[arg-type]
            42,
            "Target",
            "spam",
        )
    )

    assert len(msg.replies) == 1


class _FakeBot:
    """Bot double fanning one successful ban plus log and DM posts."""

    def __init__(self) -> None:
        self.sent: list[tuple[Any, ...]] = []

    async def send_message(self, *args: Any, **kwargs: Any) -> Any:
        self.sent.append((args, kwargs))

        class _Sent:
            message_id = 99

        return _Sent()

    async def resolve_peer(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def ban_chat_member(self, *args: Any, **kwargs: Any) -> bool:
        return True


def test_threshold_ban_stores_warn_proof_on_ban_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[dict[str, Any]] = []

    async def _locale(_update: Any) -> str:
        return "en-US"

    async def _add_warn(*args: Any, **kwargs: Any) -> int:
        return 3

    async def _upload(*args: Any, **kwargs: Any) -> ProofUpload:
        return ProofUpload(message_id=77, link="https://t.me/c/1/77")

    async def _role_lookup(user_id: int, *, fresh: bool = False) -> str | None:
        # * The executor is a Moderator; the target holds no role, so the
        # * enforcement-time rank check passes.
        return "moderator" if user_id == 1 else None

    async def _groups() -> list[dict[str, Any]]:
        return [{"chat_id": 5, "title": "Group"}]

    async def _no_ban(user_id: int) -> None:
        return None

    async def _create_ban(
        target_id: int,
        reason: str,
        admin_id: int,
        proof_msg_id: int,
        log_msg_id: int,
        *args: Any,
        **kwargs: Any,
    ) -> dict[str, Any]:
        created.append(
            {
                "proof_msg_id": proof_msg_id,
                "action_origin": kwargs.get("action_origin"),
                "origin_chat_id": kwargs.get("origin_chat_id"),
            }
        )
        return {"ban_id": "b1"}

    async def _set_log(ban_id: str, log_msg_id: int) -> None:
        return None

    monkeypatch.setattr(warn_executor, "locale_for_update", _locale)
    monkeypatch.setattr(warn_executor, "upload_proof_for_action", _upload)
    monkeypatch.setattr(db.warns_db, "add_warn", _add_warn)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role_lookup)
    monkeypatch.setattr(db.groups_db, "active_groups", _groups)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _no_ban)
    monkeypatch.setattr(db.bans_db, "create_ban", _create_ban)
    monkeypatch.setattr(db.bans_db, "set_log_message_id", _set_log)

    msg = _FakeMsg()
    _update = SimpleNamespace(
        effective_message=msg,
        effective_chat=SimpleNamespace(id=22, title="Group", type="supergroup"),
        effective_user=SimpleNamespace(id=1, first_name="Admin"),
    )
    ctx = SimpleNamespace(
        bot=_FakeBot(),
        user_data={},
        effective_message=msg,
        effective_chat=_update.effective_chat,
        effective_user=_update.effective_user,
    )
    asyncio.run(
        warn_executor.execute_warn(
            ctx,  # type: ignore[arg-type]
            42,
            "Target",
            "spam",
            proof_msgs=[object()],  # type: ignore[arg-type]
        )
    )

    # * The threshold ban is an automated decision, so it is recorded
    # * with that origin and it keeps the chat it came from.
    assert created == [
        {
            "proof_msg_id": 77,
            "action_origin": "automated",
            "origin_chat_id": 22,
        }
    ]
    assert len(msg.replies) == 1


def test_threshold_ban_rechecks_the_executor_before_the_demote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A moderator demoted during the threshold reads cannot strip a role.

    The rank gate must sit immediately before the enforcement-time demote.
    An earlier check preceded the warning write and cannot authorize a role
    removal that happens after those awaits.
    """
    created: list[int] = []
    checked: list[str] = []
    demoted: list[int] = []

    async def _locale(_update: Any) -> str:
        return "en-US"

    async def _add_warn(*args: Any, **kwargs: Any) -> int:
        return 3

    async def _refusal(
        _admin_id: int,
        _target_id: int,
        *,
        min_role: str,
        action: str,
        locale: str | None,
        supplied_target_role: Any = None,
    ) -> str | None:
        _ = supplied_target_role
        checked.append(action)
        return "rank refused" if len(checked) == 3 else None

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        return "moderator" if user_id == 1 else None

    async def _demote(
        bot: Any,
        target_id: int,
        target_fname: str,
        *,
        trigger: str,
        executor_id: int = 0,
        executor_fname: str = "",
    ) -> str | None:
        _ = (bot, target_fname, trigger, executor_id, executor_fname)
        demoted.append(target_id)
        return "moderator"

    async def _create_ban(*args: Any, **kwargs: Any) -> dict[str, Any]:
        created.append(1)
        return {"ban_id": "b1"}

    async def _groups() -> list[dict[str, Any]]:
        return [{"chat_id": 5, "title": "Group"}]

    async def _no_ban(user_id: int) -> None:
        return None

    monkeypatch.setattr(warn_executor, "locale_for_update", _locale)
    monkeypatch.setattr(db.warns_db, "add_warn", _add_warn)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(warn_executor.guards, "enforcement_refusal", _refusal)
    monkeypatch.setattr(warn_executor, "demote_before_enforcement", _demote)
    monkeypatch.setattr(db.groups_db, "active_groups", _groups)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _no_ban)
    monkeypatch.setattr(db.bans_db, "create_ban", _create_ban)

    msg = _FakeMsg()
    ctx = SimpleNamespace(
        bot=_FakeBot(),
        user_data={},
        effective_message=msg,
        effective_chat=SimpleNamespace(id=22, title="Group", type="supergroup"),
        effective_user=SimpleNamespace(id=1, first_name="Admin"),
    )
    asyncio.run(
        warn_executor.execute_warn(
            ctx,  # type: ignore[arg-type]
            42,
            "Target",
            "spam",
        )
    )

    assert checked[-1] == "Warn threshold demote"
    assert demoted == []
    assert created == []
    assert len(msg.replies) == 1


def test_threshold_ban_demotes_at_enforcement_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A target promoted after the role read must lose the rank before the ban.

    The staff exemption reads the target role first. A promotion in that
    window would otherwise leave federation rank after the automatic ban;
    every other enforcement path re-checks at fan-out time.
    """
    demoted: list[tuple[int, str]] = []

    async def _locale(_update: Any) -> str:
        return "en-US"

    async def _add_warn(*args: Any, **kwargs: Any) -> int:
        return 3

    async def _role_lookup(user_id: int, *, fresh: bool = False) -> str | None:
        return "moderator" if user_id == 1 else None

    async def _groups() -> list[dict[str, Any]]:
        return [{"chat_id": 5, "title": "Group"}]

    async def _no_ban(user_id: int) -> None:
        return None

    async def _create_ban(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"ban_id": "b1"}

    async def _set_log(ban_id: str, log_msg_id: int) -> None:
        return None

    async def _clear_all(user_id: int) -> int:
        return 1

    async def _demote(
        bot: Any,
        target_id: int,
        target_fname: str,
        *,
        trigger: str,
        executor_id: int = 0,
        executor_fname: str = "",
    ) -> str | None:
        demoted.append((target_id, trigger))
        return "moderator"

    monkeypatch.setattr(warn_executor, "locale_for_update", _locale)
    monkeypatch.setattr(db.warns_db, "add_warn", _add_warn)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role_lookup)
    monkeypatch.setattr(db.groups_db, "active_groups", _groups)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _no_ban)
    monkeypatch.setattr(db.bans_db, "create_ban", _create_ban)
    monkeypatch.setattr(db.bans_db, "set_log_message_id", _set_log)
    monkeypatch.setattr(warn_executor, "demote_before_enforcement", _demote)

    msg = _FakeMsg()
    _update = SimpleNamespace(
        effective_message=msg,
        effective_chat=SimpleNamespace(id=22, title="Group", type="supergroup"),
        effective_user=SimpleNamespace(id=1, first_name="Admin"),
    )
    ctx = SimpleNamespace(
        bot=_FakeBot(),
        user_data={},
        effective_message=msg,
        effective_chat=_update.effective_chat,
        effective_user=_update.effective_user,
    )
    asyncio.run(
        warn_executor.execute_warn(
            ctx,  # type: ignore[arg-type]
            42,
            "Target",
            "spam",
        )
    )

    # * The enforcement re-check precedes a real threshold ban, so its DM
    # * wording must never claim the target was spared a ban.
    assert demoted == [(42, "ban")]


def test_threshold_ban_proceeds_when_the_exemption_demote_is_a_no_op(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrently demoted target is no longer staff and must be banned.

    The staff exemption reads the role before the conditional demote. When
    another process removes it in that window, the conditional write clears
    no row; the target is no longer exempt, so the threshold ban must run.
    """
    created: list[int] = []
    role_reads = 0

    async def _locale(_update: Any) -> str:
        return "en-US"

    async def _add_warn(*args: Any, **kwargs: Any) -> int:
        return 3

    async def _no_refusal(*args: Any, **kwargs: Any) -> str | None:
        return None

    async def _role_lookup(user_id: int, *, fresh: bool = False) -> str | None:
        nonlocal role_reads
        if user_id != 42:
            return "moderator" if user_id == 1 else None
        role_reads += 1
        return "moderator" if role_reads == 1 else None

    async def _no_enforcement(*args: Any, **kwargs: Any) -> str | None:
        return None

    async def _groups() -> list[dict[str, Any]]:
        return []

    async def _no_ban(user_id: int) -> None:
        return None

    async def _create_ban(*args: Any, **kwargs: Any) -> dict[str, Any]:
        created.append(1)
        return {"ban_id": "b1"}

    async def _send_log(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(id=9)

    async def _no_set_log(ban_id: str, log_msg_id: int) -> None:
        return None

    monkeypatch.setattr(warn_executor, "locale_for_update", _locale)
    monkeypatch.setattr(db.warns_db, "add_warn", _add_warn)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role_lookup)
    monkeypatch.setattr(warn_executor.guards, "enforcement_refusal", _no_refusal)
    monkeypatch.setattr(warn_executor, "demote_before_enforcement", _no_enforcement)
    monkeypatch.setattr(db.groups_db, "active_groups", _groups)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _no_ban)
    monkeypatch.setattr(db.bans_db, "create_ban", _create_ban)
    monkeypatch.setattr(db.bans_db, "set_log_message_id", _no_set_log)
    monkeypatch.setattr(warn_executor, "send_log", _send_log)

    msg = _FakeMsg()
    ctx = SimpleNamespace(
        bot=_FakeBot(),
        user_data={},
        effective_message=msg,
        effective_chat=SimpleNamespace(id=22, title="Group", type="supergroup"),
        effective_user=SimpleNamespace(id=1, first_name="Admin"),
    )
    asyncio.run(
        warn_executor.execute_warn(
            ctx,  # type: ignore[arg-type]
            42,
            "Target",
            "spam",
        )
    )

    assert created == [1]


def test_threshold_ban_aborts_when_the_demote_verify_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed threshold verify read files no ban (fail-closed, like the worker)."""
    created: list[int] = []
    warned: list[int] = []
    target_reads = {"count": 0}

    async def _locale(_update: Any) -> str:
        return "en-US"

    async def _add_warn(*args: Any, **kwargs: Any) -> int:
        warned.append(1)
        return 3

    async def _no_refusal(*args: Any, **kwargs: Any) -> str | None:
        return None

    async def _role_lookup(user_id: int, *, fresh: bool = False) -> str | None:
        if user_id == 1:
            return "moderator"
        target_reads["count"] += 1
        if target_reads["count"] >= 2:
            # * The threshold role read is first; the post-demote verify
            # * read before filing is the second target read.
            raise RuntimeError("role store blip")
        return None

    async def _no_enforcement(*args: Any, **kwargs: Any) -> str | None:
        return None

    async def _groups() -> list[dict[str, Any]]:
        return [{"chat_id": 5, "title": "Group"}]

    async def _no_ban(user_id: int) -> None:
        return None

    async def _create_ban(*args: Any, **kwargs: Any) -> dict[str, Any]:
        created.append(1)
        return {"ban_id": "b1"}

    monkeypatch.setattr(warn_executor, "locale_for_update", _locale)
    monkeypatch.setattr(db.warns_db, "add_warn", _add_warn)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role_lookup)
    monkeypatch.setattr(warn_executor.guards, "enforcement_refusal", _no_refusal)
    monkeypatch.setattr(warn_executor, "demote_before_enforcement", _no_enforcement)
    monkeypatch.setattr(db.groups_db, "active_groups", _groups)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _no_ban)
    monkeypatch.setattr(db.bans_db, "create_ban", _create_ban)

    msg = _FakeMsg()
    ctx = SimpleNamespace(
        bot=_FakeBot(),
        user_data={},
        effective_message=msg,
        effective_chat=SimpleNamespace(id=22, title="Group", type="supergroup"),
        effective_user=SimpleNamespace(id=1, first_name="Admin"),
    )
    asyncio.run(
        warn_executor.execute_warn(
            ctx,  # type: ignore[arg-type]
            42,
            "Target",
            "spam",
        )
    )

    assert warned == [1]
    assert created == []
    assert len(msg.replies) == 1


def test_threshold_ban_still_exempts_a_target_that_keeps_the_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed demote for a target that still holds rank must not ban them."""
    created: list[int] = []

    async def _locale(_update: Any) -> str:
        return "en-US"

    async def _add_warn(*args: Any, **kwargs: Any) -> int:
        return 3

    async def _no_refusal(*args: Any, **kwargs: Any) -> str | None:
        return None

    async def _role_lookup(user_id: int, *, fresh: bool = False) -> str | None:
        return "moderator" if user_id in (1, 42) else None

    async def _no_enforcement(*args: Any, **kwargs: Any) -> str | None:
        return None

    async def _create_ban(*args: Any, **kwargs: Any) -> dict[str, Any]:
        created.append(1)
        return {"ban_id": "b1"}

    monkeypatch.setattr(warn_executor, "locale_for_update", _locale)
    monkeypatch.setattr(db.warns_db, "add_warn", _add_warn)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role_lookup)
    monkeypatch.setattr(warn_executor.guards, "enforcement_refusal", _no_refusal)
    monkeypatch.setattr(warn_executor, "demote_before_enforcement", _no_enforcement)
    monkeypatch.setattr(db.bans_db, "create_ban", _create_ban)

    msg = _FakeMsg()
    ctx = SimpleNamespace(
        bot=_FakeBot(),
        user_data={},
        effective_message=msg,
        effective_chat=SimpleNamespace(id=22, title="Group", type="supergroup"),
        effective_user=SimpleNamespace(id=1, first_name="Admin"),
    )
    asyncio.run(
        warn_executor.execute_warn(
            ctx,  # type: ignore[arg-type]
            42,
            "Target",
            "spam",
        )
    )

    assert created == []
    assert len(msg.replies) == 1
