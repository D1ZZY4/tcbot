# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Degraded /check drill-downs: DB failures render a view instead of raising."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from tcbot import database as db
from tcbot.modules import check
from tcbot.modules.helper.menus.check import Check
from tcbot.modules.helper.menus.check import events as check_events
from tcbot.modules.helper.menus.check import profile as check_profile
from tcbot.modules.helper.rich.button import mention_button as user_ref
from tcbot.modules.helper.rich.formats import code
from tcbot.utils.i18n import Safe, t


def _expected_not_found(ban_id: str) -> str:
    return t("checking.bans.not_found", None, ban=Safe(code(ban_id)))


def _expected_db_fail(ban_id: str) -> str:
    return t("checking.bans.db_fail", None, ban=Safe(code(ban_id)))


async def _fake_name(uid: int) -> str:
    return "Alice"


def test_ban_detail_db_failure_renders_retry_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _boom(ban_id: str) -> object:
        raise RuntimeError("db blip")

    monkeypatch.setattr(db.bans_db, "get_ban", _boom)

    text, _markup = asyncio.run(Check.ban_detail(2, "abc", None))
    assert _expected_db_fail("abc") in text
    assert _expected_not_found("abc") not in text


class _Query:
    """Callback-query double that accepts exactly one answer."""

    data = "checkme_detail:abc"

    def __init__(self) -> None:
        self.answers: list[tuple[str | None, bool]] = []

    async def answer(
        self, text: str | None = None, *, show_alert: bool = False
    ) -> None:
        if self.answers:
            raise RuntimeError("callback query answered twice")
        self.answers.append((text, show_alert))


def test_a_failed_ban_read_shows_one_retry_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retry alert must be the single answer, not a swallowed second one."""

    async def _boom(ban_id: str) -> object:
        raise RuntimeError("db blip")

    async def _locale(_ctx: object) -> str:
        return "en-US"

    monkeypatch.setattr(db.bans_db, "get_ban", _boom)
    monkeypatch.setattr(check, "locale_for_update", _locale)
    query = _Query()
    ctx = SimpleNamespace(
        effective_message=SimpleNamespace(text="x"),
        effective_chat=SimpleNamespace(id=-100, type="supergroup"),
        effective_user=SimpleNamespace(id=7),
    )

    _locale_r, ban = asyncio.run(
        check._fetch_ban_for_callback(
            query,  # type: ignore[arg-type]
            "abc",
            ctx,  # type: ignore[arg-type]
            log_label="probe",
        )
    )

    assert ban is None
    assert len(query.answers) == 1
    assert query.answers[0][1] is True


def test_ban_detail_genuine_miss_same_render(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(ban_id: str) -> None:
        return None

    monkeypatch.setattr(db.bans_db, "get_ban", _none)

    text, _markup = asyncio.run(Check.ban_detail(2, "abc", None))
    assert _expected_not_found("abc") in text


def test_a_failed_counter_is_not_rendered_as_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A counter outage shows an explicit unknown, not a clean zero total."""

    async def _info(_bot: object, _uid: int) -> tuple[str, None]:
        return "Alice", None

    async def _meta(_uid: int) -> tuple[None, None, None]:
        return None, None, None

    async def _none(*_args: object) -> None:
        return None

    async def _three(_uid: int) -> int:
        return 3

    async def _boom(_uid: int) -> object:
        raise RuntimeError("db blip")

    async def _groups(_uid: int) -> list[tuple[int, int]]:
        return [(111, 2)]

    async def _zero(_uid: int) -> int:
        return 0

    monkeypatch.setattr(check_profile, "resolve_user_info", _info)
    monkeypatch.setattr(db.users_roles, "role_meta", _meta)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _none)
    monkeypatch.setattr(db.mutes_db, "get_active_mute", _none)
    monkeypatch.setattr(db.bans_db, "user_ban_count", _three)
    monkeypatch.setattr(db.bans_db, "user_appeal_count", _zero)
    monkeypatch.setattr(db.warns_db, "user_total_warns", _boom)
    monkeypatch.setattr(db.warns_db, "user_warn_groups", _groups)
    monkeypatch.setattr(db.kicks_db, "user_kick_count", _zero)
    monkeypatch.setattr(db.mutes_db, "user_mute_count", _zero)

    text, _markup = asyncio.run(
        Check.profile(object(), 2, locale="en-US")  # type: ignore[arg-type]
    )

    assert t("checking.profile.unknown", "en-US") in text


