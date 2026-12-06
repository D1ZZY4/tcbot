# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Central time and date helpers: UTC storage, display, and measurement."""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime, timedelta

from tcbot.utils.i18n import t

# ──────────────────────── Datetime Helpers ──────────────────────── #


def utc_now() -> datetime:
    """Return the current UTC datetime (tz-aware)."""
    return datetime.now(UTC)


def to_utc(dt: datetime) -> datetime:
    """Normalise dt to UTC; naive datetimes are assumed UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def fmt_date(dt: datetime) -> str:
    """Format the calendar date of dt as DD-MM-YYYY in UTC."""
    return to_utc(dt).strftime("%d-%m-%Y")


def fmt_time(dt: datetime) -> str:
    """Format the clock time of dt as HH:MM in UTC."""
    return to_utc(dt).strftime("%H:%M")


# ──────────────────────── Measurement Helpers ──────────────────────── #


def monotonic() -> float:
    """Return the monotonic clock in seconds, for measuring durations."""
    return time.monotonic()


def elapsed_ms(start: float) -> float:
    """Return milliseconds elapsed since a ``monotonic()`` reading."""
    return (time.monotonic() - start) * 1_000


# ────────────────────── Duration Helpers ──────────────────────────── #

_DURATION_RE = re.compile(r"^(\d+)(ye|mo|[smhdw])$", re.IGNORECASE)
_SECS_PER_HOUR: int = 3_600
_SECS_PER_DAY: int = 86_400
_DAYS_PER_YEAR: int = 365
_DAYS_PER_MONTH: int = 30
# * Telegram treats any restriction longer than 366 days as indefinite. A
# * finite stored expiry beyond that point would disagree with the actual
# * Telegram state, so the parser rejects the token instead of accepting a
# * mute the expiry sweep could never end. Omit the duration for a permanent
# * mute.
_MAX_DURATION_DAYS: int = 366
# * Telegram treats a restriction shorter than 30 seconds as permanent. A
# * 60-second floor keeps the stored expiry and the actual Telegram state in
# * agreement even after API-call latency.
_MIN_TELEGRAM_RESTRICTION_SECONDS: int = 60

# * Seconds in one unit of each accepted suffix. A dict lookup keeps the
# * conversion to the requested unit only: building every unit eagerly
# * overflowed ``timedelta`` for the year form and rejected a second-based
# * token that was still inside the documented cap.
_DURATION_UNIT_SECONDS: dict[str, int] = {
    "s": 1,
    "m": 60,
    "h": _SECS_PER_HOUR,
    "d": _SECS_PER_DAY,
    "w": 7 * _SECS_PER_DAY,
    "mo": _DAYS_PER_MONTH * _SECS_PER_DAY,
    "ye": _DAYS_PER_YEAR * _SECS_PER_DAY,
}


def looks_like_duration(raw: str) -> bool:
    """Return True when a token has the duration shape.

    The parser rejects a token beyond the finite cap or with a zero value.
    Callers use this shape check to refuse such a token explicitly instead of
    leaving it in a reason and silently applying a permanent restriction.
    """
    return bool(_DURATION_RE.match(raw.strip()))


def parse_duration(raw: str) -> timedelta | None:
    """Parse a duration token like '3d', '1mo', '2ye'. None if invalid."""
    m = _DURATION_RE.match(raw.strip())
    if not m:
        return None
    try:
        value = int(m.group(1))
    except ValueError:
        # * Python caps int(str) at 4300 digits; a longer token is simply an
        # * invalid duration, not a reason to abort the whole command.
        return None
    if value <= 0:
        # * timedelta(0) is falsy; a "0s" token must be invalid, never
        # * permanent (None would disable expiry on mute expiry paths).
        return None
    unit_seconds = _DURATION_UNIT_SECONDS.get(m.group(2).lower())
    if unit_seconds is None:
        return None
    try:
        result = timedelta(seconds=value * unit_seconds)
    except OverflowError:
        return None
    if result > timedelta(days=_MAX_DURATION_DAYS):
        return None
    if result < timedelta(seconds=_MIN_TELEGRAM_RESTRICTION_SECONDS):
        return timedelta(seconds=_MIN_TELEGRAM_RESTRICTION_SECONDS)
    return result


def fmt_duration(td: timedelta | None, locale: str | None = None) -> str:
    """Human-readable duration string for replies.

    A partial unit keeps its remainder (``90s`` renders as ``1m 30s``) so a
    restriction is never described as shorter than the stored duration.
    """
    if td is None:
        return t("muting.duration.permanent", locale, plain=True)
    total = int(td.total_seconds())
    if total < 60:
        return f"{total}s"
    if total < _SECS_PER_HOUR:
        minutes, seconds = divmod(total, 60)
        return f"{minutes}m" if not seconds else f"{minutes}m {seconds}s"
    if total < _SECS_PER_DAY:
        hours, remainder = divmod(total, _SECS_PER_HOUR)
        minutes = remainder // 60
        return f"{hours}h" if not minutes else f"{hours}h {minutes}m"
    days = total // _SECS_PER_DAY
    if days < 7:
        return f"{days}d"
    if days < 30:
        weeks, extra_days = divmod(days, 7)
        return f"{weeks}w" if not extra_days else f"{weeks}w {extra_days}d"
    if days < _DAYS_PER_YEAR:
        months, extra_days = divmod(days, _DAYS_PER_MONTH)
        return f"{months}mo" if not extra_days else f"{months}mo {extra_days}d"
    years, extra_days = divmod(days, _DAYS_PER_YEAR)
    return f"{years}ye" if not extra_days else f"{years}ye {extra_days}d"


def date_or_unknown(value: datetime | None, locale: str | None = None) -> str:
    """Format the calendar date or a localized Unknown fallback if missing."""
    return (
        fmt_date(value)
        if value
        else t("common.action.unknown_date", locale, plain=True)
    )


def time_or_unknown(value: datetime | None, locale: str | None = None) -> str:
    """Format the clock time or a localized Unknown fallback if missing."""
    return (
        fmt_time(value)
        if value
        else t("common.action.unknown_time", locale, plain=True)
    )
