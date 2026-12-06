# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Check menu surfaces: profile, ban and appeal lists, and event histories."""

from __future__ import annotations

from tcbot.modules.helper.menus.check.bans import CheckBansMixin
from tcbot.modules.helper.menus.check.events import CheckEventsMixin
from tcbot.modules.helper.menus.check.profile import CheckProfileMixin


class Check(CheckProfileMixin, CheckBansMixin, CheckEventsMixin):
    """All view builders for the /check user-profile command."""


__all__ = ["Check"]
