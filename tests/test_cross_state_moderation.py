# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Cross-state moderation: a mute must not lift an active federation ban."""

from __future__ import annotations

from tcbot.workers.enforcement.gates import _delivery_refusal


def test_a_mute_apply_yields_to_an_active_ban() -> None:
    """A queued mute must not replace an active ban's rights object."""
    action = {
        "action_status": "active",
        "action_type": "mute",
        "active_ban": True,
    }

    result = _delivery_refusal(action, "apply")
    assert result is not None
    reason, expected = result

    assert "active federation ban" in reason
    assert expected is True


def test_a_mute_revoke_yields_to_an_active_ban() -> None:
    """channels.editBanned replaces all rights, so an unmute can clear a ban."""
    action = {
        "action_status": "revoked",
        "action_type": "mute",
        "active_ban": True,
    }

    result = _delivery_refusal(action, "revoke")
    assert result is not None
    reason, expected = result

    assert "active federation ban" in reason
    assert expected is True


def test_a_mute_revoke_without_an_active_ban_still_runs() -> None:
    """The normal unmute path is unchanged when no ban is in force."""
    action = {
        "action_status": "revoked",
        "action_type": "mute",
        "active_ban": False,
    }

    assert _delivery_refusal(action, "revoke") is None


def test_a_ban_revoke_yields_to_an_active_mute() -> None:
    """Lifting a ban replaces all rights, so it must not clear an active mute."""
    action = {
        "action_status": "revoked",
        "action_type": "ban",
        "active_mute": True,
        "active_ban": False,
    }

    result = _delivery_refusal(action, "revoke")
    assert result is not None
    reason, expected = result

    assert "active federation mute" in reason
    assert expected is True


def test_a_ban_revoke_without_an_active_mute_still_runs() -> None:
    """The normal unban path is unchanged when no mute is in force."""
    action = {
        "action_status": "revoked",
        "action_type": "ban",
        "active_mute": False,
        "active_ban": False,
    }

    assert _delivery_refusal(action, "revoke") is None


def test_a_kick_reconcile_yields_to_an_active_mute() -> None:
    """The kick repair lift must not clear an active mute either."""
    action = {
        "action_status": "failed",
        "action_type": "kick",
        "active_mute": True,
        "active_ban": False,
    }

    result = _delivery_refusal(action, "reconcile")
    assert result is not None
    reason, expected = result

    assert "active federation mute" in reason
    assert expected is True
