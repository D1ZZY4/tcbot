# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Executor checks fail closed and origin guards enforce federation scope."""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tcbot import cfg
from tcbot import database as db
from tcbot.modules.helper import guards, targets
from tcbot.modules.helper.decorators import auth
from tcbot.modules.helper.guards import require_federation_origin, resolve_and_check


def _msg(chat_type: str = "group", chat_id: int = -1001) -> Any:
    return SimpleNamespace(chat=SimpleNamespace(type=chat_type, id=chat_id))


def test_owner_access_survives_a_failed_role_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner id alone admits the operator when the role read fails."""

    async def _owner(_uid: int, **_kwargs: Any) -> bool:
        return True

    async def _role(_uid: int, **_kwargs: Any) -> str:
        raise RuntimeError("role store down")

    monkeypatch.setattr(db.users_roles, "is_owner", _owner)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)

    verdict = asyncio.run(guards.staff_access(1, min_role="owner"))

    assert verdict is guards.StaffAccess.ALLOWED


def test_staff_access_survives_a_failed_owner_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed owner read falls back to the role the role store returned."""

    async def _owner(_uid: int, **_kwargs: Any) -> bool:
        raise RuntimeError("owner store down")

    async def _role(_uid: int, **_kwargs: Any) -> str:
        return "admin"

    async def _ban(_uid: int) -> None:
        return None

    monkeypatch.setattr(db.users_roles, "is_owner", _owner)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _ban)

    verdict = asyncio.run(guards.staff_access(1, min_role="moderator"))

    assert verdict is guards.StaffAccess.ALLOWED


def test_staff_access_denies_a_banned_role_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rank alone must not admit a role holder under an active federation ban."""

    async def _owner(_uid: int, **_kwargs: Any) -> bool:
        return False

    async def _role(_uid: int, **_kwargs: Any) -> str:
        return "admin"

    async def _ban(_uid: int) -> dict[str, Any]:
        return {"id": 7}

    monkeypatch.setattr(db.users_roles, "is_owner", _owner)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _ban)

    verdict = asyncio.run(guards.staff_access(1, min_role="moderator"))

    assert verdict is guards.StaffAccess.DENIED


def test_staff_access_fails_closed_on_a_ban_lookup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreadable ban read is a retry, never an assumption of clean."""

    async def _owner(_uid: int, **_kwargs: Any) -> bool:
        return False

    async def _role(_uid: int, **_kwargs: Any) -> str:
        return "admin"

    async def _ban(_uid: int) -> None:
        raise RuntimeError("database down")

    monkeypatch.setattr(db.users_roles, "is_owner", _owner)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _ban)

    verdict = asyncio.run(guards.staff_access(1, min_role="moderator"))

    assert verdict is guards.StaffAccess.LOOKUP_FAILED


def test_staff_access_reports_a_failed_owner_read_as_a_lookup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed owner read must not be reported as a rank denial."""

    async def _owner(_uid: int, **_kwargs: Any) -> bool:
        raise RuntimeError("owner store down")

    async def _role(_uid: int, **_kwargs: Any) -> str | None:
        return None

    monkeypatch.setattr(db.users_roles, "is_owner", _owner)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)

    verdict = asyncio.run(guards.staff_access(1, min_role="moderator"))

    assert verdict is guards.StaffAccess.LOOKUP_FAILED


def test_staff_access_reports_a_double_lookup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When neither store answers, the caller must ask the user to retry."""

    async def _boom(_uid: int, **_kwargs: Any) -> bool:
        raise RuntimeError("database down")

    monkeypatch.setattr(db.users_roles, "is_owner", _boom)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _boom)

    verdict = asyncio.run(guards.staff_access(1, min_role="moderator"))

    assert verdict is guards.StaffAccess.LOOKUP_FAILED


class _ReplyLog:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def reply(self, msg: Any, text: str, **kwargs: Any) -> None:
        self.texts.append(text)


