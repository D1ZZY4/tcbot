# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Handler decorator wiring: the rate limiter stays outside the permission gate."""

from __future__ import annotations

from typing import Any

import pytest

from tcbot.modules import bans, disconnecting, kick, mute, unban, warns


def _markers(handler: Any) -> tuple[list[str], Any]:
    """Return the auth/rate-limit markers outside the wrapped handler."""
    current = handler
    markers: list[str] = []
    while hasattr(current, "__wrapped__"):
        freevars = current.__code__.co_freevars
        if "_limiter" in freevars:
            markers.append("ratelimiter")
        elif "min_role" in freevars:
            markers.append("guard")
        current = current.__wrapped__
    return markers, current


@pytest.mark.parametrize(
    ("handler", "name"),
    [
        (bans.cmd_ban_start, "cmd_ban_start"),
        (kick.cmd_kick, "cmd_kick"),
        (mute.cmd_mute, "cmd_mute"),
        (warns.cmd_warn, "cmd_warn"),
        (unban.cmd_unban, "cmd_unban"),
        (disconnecting.cmd_rmtc, "cmd_rmtc"),
    ],
)
def test_moderation_handlers_keep_the_required_decorator_order(
    handler: Any, name: str
) -> None:
    """The throttle must run before the tier gate for every moderation entry."""
    markers, inner = _markers(handler)
    assert markers == ["ratelimiter", "guard"]
    assert inner.__name__ == name
