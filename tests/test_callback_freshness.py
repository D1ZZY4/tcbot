# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Stale buttons must not act on a newer moderation flow."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pyrogram import ContinuePropagation

from tcbot import __main__ as main_mod
from tcbot.modules.helper.menus.proof import BuildProof
from tcbot.modules.helper.menus.reason import BuildReason
from tcbot.modules.helper.pipelines import appeal_submit, ban_proof_handlers
from tcbot.modules.helper.pipelines.mod_action_steps import _ModActionFlow
from tcbot.modules.helper.scope import callback_is_current, flow_scope

_CHAT = -100
_USER = 7
_LIVE_ID = 55


async def _noop(*_args: Any, **_kwargs: Any) -> None:
    """Stand in for Telegram calls that a stale tap must never reach."""


def _make(
    update_id: int, *, prompt_id: int = _LIVE_ID
) -> tuple[Any, Any, dict[str, Any]]:
    """Build a callback update whose scope records the live prompt id."""
    answered: list[bool] = []

    async def _answer() -> None:
        answered.append(True)

    query = SimpleNamespace(
        data="kick_cancel",
        message=SimpleNamespace(chat=SimpleNamespace(id=_CHAT), id=update_id),
        answer=_answer,
        edit_message_text=_noop,
    )
    update = SimpleNamespace(
        callback_query=query,
        effective_chat=SimpleNamespace(id=_CHAT),
        effective_user=SimpleNamespace(id=_USER, first_name="Mod"),
        effective_message=None,
    )
    ctx = SimpleNamespace(user_data={})
    scope = flow_scope(cast("Any", ctx), cast("Any", update))
    scope.update(
        {
            "kick_prompt_chat": _CHAT,
            "kick_prompt_id": prompt_id,
            "kick_target_id": 99,
            "ban_prompt_chat_id": _CHAT,
            "ban_prompt_msg_id": prompt_id,
            "ban_target_id": 99,
        }
    )
    return (
        cast("Any", update),
        cast("Any", ctx),
        {"scope": scope, "answered": answered},
    )


def test_prompt_identity_decides_whether_a_callback_is_current() -> None:
    """A tap from another message is stale; an absent identity is refused."""
    update, _ctx, details = _make(_LIVE_ID)
    scope = details["scope"]
    kwargs = {"chat_key": "kick_prompt_chat", "message_key": "kick_prompt_id"}

    assert callback_is_current(update, scope, **kwargs) is True
    assert callback_is_current(_make(_LIVE_ID + 1)[0], scope, **kwargs) is False
    assert callback_is_current(update, {}, **kwargs) is False


def test_stale_cancel_does_not_end_a_new_kick_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A button on an old prompt cannot cancel the flow it left behind."""
    monkeypatch.setattr(
        "tcbot.modules.helper.pipelines.mod_action_steps.locale_for_update",
        _noop_locale,
    )
    flow = _ModActionFlow(
        "kick",
        BuildReason("kick", skip_allowed=False),
        BuildProof("kick", skip_allowed=False),
        _noop,
        min_role="moderator",
    )
    update, ctx, details = _make(_LIVE_ID + 1)

    with pytest.raises(ContinuePropagation):
        asyncio.run(flow._on_cancel(update, ctx))

    assert details["scope"]["kick_target_id"] == 99
    # * The stale guard releases silently so the owning flow answers once.
    assert details["answered"] == []


def test_fresh_cancel_still_ends_the_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tap on the live prompt keeps the original cancel behaviour."""
    monkeypatch.setattr(
        "tcbot.modules.helper.pipelines.mod_action_steps.locale_for_update",
        _noop_locale,
    )
    flow = _ModActionFlow(
        "kick",
        BuildReason("kick", skip_allowed=False),
        BuildProof("kick", skip_allowed=False),
        _noop,
        min_role="moderator",
    )
    update, ctx, details = _make(_LIVE_ID)

    result = asyncio.run(flow._on_cancel(update, ctx))

    assert result == -1
    assert "kick_target_id" not in details["scope"]


