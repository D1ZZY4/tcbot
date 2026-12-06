# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Proof-step backend: the shared media filter.

The prompt and keyboard surfaces live in
:mod:`tcbot.modules.helper.menus.proof`; import them there.
"""

from __future__ import annotations

from pyrogram import filters
from pyrogram.filters import Filter as BaseFilter

# * Proof media shapes accepted everywhere: photos, videos, GIFs
# * (animations), and files. Voice notes, video notes, and stickers stay
# * rejected: they are not visual evidence. Single owner shared by every
# * proof receiver and unexpected-type handler so the two can never drift
# * apart within one conversation or across conversations.
PROOF_MEDIA_FILTER: BaseFilter = (
    filters.photo | filters.video | filters.animation | filters.document
)
