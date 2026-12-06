# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Stats menu surfaces: overview, roster, member lists, and ban search."""

from __future__ import annotations

from tcbot.modules.helper.menus.stats.bans import BanViews
from tcbot.modules.helper.menus.stats.chats import ChatViews
from tcbot.modules.helper.menus.stats.overview import OverviewViews
from tcbot.modules.helper.menus.stats.search import (
    CHAT_KEY,
    MSG_KEY,
    RESULTS_KEY,
    SEARCH_DEADLINE_KEY,
    SEARCH_KEY,
    SearchViews,
)
from tcbot.modules.helper.menus.stats.users import PeopleViews


class Stats(OverviewViews, PeopleViews, ChatViews, BanViews, SearchViews):
    """All view builders for /tcstats."""


__all__ = [
    "CHAT_KEY",
    "MSG_KEY",
    "RESULTS_KEY",
    "SEARCH_DEADLINE_KEY",
    "SEARCH_KEY",
    "Stats",
]
