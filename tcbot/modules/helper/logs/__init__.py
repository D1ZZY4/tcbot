# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Audit and operational log surfaces, grouped by domain.

Every module here builds the human-readable log message for one domain
(bans, moderation actions, appeals, proof captions, roles, promotions,
groups). Local runtime and error logging stays in
``tcbot.utils.logger`` and the error pipeline.
"""

from __future__ import annotations