def _install(monkeypatch: pytest.MonkeyPatch, log: _ReplyLog) -> None:
    async def _locale(*args: Any) -> str:
        return "en-US"

    async def _safe_reply(msg: Any, text: str, **kwargs: Any) -> None:
        await log.reply(msg, text, **kwargs)

    monkeypatch.setattr(guards, "effective_locale", _locale)
    monkeypatch.setattr(guards, "reply_rich", _safe_reply)
    monkeypatch.setattr(targets, "reply_rich", _safe_reply)


def test_primary_group_is_a_federation_origin_without_being_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The main group hosts moderation commands even when it is not connected.

    A deployment keeps the primary group out of the connected-group registry.
    The origin gate must short-circuit on the configured main group before
    touching ``is_connected``; otherwise moderation is refused exactly where
    the federation is managed.
    """

    async def _must_not_be_called(*args: Any, **kwargs: Any) -> bool:
        raise AssertionError("is_connected must not be read for the primary group")

    monkeypatch.setattr(db.groups_db, "is_connected", _must_not_be_called)
    monkeypatch.setattr(
        guards, "cfg", dataclasses.replace(cfg, main_group=-1002000000001)
    )

    msg = cast("Any", SimpleNamespace(reply_text=None))
    allowed = asyncio.run(
        require_federation_origin(
            msg,
            chat_id=-1002000000001,
            chat_type="supergroup",
            locale="en-US",
            allow_private=False,
        )
    )
    assert allowed is True


def test_infrastructure_group_is_a_federation_origin_without_being_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deployment-owned group accepts commands even without a connection row."""
    log = _ReplyLog()
    _install(monkeypatch, log)

    async def _must_not_be_called(*args: Any, **kwargs: Any) -> bool:
        raise AssertionError("is_connected must not be read for infrastructure")

    monkeypatch.setattr(db.groups_db, "is_connected", _must_not_be_called)
    monkeypatch.setattr(
        guards, "cfg", dataclasses.replace(cfg, logs=(-1009999999999, None))
    )

    allowed = asyncio.run(
        require_federation_origin(
            cast("Any", SimpleNamespace(reply_text=None)),
            chat_id=-1009999999999,
            chat_type="group",
            locale="en-US",
            allow_private=False,
        )
    )

    assert allowed is True
    assert log.texts == []


def test_resolve_and_check_success(monkeypatch: pytest.MonkeyPatch) -> None:
    roles = {11: "developer", 22: None}
    log = _ReplyLog()
    _install(monkeypatch, log)

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        return roles.get(user_id)

    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    executor, target = asyncio.run(
        resolve_and_check(_msg(), 11, 22, min_role="developer")
    )
    assert (executor, target) == ("developer", None)
    assert log.texts == []


def test_resolve_and_check_fails_closed_on_lookup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _ReplyLog()
    _install(monkeypatch, log)

    async def _boom(user_id: int, *, fresh: bool = False) -> str | None:
        raise RuntimeError("db down")

    monkeypatch.setattr(db.users_roles, "get_effective_role", _boom)
    executor, target = asyncio.run(
        resolve_and_check(_msg(), 11, 22, min_role="moderator")
    )
    assert (executor, target) == (None, None)
    # * One fail-closed retry notice, not a silent pass.
    assert len(log.texts) == 1


