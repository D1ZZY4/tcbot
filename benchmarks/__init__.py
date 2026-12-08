# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Service-free in-process benchmarks, runnable as ``python -m benchmarks``.

Importing the package installs hermetic environment defaults, so no
benchmark module can reach a configured deployment even when
``config.env`` holds real credentials.
"""

from __future__ import annotations

import os

# * Mirror tests/conftest.py: a real export wins, an unset value never points
# * at a live endpoint.
for _dummy_key, _dummy_value in (
    ("BOT_TOKEN", "000000:dummy-token-for-bench00000000000000"),
    ("DATABASE_URL", "postgresql://tcbot:dummy@127.0.0.1:1/tcbot_placeholder"),
    ("OWNER_ID", "1"),
    ("PROOFS", "-1000000000001"),
):
    if not os.environ.get(_dummy_key, "").strip():
        os.environ[_dummy_key] = _dummy_value
del _dummy_key, _dummy_value
