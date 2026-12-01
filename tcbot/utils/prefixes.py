# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Command filter builder for all configured prefixes (/, !, .)."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from pyrogram import filters

from tcbot import cfg

if TYPE_CHECKING:
    from pyrogram import Client
    from pyrogram.filters import Filter

# * Precompiled: the parser runs on every incoming message, so the command
# * shapes must not recompile per call.
_COMMAND_RE = re.compile(r"[a-z][a-z0-9]*")
_MENTION_RE = re.compile(r"[A-Za-z0-9_]{5,32}")


# ──────────────────────── Prefix Resolution ─────────────────────── #


def _get_prefixes() -> list[str]:
    """Return command prefixes from the validated runtime configuration."""
    return [p for p in (cfg.prefixes or ["/"]) if p and p.strip()]


def _never_match_filter() -> Filter:
    """Return a valid filter that intentionally never matches a message."""
    return filters.create(_never_matches, name="NeverMatch")


async def _never_matches(_filter: Filter, _client: Client, _update: object) -> bool:
    """Never-match predicate that stays on the event loop."""
    return False


def _parse_prefixed_command(
    text: str,
    prefixes: tuple[str, ...],
    bot_username: str | None,
) -> tuple[str, str | None] | None:
    """Parse a lowercase prefixed command and validate any bot mention suffix."""
    if not prefixes:
        return None
    prefix = next((p for p in prefixes if text.startswith(p)), None)
    if prefix is None:
        return None
    remainder = text[len(prefix) :]
    # * A leading space is not a command; accepting it executed moderation on
    # * ordinary prose such as "/ warn me".
    if not remainder or remainder[0].isspace():
        return None
    token = remainder.split(None, 1)[0]
    command, separator, mention = token.partition("@")
    if not command or not _COMMAND_RE.fullmatch(command):
        return None
    if separator:
        if not mention or not _MENTION_RE.fullmatch(mention):
            return None
        if bot_username is None or mention.casefold() != bot_username.casefold():
            return None
    return command, mention or None


def _bot_username(client: Client) -> str | None:
    """Return the current bot username when the client is authorised."""
    me = getattr(client, "me", None)
    return (getattr(me, "username", None) or "").lstrip("@") or None


def _matcher(command: str | None, prefixes: tuple[str, ...]) -> Filter:
    """Build a Kurigram filter matching one command or any prefixed command."""

    async def check(_: Filter, client: Client, update: object) -> bool:
        # * Kurigram offloads synchronous filters to its small executor. Every
        # * message is tested against hundreds of these leaves, so keeping the
        # * predicate async avoids a thread-pool round trip per leaf.
        message = getattr(update, "text", None)
        if message is None:
            return False
        text = str(message)
        username = _bot_username(client) if "@" in text else None
        parsed = _parse_prefixed_command(text, prefixes, username)
        if parsed is None:
            return False
        return command is None or parsed[0] == command

    name = f"PrefixedCommand({command})" if command else "AnyPrefixedCommand"
    return filters.create(check, name=name)


# * Every command name registered through the builders below. The
# * conversation fallback must let a registered command reach its own handler;
# * a hand-maintained list of names has already drifted once and silently
# * swallowed a new command into an active flow.
_REGISTERED_COMMANDS: set[str] = set()


def _register_command(command: str) -> str:
    """Record one command name and return its normalized spelling."""
    normalized = command.lower()
    _REGISTERED_COMMANDS.add(normalized)
    return normalized


# ───────────────────────── Filter Builders ──────────────────────── #


def build_prefixed_filters(command: str) -> Filter:
    """Return a filter matching exact lowercase <prefix><command>."""
    return _matcher(
        _register_command(command),
        tuple(sorted(_get_prefixes(), key=len, reverse=True)),
    )


def match_prefixed_arg(
    text: str,
    command: str,
    args_pattern: str,
    *,
    bot_username: str | None = None,
) -> re.Match[str] | None:
    """Parse ``<prefix><command> <args>`` under every configured prefix.

    Deep links such as ``start appeal_<ref>`` must work with the same
    prefixes as ordinary commands. The argument expression is matched in
    full, so a longer or shorter payload never reaches the flow by accident.
    """
    chosen = tuple(sorted(_get_prefixes(), key=len, reverse=True))
    parsed = _parse_prefixed_command(text, chosen, bot_username)
    if parsed is None or parsed[0] != command.lower():
        return None
    prefix = next((p for p in chosen if text.startswith(p)), None)
    if prefix is None:
        return None
    parts = text[len(prefix) :].split(None, 1)
    if len(parts) != 2:
        return None
    return re.fullmatch(args_pattern, parts[1])


def build_prefixed_arg_filters(command: str, args_pattern: str) -> Filter:
    """Return a filter for ``<prefix><command> <args>`` on every prefix."""
    _register_command(command)

    async def check(_: Filter, client: Client, update: object) -> bool:
        text = getattr(update, "text", None)
        if text is None:
            return False
        text = str(text)
        username = _bot_username(client) if "@" in text else None
        return (
            match_prefixed_arg(text, command, args_pattern, bot_username=username)
            is not None
        )

    return filters.create(check, name=f"PrefixedCommandArgs({command})")


def _PrefixedCommandFilter(command: str, prefixes: list[str] | None = None) -> Filter:
    """Build a native filter for one command under the configured prefixes."""
    chosen = prefixes if prefixes is not None else _get_prefixes()
    return _matcher(
        _register_command(command), tuple(sorted(chosen, key=len, reverse=True))
    )


def _AnyPrefixedCommandFilter(
    prefixes: list[str] | None = None, *, name: str = ""
) -> Filter:
    """Build a native filter matching any prefixed command."""
    chosen = prefixes if prefixes is not None else _get_prefixes()
    return _matcher(None, tuple(sorted(chosen, key=len, reverse=True)))


_prefixes = tuple(sorted(_get_prefixes(), key=len, reverse=True))
ALL_PREFIXES_CMD_FILTER: Filter = (
    _matcher(None, _prefixes) if _prefixes else _never_match_filter()
)


def build_conversation_escape_filter(*own_commands: str) -> Filter:
    """Return a filter for commands that bypass conversation fallbacks.

    The predicate reads the command registry when the update arrives, so a
    command registered by any module after a flow filter was built still
    escapes the flow. The previous hand-maintained list had to be updated
    for every new command and silently swallowed one that was forgotten.
    """
    excluded = frozenset(command.lower() for command in own_commands)
    prefixes = tuple(sorted(_get_prefixes(), key=len, reverse=True))

    async def check(_: Filter, client: Client, update: object) -> bool:
        text = getattr(update, "text", None)
        if text is None:
            return False
        raw = str(text)
        username = _bot_username(client) if "@" in raw else None
        parsed = _parse_prefixed_command(raw, prefixes, username)
        if parsed is None:
            return False
        return parsed[0] in _REGISTERED_COMMANDS and parsed[0] not in excluded

    return filters.create(check, name="ConversationEscape")


# ──────────────────────── Argument Parsing ──────────────────────── #


def parse_cmd_args(text: str | None) -> list[str]:
    """Extract arguments from a prefixed command message text."""
    if not text:
        return []
    parts = text.strip().split(None, 1)
    if len(parts) < 2:
        return []
    return parts[1].split()