def test_resolve_and_check_propagates_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _ReplyLog()
    _install(monkeypatch, log)

    async def _cancelled(user_id: int, *, fresh: bool = False) -> str | None:
        raise asyncio.CancelledError

    monkeypatch.setattr(db.users_roles, "get_effective_role", _cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(resolve_and_check(_msg(), 11, 22, min_role="moderator"))


def test_resolve_and_check_rejects_outrank_and_low_rank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _ReplyLog()
    _install(monkeypatch, log)

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        return "moderator" if user_id == 11 else "admin"

    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    # * Tester (rank 1) outranked by admin target (rank 3): refuse.
    executor, target = asyncio.run(
        resolve_and_check(_msg(), 11, 22, min_role="moderator")
    )
    assert (executor, target) == (None, None)
    assert len(log.texts) == 1


def test_require_origin_allows_private_only_when_permitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _ReplyLog()
    _install(monkeypatch, log)
    msg = _msg(chat_type="private", chat_id=42)
    assert (
        asyncio.run(
            require_federation_origin(
                msg, chat_id=42, chat_type="private", locale="en-US", allow_private=True
            )
        )
        is True
    )
    assert (
        asyncio.run(
            require_federation_origin(
                msg,
                chat_id=42,
                chat_type="private",
                locale="en-US",
                allow_private=False,
            )
        )
        is False
    )
    assert len(log.texts) == 1


def test_require_origin_blocks_disconnected_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _ReplyLog()
    _install(monkeypatch, log)
    msg = _msg(chat_type="group", chat_id=-1002)

    async def _not_connected(chat_id: int, *, fresh: bool = False) -> bool:
        return False

    monkeypatch.setattr(db.groups_db, "is_connected", _not_connected)
    assert (
        asyncio.run(
            require_federation_origin(
                msg,
                chat_id=-1002,
                chat_type="group",
                locale="en-US",
                allow_private=True,
            )
        )
        is False
    )

    async def _boom(chat_id: int, *, fresh: bool = False) -> bool:
        raise RuntimeError("db down")

    monkeypatch.setattr(db.groups_db, "is_connected", _boom)
    assert (
        asyncio.run(
            require_federation_origin(
                msg,
                chat_id=-1002,
                chat_type="group",
                locale="en-US",
                allow_private=True,
            )
        )
        is False
    )
    assert len(log.texts) == 2


def test_recheck_executor_rank_allows_meeting_rank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _ReplyLog()
    _install(monkeypatch, log)

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        return "developer"

    async def _ban(_uid: int) -> None:
        return None

    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _ban)
    assert (
        asyncio.run(guards.recheck_executor_rank(_msg(), 11, min_role="developer"))
        is True
    )
    assert log.texts == []


def test_recheck_executor_rank_refuses_demotion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _ReplyLog()
    _install(monkeypatch, log)

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        return None

    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    assert (
        asyncio.run(guards.recheck_executor_rank(_msg(), 11, min_role="moderator"))
        is False
    )
    assert len(log.texts) == 1


def test_recheck_executor_rank_fails_closed_on_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _ReplyLog()
    _install(monkeypatch, log)

    async def _boom(user_id: int, *, fresh: bool = False) -> str | None:
        raise RuntimeError("db down")

    monkeypatch.setattr(db.users_roles, "get_effective_role", _boom)
    assert (
        asyncio.run(guards.recheck_executor_rank(_msg(), 11, min_role="moderator"))
        is False
    )
    assert len(log.texts) == 1


