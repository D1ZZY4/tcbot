# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Credential-shape redaction shared by console and report output."""

from __future__ import annotations

import re

# * No leading word boundary: a token inside "bot<token>/..." must still be
# * redacted when the exact configured value is unavailable.
_TOKEN_RE = re.compile(r"(?<!\d)\d{6,}:[A-Za-z0-9_-]{20,}\b")
_URL_CREDENTIALS_RE = re.compile(r"://(?:[^:@/\s]+)?:[^@/\s]+@")
# * Arbitrary key/value credentials in exception text. A traceback can embed
# * an HTTP body, an ORM bind, or a provider error that spells the secret as
# * "token=...", "password: ...", or a quoted JSON field. Those shapes do not
# * match a Telegram bot token and would otherwise reach the log channel.
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)(?<!\w)(?P<key>[\"']?(?:(?:[A-Za-z0-9]+[_-]+)?(?:token|password|passwd|"
    r"secret|api[_-]?key|api[_-]?hash|access[_-]?token|refresh[_-]?token|"
    r"private[_-]?key|client[_-]?secret|auth[_-]?key|session|dsn|"
    r"database[_-]?url|redis[_-]?url))[\"']?)"
    r"(?P<sep>\s*[:=]\s*)"
    r"(?P<value>\"[^\"]*\"|'[^']*'|[^&\s,;#\"']+)"
)
# * Authorization headers carry an opaque credential rather than a key/value
# * pair. Basic and Bearer are the two schemes the bot's integrations can emit.
_AUTH_SCHEME_RE = re.compile(r"(?i)\b(?P<scheme>bearer|basic)\s+[A-Za-z0-9._~+/=-]+")
# * GitHub credentials appear in CI log artifacts the exact-value layer cannot
# * see (the scrub process may not hold the token). Classic PAT/OAuth/install
# * prefixes and fine-grained PATs carry enough length to match safely; the
# * length floor avoids fragments. Pre-2021 40-hex classic tokens have no
# * prefix and remain covered only by exact-value scrubbing where available.
_GITHUB_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"
)


def _redact_assignment(match: re.Match[str]) -> str:
    """Keep the key readable and replace only the credential value."""
    return f"{match.group('key')}{match.group('sep')}[REDACTED]"


def _redact_auth_scheme(match: re.Match[str]) -> str:
    """Keep the scheme readable and replace the opaque credential."""
    return f"{match.group('scheme')} [REDACTED]"


def redact_credential_shapes(text: str) -> str:
    """Mask token-shaped strings and credential assignments in *text*.

    This is the shape-based layer of redaction. Consumers with access to the
    configured values replace those exactly before calling this helper, and
    this layer then masks any remaining credential-shaped assignments.
    """
    text = _GITHUB_TOKEN_RE.sub("[REDACTED_TOKEN]", text)
    text = _TOKEN_RE.sub("[REDACTED_TOKEN]", text)
    text = _URL_CREDENTIALS_RE.sub("://[REDACTED]@", text)
    text = _SECRET_ASSIGNMENT_RE.sub(_redact_assignment, text)
    return _AUTH_SCHEME_RE.sub(_redact_auth_scheme, text)


__all__ = ["redact_credential_shapes"]
