# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Maintenance never treats a deployment destination as removable."""

from __future__ import annotations

import dataclasses

import pytest

from tcbot import cfg
from tcbot.modules import maintenance


class _NoCallBot:
    """A bot whose membership probe must never run for an infrastructure chat."""

    async def get_chat_member(self, *args: object, **kwargs: object) -> object:
        raise AssertionError("membership probe must not run for infrastructure")


async def test_cleanup_keeps_a_configured_log_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_chat = -1005555555
    monkeypatch.setattr(
        maintenance,
        "cfg",
        dataclasses.replace(cfg, logs=(log_chat, None)),
    )
    assert (
        await maintenance._should_remove(
            _NoCallBot(),  # type: ignore[arg-type]
            {"chat_id": log_chat, "title": "log"},
        )
        is False
    )
