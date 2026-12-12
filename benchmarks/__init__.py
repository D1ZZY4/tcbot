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

# * Mirror tests/conftest.py: pin unconditionally. Benchmarks have no
# * legitimate reason to inherit real credentials from an exported shell
# * environment, and load_dotenv without override would otherwise adopt
# * them from config.env on any key left unpinned here.
for _dummy_key, _dummy_value in (
    ("BOT_TOKEN", "000000:dummy-token-for-lint000000000000000"),
    ("DATABASE_URL", "postgresql://tcbot:dummy@127.0.0.1:1/tcbot_placeholder"),
    ("OWNER_ID", "1"),
    ("PROOFS", "-1000000000001"),
    ("MAIN_GROUP", "-1000000000002"),
    ("MAIN_CHANNEL", "-1000000000003"),
    ("LOGS", "-1000000000004"),
    ("LOGS_ERRORS", "-1000000000005"),
    ("APPEALS", "-1000000000006"),
    ("API_ID", "0"),
    ("API_HASH", ""),
    ("REDIS_URL", ""),
    ("DB_SCHEMA", "public"),
    ("DB_POOL_SIZE", "5"),
    ("DB_MAX_OVERFLOW", "5"),
    ("PG_CRON_ENABLED", "false"),
    ("COMMUNITY_NAME", "Bot"),
    ("PREFIXES", '["/", "!", "."]'),
    ("PORT", "5000"),
    ("BIND_HOST", "0.0.0.0"),
    ("LOG_LEVEL", "INFO"),
    ("KURIGRAM_WORKERS", "0"),
    ("MTPROTO_SESSION", "tcbot_mtproto"),
    ("ALBUM_DEBOUNCE_SECONDS", "4"),
    ("PROMOTION_REQUEST_TTL_DAYS", "7"),
    ("WARN_LIMIT", "3"),
    ("FED_WARN_LIMIT", "0"),
    ("WARN_EXPIRY_DAYS", "0"),
    ("INFRA_CHAT_IDS", "[]"),
    ("MODULES_LOAD", ""),
    ("MODULES_NO_LOAD", ""),
    ("SENTRY_DSN", ""),
):
    os.environ[_dummy_key] = _dummy_value
del _dummy_key, _dummy_value
