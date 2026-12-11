#!/usr/bin/env python3
# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Scrub credential shapes and exact configured values from a log stream.

Used by the 24/7 runner workflow, whose bot.log ships as a public
artifact: shape redaction comes from the canonical owner
(:func:`tcbot.utils.redaction.redact_credential_shapes`), then the exact
values of the secret environment variables present in this process are
replaced. Input is a file argument or stdin; output is stdout. Values
shorter than eight characters are never replaced (they would mangle
ordinary text and cannot be real configured secrets of these kinds).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tcbot.utils.redaction import redact_credential_shapes  # noqa: E402

_SECRET_ENV_NAMES: tuple[str, ...] = (
    "BOT_TOKEN",
    "API_HASH",
    "SENTRY_DSN",
    "DATABASE_URL",
    "REDIS_URL",
    "BOT_PAT",
    "GH_TOKEN",
    # * The runner log ships as a public artifact, so the deployment
    # * identifiers are scrubbed with the same exact-value rule: the
    # * Owner id and every configured federation chat id (including
    # * the chat/thread composite forms, whose parts are scrubbed by
    # * scrub() below).
    "OWNER_ID",
    "MAIN_GROUP",
    "MAIN_CHANNEL",
    "PROOFS",
    "LOGS",
    "LOGS_ERRORS",
    "APPEALS",
    "INFRA_CHAT_IDS",
)
_MIN_EXACT_LEN: int = 8


def scrub(text: str) -> str:
    """Return *text* with exact configured secrets and credential shapes masked."""
    candidates: set[str] = set()
    for name in _SECRET_ENV_NAMES:
        value = os.environ.get(name, "")
        candidates.add(value)
        # * Chat destinations accept chat_id/thread_id and list forms;
        # * scrub each >= 8 character part so a bare chat id in a log
        # * line is masked even when the composite never appears whole.
        for part in value.replace(",", " ").replace("/", " ").split():
            if len(part) >= _MIN_EXACT_LEN:
                candidates.add(part)
    # * Longest first: a shorter identifier (an Owner id) must not be
    # * replaced inside a longer one (a chat id containing it).
    for candidate in sorted(
        (c for c in candidates if len(c) >= _MIN_EXACT_LEN),
        key=len,
        reverse=True,
    ):
        text = text.replace(candidate, "[REDACTED]")
    return redact_credential_shapes(text)


def main() -> int:
    """Scrub stdin, or the file named by the first argument, to stdout."""
    if len(sys.argv) > 2:
        print("usage: scrub_log.py [log-file]", file=sys.stderr)
        return 2
    if len(sys.argv) == 2:
        text = Path(sys.argv[1]).read_text(encoding="utf-8", errors="ignore")
    else:
        text = sys.stdin.read()
    sys.stdout.write(scrub(text))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
