# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Handler decorator wiring: the rate limiter stays outside the permission gate."""

from __future__ import annotations

from typing import Any

import pytest

from tcbot.modules import (
    admins,
    bans,
    connect,
    disconnecting,
    kick,
    maintenance,
    mute,
    netspeed,
    promote_requests,
    unban,
    warns,
)
from tcbot.modules.helper.handlers import ConversationHandler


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
        (maintenance.cmd_leaveall, "cmd_leaveall"),
        (maintenance.cmd_cleanup, "cmd_cleanup"),
        (maintenance.cmd_repair, "cmd_repair"),
        (admins.cmd_promote, "cmd_promote"),
        (admins.cmd_demote, "cmd_demote"),
        (connect.cmd_reconnect, "cmd_reconnect"),
        (promote_requests.cmd_promote_list, "cmd_promote_list"),
        (warns.cmd_unwarn, "cmd_unwarn"),
        (warns.cmd_warnlist, "cmd_warnlist"),
        (warns.cmd_resetwarns, "cmd_resetwarns"),
        (mute.cmd_unmute, "cmd_unmute"),
        (netspeed.cmd_ping, "cmd_ping"),
        (netspeed.cmd_speedtest, "cmd_speedtest"),
    ],
)
def test_tier_gated_handlers_keep_the_required_decorator_order(
    handler: Any, name: str
) -> None:
    """The throttle must run before the tier gate for every tier-gated entry."""
    markers, inner = _markers(handler)
    assert markers == ["ratelimiter", "guard"]
    assert inner.__name__ == name


def test_conversation_handler_rejects_unknown_kwargs() -> None:
    """PTB-style scoping flags fail loudly instead of being swallowed."""
    with pytest.raises(TypeError):
        ConversationHandler(per_chat=True)  # type: ignore[call-arg]
    assert ConversationHandler.END == -1