def test_recheck_executor_rank_propagates_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _ReplyLog()
    _install(monkeypatch, log)

    async def _cancelled(user_id: int, *, fresh: bool = False) -> str | None:
        raise asyncio.CancelledError

    monkeypatch.setattr(db.users_roles, "get_effective_role", _cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(guards.recheck_executor_rank(_msg(), 11, min_role="moderator"))


def _update_ctx() -> tuple[Any, Any]:
    msg = SimpleNamespace(
        chat=SimpleNamespace(type="supergroup", id=-1001),
        text="/tcban 22 spam",
    )
    admin = SimpleNamespace(id=11, first_name="Admin")
    update = SimpleNamespace(effective_message=msg, effective_user=admin)
    ctx = SimpleNamespace(user_data={}, bot=SimpleNamespace(id=99))
    return update, ctx


def test_resolve_mod_target_returns_resolved_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _ReplyLog()
    _install(monkeypatch, log)
    update, ctx = _update_ctx()

    async def _locale(upd: Any) -> str:
        return "en-US"

    async def _origin(msg: Any, **kwargs: Any) -> bool:
        return True

    async def _extract(upd: Any, args: Any, bot: Any) -> tuple[Any, Any]:
        return (22, "Target"), True

    async def _classify(
        bot: Any,
        admin_id: int,
        target_id: int,
        target_name: Any,
        msg: Any,
        **kwargs: Any,
    ) -> tuple[Any, Any]:
        return SimpleNamespace(kind="user"), None

    monkeypatch.setattr(targets, "locale_for_update", _locale)
    monkeypatch.setattr(guards, "require_federation_origin", _origin)
    monkeypatch.setattr(targets.extraction, "extract_mod_target", _extract)
    monkeypatch.setattr(guards, "classify_and_check", _classify)
    monkeypatch.setattr(targets.identity, "refuse_message", lambda *a: None)

    resolved = asyncio.run(
        targets.resolve_mod_target(
            update,
            ctx,
            action="ban",
            min_role="developer",
            allow_private=True,
            log_prefix="cmd_ban_start",
        )
    )
    assert resolved is not None
    assert resolved.target_id == 22
    assert resolved.target_name == "Target"
    assert resolved.has_explicit_target is True
    assert resolved.args == ["22", "spam"]
    assert resolved.locale == "en-US"
    assert log.texts == []


def test_resolve_mod_target_replies_no_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _ReplyLog()
    _install(monkeypatch, log)
    update, ctx = _update_ctx()

    async def _locale(upd: Any) -> str:
        return "en-US"

    async def _origin(msg: Any, **kwargs: Any) -> bool:
        return True

    async def _extract(upd: Any, args: Any, bot: Any) -> tuple[Any, Any]:
        return (0, ""), False

    monkeypatch.setattr(targets, "locale_for_update", _locale)
    monkeypatch.setattr(guards, "require_federation_origin", _origin)
    monkeypatch.setattr(targets.extraction, "extract_mod_target", _extract)

    resolved = asyncio.run(
        targets.resolve_mod_target(
            update,
            ctx,
            action="kick",
            min_role="moderator",
            allow_private=False,
            log_prefix="cmd_kick",
        )
    )
    assert resolved is None
    assert len(log.texts) == 1


def test_resolve_staff_target_returns_resolved_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The single-action commands share one entry sequence."""
    log = _ReplyLog()
    _install(monkeypatch, log)
    update, ctx = _update_ctx()

    async def _locale(upd: Any) -> str:
        return "en-US"

    async def _origin(msg: Any, **kwargs: Any) -> bool:
        return True

    async def _extract(upd: Any, args: Any, bot: Any) -> tuple[Any, Any]:
        return (22, "Target")

    async def _classify(
        bot: Any,
        admin_id: int,
        target_id: int,
        target_name: Any,
        msg: Any,
        **kwargs: Any,
    ) -> tuple[Any, Any]:
        return SimpleNamespace(kind="user"), None

    async def _not_bot(upd: Any, target_id: int, bot: Any) -> bool:
        return False

    monkeypatch.setattr(targets, "locale_for_update", _locale)
    monkeypatch.setattr(guards, "require_federation_origin", _origin)
    monkeypatch.setattr(targets.extraction, "extract_target", _extract)
    monkeypatch.setattr(guards, "classify_and_check", _classify)
    monkeypatch.setattr(targets.identity, "is_proven_bot", _not_bot)
    monkeypatch.setattr(targets.identity, "refuse_message", lambda *a: None)

    resolved = asyncio.run(
        targets.resolve_staff_target(
            update,
            ctx,
            action="unwarn",
            min_role="moderator",
            log_prefix="cmd_unwarn",
        )
    )
    assert resolved is not None
    assert resolved.target_id == 22
    assert resolved.target_name == "Target"
    assert resolved.locale == "en-US"
    assert log.texts == []


def test_resolve_staff_target_refuses_a_protected_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A protected target is refused and the command does not run."""
    log = _ReplyLog()
    _install(monkeypatch, log)
    update, ctx = _update_ctx()

    async def _locale(upd: Any) -> str:
        return "en-US"

    async def _origin(msg: Any, **kwargs: Any) -> bool:
        return True

    async def _extract(upd: Any, args: Any, bot: Any) -> tuple[Any, Any]:
        return (22, "Target")

    async def _classify(
        bot: Any,
        admin_id: int,
        target_id: int,
        target_name: Any,
        msg: Any,
        **kwargs: Any,
    ) -> tuple[Any, Any]:
        return SimpleNamespace(kind="owner"), None

    async def _not_bot(upd: Any, target_id: int, bot: Any) -> bool:
        return False

    monkeypatch.setattr(targets, "locale_for_update", _locale)
    monkeypatch.setattr(guards, "require_federation_origin", _origin)
    monkeypatch.setattr(targets.extraction, "extract_target", _extract)
    monkeypatch.setattr(guards, "classify_and_check", _classify)
    monkeypatch.setattr(targets.identity, "is_proven_bot", _not_bot)
    monkeypatch.setattr(
        targets.identity, "refuse_message", lambda *a: "refused, founder"
    )

    resolved = asyncio.run(
        targets.resolve_staff_target(
            update,
            ctx,
            action="unmute",
            min_role="moderator",
            log_prefix="cmd_unmute",
        )
    )
    assert resolved is None
    assert len(log.texts) == 1
    assert "refused" in log.texts[0]


def test_resolve_staff_target_refuses_a_disconnected_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The origin guard runs before the target is resolved."""
    log = _ReplyLog()
    _install(monkeypatch, log)
    update, ctx = _update_ctx()

    async def _locale(upd: Any) -> str:
        return "en-US"

    async def _origin(msg: Any, **kwargs: Any) -> bool:
        return False

    resolved = asyncio.run(
        targets.resolve_staff_target(
            update,
            ctx,
            action="resetwarns",
            min_role="moderator",
            log_prefix="cmd_resetwarns",
        )
    )
    assert resolved is None


def test_resolve_executor_target_reads_the_role_fresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A demotion in another process must be visible to the executor fetch.

    The promote and demote commands compare the executor role against the
    target role. Reading that role from the cache would let a demoted
    moderator finish a role change that started before the demotion.
    """
    update, _ctx = _update_ctx()
    msg = update.effective_message
    calls: list[bool] = []

    async def _role(user_id: int, *, fresh: bool = False) -> str | None:
        calls.append(fresh)
        # * The regression case: only the fresh read sees the demotion.
        return None if fresh else "developer"

    async def _target(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return (22, "Target")

    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(targets.extraction, "extract_target", _target)

    resolved = asyncio.run(
        targets.resolve_executor_target(
            msg,
            11,
            update,
            ["22", "developer"],
            None,
            action="promote",
            locale="en-US",
        )
    )

    assert resolved is None
    assert calls == [True]


def test_the_owner_tier_refreshes_the_effective_role_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Founder tier must leave the effective-role cache in step.

    The rank comparison that follows a tier check reads the executor's
    role from the cache. The owner tier resolved its role straight from
    the database, so without refreshing the cache the comparison would
    use the role the previous Founder still had, and an ownership
    transfer would refuse its own target.
    """
    cached: dict[int, str | None] = {}

    async def _owner_id(*, fresh: bool = False) -> int:
        return 1

    def _cache_role(user_id: int, role: str | None) -> None:
        cached[user_id] = role

    async def _handler(ctx: Any) -> None:
        return None

    monkeypatch.setattr(db.users_roles, "get_owner_id", _owner_id)
    monkeypatch.setattr(db.users_roles, "cache_effective_role", _cache_role)

    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1, first_name="Founder", is_bot=False),
        effective_message=None,
    )

    guarded = auth.owner_only(_handler)
    asyncio.run(guarded(update))

    assert cached == {1: "owner"}


# ───────────────────── Decorator tier contracts ───────────────────── #


def _auth_update(user_id: int = 42) -> Any:
    """Build a minimal update that triggers no locale read and no reply."""
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id, is_bot=False),
        effective_message=None,
        effective_chat=None,
    )


@pytest.mark.parametrize(
    "tier",
    [auth.staff_only, auth.mod_only, auth.basic_mod_only],
    ids=["staff_only", "mod_only", "basic_mod_only"],
)
def test_role_tiers_fail_closed_when_role_lookup_errors(
    monkeypatch: pytest.MonkeyPatch, tier: Any
) -> None:
    """A failed role read must reject the caller, not treat it as success."""
    calls: list[bool] = []

    async def _boom(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("role store unavailable")

    async def _handler(ctx: Any) -> None:
        calls.append(True)

    monkeypatch.setattr(db.users_roles, "get_effective_role", _boom)
    asyncio.run(tier(_handler)(_auth_update()))

    assert calls == []


def test_owner_tier_fails_closed_when_owner_lookup_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner tier must reject when the owner id cannot be read."""
    calls: list[bool] = []

    async def _boom(*, fresh: bool = False) -> int:
        raise RuntimeError("role store unavailable")

    async def _handler(ctx: Any) -> None:
        calls.append(True)

    monkeypatch.setattr(db.users_roles, "get_owner_id", _boom)
    asyncio.run(auth.owner_only(_handler)(_auth_update()))

    assert calls == []


@pytest.mark.parametrize(
    ("tier", "lookup"),
    [
        (auth.owner_only, "get_owner_id"),
        (auth.staff_only, "get_effective_role"),
        (auth.mod_only, "get_effective_role"),
        (auth.basic_mod_only, "get_effective_role"),
    ],
)
def test_auth_tiers_propagate_cancellation(
    monkeypatch: pytest.MonkeyPatch, tier: Any, lookup: str
) -> None:
    """Shutdown cancellation must not be turned into a refusal."""

    async def _cancelled(*args: Any, **kwargs: Any) -> Any:
        raise asyncio.CancelledError

    async def _handler(ctx: Any) -> None:
        return None

    monkeypatch.setattr(db.users_roles, lookup, _cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(tier(_handler)(_auth_update()))


@pytest.mark.parametrize(
    ("tier", "role"),
    [
        (auth.staff_only, "admin"),
        (auth.mod_only, "developer"),
        (auth.basic_mod_only, "moderator"),
    ],
)
def test_role_tiers_invoke_handler_when_rank_is_sufficient(
    monkeypatch: pytest.MonkeyPatch, tier: Any, role: str
) -> None:
    """Each tier admits a caller holding exactly its minimum role."""
    calls: list[bool] = []

    async def _role(user_id: int, *, fresh: bool = False) -> str:
        return role

    async def _handler(ctx: Any) -> None:
        calls.append(True)

    async def _ban(_uid: int) -> None:
        return None

    monkeypatch.setattr(db.users_roles, "get_effective_role", _role)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _ban)
    asyncio.run(tier(_handler)(_auth_update()))

    assert calls == [True]


def test_unknown_tier_refuses_even_the_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    """A misspelled tier must never grant access, whatever the caller's role."""
    calls: list[bool] = []

    async def _owner_role(user_id: int, *, fresh: bool = False) -> str:
        return "owner"

    async def _handler(ctx: Any) -> None:
        calls.append(True)

    monkeypatch.setattr(db.users_roles, "get_effective_role", _owner_role)
    gate = auth._auth_only(
        label="typo", refusal="mod_only", min_role=cast("Any", "admn")
    )
    asyncio.run(gate(_handler)(_auth_update()))

    assert calls == []


@pytest.mark.parametrize(
    "tier",
    [auth.staff_only, auth.mod_only, auth.basic_mod_only],
    ids=["staff_only", "mod_only", "basic_mod_only"],
)
def test_role_tiers_reject_a_user_with_no_role(
    monkeypatch: pytest.MonkeyPatch, tier: Any
) -> None:
    """A missing role must never satisfy a minimum-rank gate."""
    calls: list[bool] = []

    async def _no_role(user_id: int, *, fresh: bool = False) -> str | None:
        return None

    async def _handler(ctx: Any) -> None:
        calls.append(True)

    monkeypatch.setattr(db.users_roles, "get_effective_role", _no_role)
    asyncio.run(tier(_handler)(_auth_update()))

    assert calls == []
