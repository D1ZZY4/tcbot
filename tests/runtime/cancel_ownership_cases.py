# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Prompt ownership: only the prompt opener may act on or cancel role prompts."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tcbot.modules.admins import (
    on_demote_cancel,
    on_demote_confirm,
    on_promote_role_btn,
    on_promote_role_cancel,
)
from tcbot.modules.helper import buttons as btn
from tcbot.modules.helper.guards import prompt_owner_mismatch
from tcbot.utils.i18n import t


class _FakeQuery:
    def __init__(self, data: str) -> None:
        self.data = data
        self.answers: list[tuple[str, bool]] = []
        self.edits: list[str] = []

    async def answer(
        self, text: str = "", *, show_alert: bool = False, **kwargs: Any
    ) -> None:
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text: str, **kwargs: Any) -> None:
        self.edits.append(text)


def _update(query: _FakeQuery, user_id: int) -> Any:
    return type(
        "Upd",
        (),
        {
            "callback_query": query,
            "effective_user": type("U", (), {"id": user_id})(),
        },
    )()


def _cells(markup: Any) -> list[list[tuple[Any, Any, Any, Any]]]:
    return [
        [(b.text, b.callback_data, b.url, b.to_dict().get("style")) for b in row]
        for row in markup.inline_keyboard
    ]


def test_buttons_carry_executor_for_cancel() -> None:
    promote_rows = _cells(
        btn.promote_role_btn(7, ["admin"], "en-US", executor_id=1),
    )
    assert promote_rows[-1][0][1] == "promo_role_cancel:7:1"
    demote_rows = _cells(btn.demote_confirm_btn(7, "en-US", executor_id=1))
    assert demote_rows[0][1][1] == "demote_cancel:7:1"


def test_non_owner_cancel_alerts_and_keeps_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _locale(update: Any) -> str:
        return "en-US"

    monkeypatch.setattr("tcbot.modules.admins.locale_for_update", _locale)
    query = _FakeQuery("promo_role_cancel:7:1")
    asyncio.run(on_promote_role_cancel(_update(query, 2), None))  # type: ignore[arg-type]
    assert query.answers[-1] == (
        t("admins.error.not_prompt_owner", "en-US", plain=True),
        True,
    )
    assert query.edits == []


def test_owner_cancel_collapses_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _locale(update: Any) -> str:
        return "en-US"

    async def _executor(*args: Any, **kwargs: Any) -> str:
        return "owner"

    monkeypatch.setattr("tcbot.modules.admins.locale_for_update", _locale)
    monkeypatch.setattr("tcbot.modules.admins.check_callback_executor", _executor)
    query = _FakeQuery("demote_cancel:7:1")
    asyncio.run(on_demote_cancel(_update(query, 1), None))  # type: ignore[arg-type]
    assert query.edits == [t("admins.error.cancelled", "en-US", plain=True)]


def test_a_refused_cancel_does_not_render_the_cancel_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed executor check must not be mistaken for a successful cancel.

    The permission notice is rendered by ``guards.check_callback_executor``,
    which has its own tests; this test pins that the cancel handler itself
    does not proceed after a refusal.
    """

    async def _locale(update: Any) -> str:
        return "en-US"

    async def _executor(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr("tcbot.modules.admins.locale_for_update", _locale)
    monkeypatch.setattr("tcbot.modules.admins.check_callback_executor", _executor)
    query = _FakeQuery("demote_cancel:7:1")
    asyncio.run(on_demote_cancel(_update(query, 1), None))  # type: ignore[arg-type]

    assert query.edits == []
    assert t("admins.error.cancelled", "en-US", plain=True) not in query.edits


def test_a_tap_without_a_proven_user_is_not_the_prompt_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing identity must fail closed instead of inheriting the owner id."""

    async def _locale(_ctx: Any) -> str:
        return "en-US"

    monkeypatch.setattr("tcbot.modules.helper.guards.locale_for_update", _locale)
    query = _FakeQuery("demote_cancel:7:1")
    ctx = type("Ctx", (), {"effective_user": None})()
    assert asyncio.run(
        prompt_owner_mismatch(
            query, ctx, min_parts=2, key="admins.error.not_prompt_owner"
        )
    )
    assert query.edits == []
    # * A fail-closed refusal still acknowledges the tap.
    assert len(query.answers) == 1