def test_stale_ban_cancel_keeps_the_live_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale ban Cancel cannot clear the payload of a newer ban."""
    cancelled: list[bool] = []

    async def _cancel(_scope: Any) -> None:
        cancelled.append(True)

    monkeypatch.setattr(ban_proof_handlers, "_cancel_proof_session", _cancel)
    monkeypatch.setattr(
        "tcbot.modules.helper.pipelines.ban_proof_handlers.locale_for_update",
        _noop_locale,
    )
    update, ctx, details = _make(_LIVE_ID + 1)

    with pytest.raises(ContinuePropagation):
        asyncio.run(ban_proof_handlers.on_cancel_proof(update, ctx))

    assert cancelled == []
    assert details["scope"]["ban_target_id"] == 99
    assert details["answered"] == []


async def _noop_locale(_update: Any) -> str:
    """Return a fixed locale for the handler under test."""
    return "en-US"


def _appeal_cancel_ctx(
    live_mid: int | None, tap_mid: int
) -> tuple[Any, dict[str, Any], list[bool]]:
    """Build a cancel tap against a live appeal scope."""
    answered: list[bool] = []

    async def _answer() -> None:
        answered.append(True)

    query = SimpleNamespace(message=SimpleNamespace(id=tap_mid), answer=_answer)
    ctx = SimpleNamespace(user_data={}, callback_query=query)
    scope = flow_scope(cast("Any", ctx))
    scope.update({"appeal_ban_id": "abc", "appeal_log_msg_id": 1})
    if live_mid is not None:
        scope["appeal_instruction_msg_id"] = live_mid
    return cast("Any", ctx), scope, answered


def _wire_appeal_cancel(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Record the cancel edit instead of sending it to Telegram."""
    edits: list[dict[str, Any]] = []

    async def _edit(_query: Any, _text: str, **kwargs: Any) -> None:
        edits.append(kwargs)

    monkeypatch.setattr(appeal_submit, "locale_for_update", _noop_locale)
    monkeypatch.setattr(appeal_submit, "safe_edit_cb", _edit)
    return edits


def test_stale_appeal_cancel_cannot_end_a_live_appeal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A button on an older instruction card cannot cancel a newer appeal."""
    edits = _wire_appeal_cancel(monkeypatch)
    ctx, scope, answered = _appeal_cancel_ctx(live_mid=55, tap_mid=999)

    result = asyncio.run(appeal_submit.AppealSubmitMixin()._on_cancel(ctx))

    assert result is None
    assert scope["appeal_ban_id"] == "abc"
    assert answered == [True]
    assert edits == []


def test_appeal_cancel_without_a_recorded_prompt_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group appeal has no instruction card, so no cancel tap is current."""
    edits = _wire_appeal_cancel(monkeypatch)
    ctx, scope, answered = _appeal_cancel_ctx(live_mid=None, tap_mid=999)

    result = asyncio.run(appeal_submit.AppealSubmitMixin()._on_cancel(ctx))

    assert result is None
    assert scope["appeal_ban_id"] == "abc"
    assert answered == [True]
    assert edits == []


def test_fresh_appeal_cancel_clears_state_and_removes_its_button(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tap on the live card still cancels and strips its keyboard."""
    edits = _wire_appeal_cancel(monkeypatch)
    ctx, scope, _answered = _appeal_cancel_ctx(live_mid=55, tap_mid=55)

    result = asyncio.run(appeal_submit.AppealSubmitMixin()._on_cancel(ctx))

    assert result == -1
    assert "appeal_ban_id" not in scope
    assert len(edits) == 1
    assert edits[0]["clear_markup"] is True


@pytest.mark.asyncio
async def test_unowned_callback_gets_one_answer() -> None:
    """The final dispatcher group acknowledges a tap no flow claimed."""
    answered: list[bool] = []

    async def _answer() -> None:
        answered.append(True)

    query = SimpleNamespace(answer=_answer)
    await main_mod._answer_unowned_callback(None, query)  # type: ignore[arg-type]
    assert answered == [True]