def test_warns_by_group_titles_failure_uses_the_group_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A title outage is not a group name: never render the numeric chat id."""

    async def _groups(user_id: int) -> list[tuple[int, int]]:
        return [(111, 3), (222, 1)]

    async def _boom(ids: list[int]) -> object:
        raise RuntimeError("db blip")

    monkeypatch.setattr(check_events, "name", _fake_name)
    monkeypatch.setattr(db.warns_db, "user_warn_groups", _groups)
    monkeypatch.setattr(db.groups_db, "get_group_titles", _boom)

    text, _markup = asyncio.run(Check.warns_by_group(2, "en-US"))
    assert "Unknown group" in text
    assert ">111<" not in text
    assert ">222<" not in text


def test_warns_by_group_normal_titles_unaffected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _groups(user_id: int) -> list[tuple[int, int]]:
        return [(111, 3)]

    async def _titles(ids: list[int]) -> dict[int, str]:
        return {111: "A Group"}

    monkeypatch.setattr(check_events, "name", _fake_name)
    monkeypatch.setattr(db.warns_db, "user_warn_groups", _groups)
    monkeypatch.setattr(db.groups_db, "get_group_titles", _titles)

    text, _markup = asyncio.run(Check.warns_by_group(2, None))
    assert "A Group" in text


def test_warns_by_group_db_failure_renders_retry_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _boom(user_id: int) -> object:
        raise RuntimeError("db blip")

    monkeypatch.setattr(db.warns_db, "user_warn_groups", _boom)

    text, _markup = asyncio.run(Check.warns_by_group(2, None))
    assert t("checking.warns.db_fail", None) in text
    assert (
        t(
            "checking.warns.empty_body",
            None,
            user=Safe(user_ref(2, "Alice")),
        )
        not in text
    )


def test_a_single_group_warning_history_failure_uses_the_history_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A per-group history is not the warning-group summary."""

    async def _boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("db blip")

    async def _titles(_ids: list[int]) -> dict[int, str]:
        return {}

    monkeypatch.setattr(db.warns_db, "warn_count", _boom)
    monkeypatch.setattr(db.warns_db, "get_warns", _boom)
    monkeypatch.setattr(db.groups_db, "get_group_titles", _titles)

    text, _markup = asyncio.run(Check.warns_in_group(42, -100, 0, "en-US"))

    assert t("checking.shared.db_fail", "en-US") in text
    assert t("checking.warns.db_fail", "en-US") not in text


@pytest.mark.parametrize(
    ("method", "module", "count_name", "list_name"),
    [
        ("kicks_list", db.kicks_db, "user_kick_count", "user_kicks"),
        ("mutes_list", db.mutes_db, "user_mute_count", "user_mutes"),
    ],
)
def test_event_history_failure_uses_the_history_notice(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    module: object,
    count_name: str,
    list_name: str,
) -> None:
    """Kick and mute histories must not reuse the warning-groups wording."""

    async def _boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("db blip")

    monkeypatch.setattr(module, count_name, _boom)
    monkeypatch.setattr(module, list_name, _boom)

    render = getattr(Check, method)
    text, _markup = asyncio.run(render(42, 0, "en-US"))

    assert t("checking.shared.db_fail", "en-US") in text
    assert t("checking.warns.db_fail", "en-US") not in text