def test_a_malformed_owner_segment_is_acknowledged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-numeric executor segment fails closed and closes the spinner."""

    async def _locale(_ctx: Any) -> str:
        return "en-US"

    monkeypatch.setattr("tcbot.modules.helper.guards.locale_for_update", _locale)
    query = _FakeQuery("demote_cancel:7:not-an-id")
    ctx = type("Ctx", (), {"effective_user": type("U", (), {"id": 7})()})()
    assert asyncio.run(
        prompt_owner_mismatch(
            query, ctx, min_parts=2, key="admins.error.not_prompt_owner"
        )
    )
    assert query.answers == [("", False)]


def test_a_legacy_cancel_is_refused_even_with_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A payload without an opener proof cannot collapse the prompt."""

    async def _locale(_ctx: Any) -> str:
        return "en-US"

    async def _boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("staff check must not run for a legacy tap")

    monkeypatch.setattr("tcbot.modules.helper.guards.locale_for_update", _locale)
    monkeypatch.setattr("tcbot.modules.admins.locale_for_update", _locale)
    monkeypatch.setattr("tcbot.modules.admins.check_callback_executor", _boom)
    query = _FakeQuery("demote_cancel:7")
    asyncio.run(on_demote_cancel(_update(query, 2), None))  # type: ignore[arg-type]
    assert query.answers == [
        (t("admins.error.legacy_prompt_expired", "en-US", plain=True), True)
    ]
    assert query.edits == []


def test_a_legacy_action_is_refused_for_the_original_opener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even the opener cannot prove ownership from a legacy payload."""

    async def _locale(_ctx: Any) -> str:
        return "en-US"

    async def _boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("staff check must not run for a legacy tap")

    monkeypatch.setattr("tcbot.modules.helper.guards.locale_for_update", _locale)
    monkeypatch.setattr("tcbot.modules.admins.locale_for_update", _locale)
    monkeypatch.setattr("tcbot.modules.admins.check_callback_executor", _boom)
    query = _FakeQuery("promo_role:admin:7")
    asyncio.run(on_promote_role_btn(_update(query, 1), None))  # type: ignore[arg-type]
    assert query.answers[-1] == (
        t("admins.error.legacy_prompt_expired", "en-US", plain=True),
        True,
    )
    assert query.edits == []


def test_role_prompt_builders_require_an_executor() -> None:
    """No builder can emit the refused legacy shapes any more."""
    with pytest.raises(TypeError):
        btn.promote_role_btn(7, ["admin"])  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        btn.demote_confirm_btn(7)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        btn.role_change_btn(7, ["admin"], None)  # type: ignore[call-arg]


def test_buttons_carry_executor_for_action() -> None:
    promote_rows = _cells(btn.promote_role_btn(7, ["admin"], "en-US", executor_id=1))
    assert promote_rows[0][0][1] == "promo_role:admin:7:1"
    demote_rows = _cells(btn.demote_confirm_btn(7, "en-US", executor_id=1))
    assert demote_rows[0][0][1] == "demote_confirm:7:1"


def test_non_owner_promote_action_alerts_and_keeps_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _locale(update: Any) -> str:
        return "en-US"

    async def _boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("staff check must not run for a foreign tapper")

    monkeypatch.setattr("tcbot.modules.admins.locale_for_update", _locale)
    monkeypatch.setattr("tcbot.modules.admins.check_callback_executor", _boom)
    query = _FakeQuery("promo_role:admin:7:1")
    asyncio.run(on_promote_role_btn(_update(query, 2), None))  # type: ignore[arg-type]
    assert query.answers[-1] == (
        t("admins.error.not_prompt_actor", "en-US", plain=True),
        True,
    )
    assert query.edits == []


def test_non_owner_demote_action_alerts_and_keeps_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _locale(update: Any) -> str:
        return "en-US"

    async def _boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("staff check must not run for a foreign tapper")

    monkeypatch.setattr("tcbot.modules.admins.locale_for_update", _locale)
    monkeypatch.setattr("tcbot.modules.admins.check_callback_executor", _boom)
    query = _FakeQuery("demote_confirm:7:1")
    asyncio.run(on_demote_confirm(_update(query, 2), None))  # type: ignore[arg-type]
    assert query.answers[-1] == (
        t("admins.error.not_prompt_actor", "en-US", plain=True),
        True,
    )
    assert query.edits == []
