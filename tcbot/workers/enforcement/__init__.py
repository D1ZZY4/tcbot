# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Durable moderation delivery worker package.

The delivery core lives in :mod:`tcbot.workers.enforcement.core`, the
pre-claim gates in :mod:`tcbot.workers.enforcement.gates`, the outcome
recording and reporting in :mod:`tcbot.workers.enforcement.reporting`,
and the detached claim-release registry in
:mod:`tcbot.workers.enforcement.releases`. This initializer forwards
nothing; import each symbol from its defining submodule.
"""

from __future__ import annotations
