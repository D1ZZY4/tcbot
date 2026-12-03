# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Flat conversation handlers must only act in their own active step."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from pyrogram import ContinuePropagation
from pyrogram.types import InlineKeyboardMarkup

from tcbot.modules.helper.pipelines import (
    ban_proof_handlers,
    ban_session,
    mod_action_steps,
)
from tcbot.modules.helper.pipelines.proof_steps import BuildProof, _display_reason
from tcbot.modules.helper.scope import retire_moderation_flows


def test_media_during_reban_confirmation_is_not_buffered() -> None:
    """A photo sent before Continue must not open an unconfirmed ban update."""
    ctx = SimpleNamespace(
        effective_message=SimpleNamespace(
            photo=[object()], video=None, animation=None, document=None
        ),
        effective_chat=SimpleNamespace(id=-100, type="supergroup"),
        effective_user=SimpleNamespace(id=7),
        user_data={"ban_target_id": 42, "ban_awaiting_confirm": True},
        bot=SimpleNamespace(),
    )
    with pytest.raises(ContinuePropagation):
        asyncio.run(ban_proof_handlers.on_proof_received(ctx))  # type: ignore[arg-type]


def test_starting_a_flow_clears_every_moderation_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new command retires the previous action's proof session and keys."""
    calls: list[tuple[int, int]] = []

    async def _retire(scope: dict[str, Any], chat_id: int, user_id: int) -> bool:
        _ = scope
        calls.append((chat_id, user_id))
        return True

    monkeypatch.setattr(ban_session, "replace_live_proof_session", _retire)
    ctx = SimpleNamespace(
        effective_chat=SimpleNamespace(id=-100, type="supergroup"),
        effective_user=SimpleNamespace(id=7),
        user_data={
            "ban_target_id": 42,
            "kick_target_id": 43,
            "mute_target_id": 44,
            "warn_proof_msgs": [object()],
            "locale": "en-US",
        },
    )
    assert asyncio.run(retire_moderation_flows(ctx)) is True  # type: ignore[arg-type]
    assert calls == [(-100, 7)]
    assert ctx.user_data == {"locale": "en-US"}


def test_a_flushing_flow_keeps_its_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ban already executing cannot be retired, so its payload stays intact."""

    async def _busy(scope: dict[str, Any], chat_id: int, user_id: int) -> bool:
        _ = (scope, chat_id, user_id)
        return False

    monkeypatch.setattr(ban_session, "replace_live_proof_session", _busy)
    payload = {"ban_target_id": 42, "kick_target_id": 43}
    ctx = SimpleNamespace(
        effective_chat=SimpleNamespace(id=-100, type="supergroup"),
        effective_user=SimpleNamespace(id=7),
        user_data=payload,
    )
    assert asyncio.run(retire_moderation_flows(ctx)) is False  # type: ignore[arg-type]
    assert ctx.user_data == payload


def test_idle_moderation_media_is_not_buffered() -> None:
    """A stray photo is not held as proof for a later action."""
    flow = mod_action_steps._ModActionFlow(
        "kick",
        mod_action_steps.BuildReason("kick"),
        BuildProof("kick"),
        lambda *args, **kwargs: None,
        "moderator",
    )
    ctx = SimpleNamespace(
        effective_message=SimpleNamespace(
            photo=[object()], video=None, animation=None, document=None
        ),
        effective_chat=SimpleNamespace(id=-100, type="supergroup"),
        effective_user=SimpleNamespace(id=7),
        user_data={},
        bot=SimpleNamespace(),
    )
    with pytest.raises(ContinuePropagation):
        asyncio.run(flow._on_proof(ctx))  # type: ignore[arg-type]


def test_a_multiline_reason_is_flattened_for_inline_markup() -> None:
    """A reason typed on several lines must not split the bold span."""
    assert _display_reason("first line\nsecond line") == "first line second line"


def test_a_replied_prompt_becomes_the_live_prompt() -> None:
    """A fallback reply rebinds the prompt its own buttons are checked against."""
    flow = mod_action_steps._ModActionFlow(
        "kick",
        mod_action_steps.BuildReason("kick"),
        BuildProof("kick"),
        lambda *args, **kwargs: None,
        "moderator",
    )
    scope = {"kick_prompt_chat": -100, "kick_prompt_id": 5}
    sent = SimpleNamespace(chat=SimpleNamespace(id=-100), id=77)

    flow._bind_prompt(scope, sent)

    assert scope["kick_prompt_chat"] == -100
    assert scope["kick_prompt_id"] == 77


def test_a_gone_prompt_sends_to_its_recorded_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed edit sends the step to the prompt chat, then rebinds it."""
    flow = mod_action_steps._ModActionFlow(
        "kick",
        mod_action_steps.BuildReason("kick"),
        BuildProof("kick"),
        lambda *args, **kwargs: None,
        "moderator",
    )
    scope = {"kick_prompt_chat": -100, "kick_prompt_id": 5}
    monkeypatch.setattr(mod_action_steps, "flow_scope", lambda _ctx: scope)

    async def _gone(*_args: Any, **_kwargs: Any) -> bool:
        return False

    sent_calls: list[tuple[Any, ...]] = []

    async def _send(
        _bot: Any,
        chat_id: Any,
        text: str,
        *,
        reply_markup: Any = None,
    ) -> SimpleNamespace:
        sent_calls.append((chat_id, text, reply_markup))
        return SimpleNamespace(chat=SimpleNamespace(id=chat_id), id=77)

    monkeypatch.setattr(mod_action_steps, "safe_edit_message", _gone)
    monkeypatch.setattr(mod_action_steps, "send_text", _send)
    ctx = SimpleNamespace(bot=SimpleNamespace(), effective_message=SimpleNamespace())
    markup = InlineKeyboardMarkup([])

    result = asyncio.run(flow._edit_prompt(ctx, "step", markup))  # type: ignore[arg-type]

    assert result is True
    assert sent_calls == [(-100, "step", markup)]
    assert scope["kick_prompt_id"] == 77
