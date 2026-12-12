# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Federation moderation refuses a basic group before recording a decision."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from tcbot.modules.helper import targets
from tcbot.utils.i18n import t


def _message(chat_type: str) -> SimpleNamespace:
    """Return the message surface the supergroup gate reads."""
    return SimpleNamespace(
        chat=SimpleNamespace(id=-1001, type=SimpleNamespace(value=chat_type))
    )


def test_a_basic_group_is_refused_before_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A basic group has no per-user ban or mute primitive; refuse it."""
    calls: list[tuple[Any, str | None]] = []

    async def _reply(_msg: Any, text: str, **kwargs: Any) -> None:
        calls.append((text, kwargs.get("log_label")))

    monkeypatch.setattr(targets, "reply_rich", _reply)
    msg = _message("group")

    allowed = asyncio.run(
        targets.require_moderation_supergroup(
            msg,
            "en-US",
            log_prefix="cmd_test",  # type: ignore[arg-type]
        )
    )

    assert allowed is False
    assert calls
    assert calls[0][0] == t("common.err.supergroup_only", "en-US", plain=True)
    assert calls[0][1] == "cmd_test supergroup-required"


@pytest.mark.parametrize("chat_type", ["supergroup", "forum"])
def test_a_supergroup_or_forum_is_allowed(chat_type: str) -> None:
    """The two chat kinds with per-user restrictions pass the gate."""
    allowed = asyncio.run(
        targets.require_moderation_supergroup(
            _message(chat_type),
            "en-US",
            log_prefix="cmd_test",  # type: ignore[arg-type]
        )
    )
    assert allowed is True


def test_both_catalogs_define_the_supergroup_notice() -> None:
    """A missing translation would fall back to a bracket marker."""
    for locale in ("en-US", "id-ID"):
        rendered = t("common.err.supergroup_only", locale, plain=True)
        assert not rendered.startswith("[")
        assert rendered
