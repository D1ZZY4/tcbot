# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Conversation escape filters follow the command registry, not a manual list."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from tcbot.utils import prefixes


def _matches(filter_obj: Any, text: str) -> bool:
    """Evaluate one Kurigram filter against a text-only update."""
    client = SimpleNamespace(me=None)
    update = SimpleNamespace(text=text)
    return asyncio.run(filter_obj(client, update))


def test_a_command_registered_after_the_filter_still_escapes() -> None:
    """A new command must not be swallowed by a flow built before its import.

    The module import order used to decide whether a fallback recognised a
    command; a name missing from the hand-maintained list ended the flow and
    dropped the moderator's intent.
    """
    escape = prefixes.build_conversation_escape_filter("zzown")
    prefixes.build_prefixed_filters("zzlate")

    assert _matches(escape, "/zzlate reason") is True


def test_an_unregistered_command_does_not_escape_a_flow() -> None:
    """An unknown prefixed command still ends the active conversation."""
    escape = prefixes.build_conversation_escape_filter()

    assert _matches(escape, "/zzunknown") is False


def test_the_flow_own_command_does_not_escape() -> None:
    """Re-entering the same flow must stay with the conversation fallback."""
    prefixes.build_prefixed_filters("zzsame")
    escape = prefixes.build_conversation_escape_filter("zzsame")

    assert _matches(escape, "/zzsame") is False


def test_a_command_mention_suffix_still_escapes() -> None:
    """A command addressed to the bot keeps the escape decision."""
    prefixes.build_prefixed_filters("zzmention")
    escape = prefixes.build_conversation_escape_filter()
    client = SimpleNamespace(me=SimpleNamespace(username="tcbot"))
    update = SimpleNamespace(text="/zzmention@tcbot")

    assert asyncio.run(escape(client, update)) is True
