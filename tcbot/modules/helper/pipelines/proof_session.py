# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Storage and shutdown owner for in-flight moderation proof collections."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import monotonic

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from pyrogram.types import Message

log = get_logger(__name__)

# * Upper bound for the shutdown drain of the pending proof flushes.
_PROOF_DRAIN_TIMEOUT_S: float = 30.0


def _observe_late_flush(task: asyncio.Task[None]) -> None:
    """Retrieve the outcome of a flush that outlived the bounded drain."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Proof flush failed after the drain: %s", exc, exc_info=exc)


@dataclass
class ProofSession:
    """One in-progress proof collection keyed by ``(chat_id, user_id)``."""

    msgs: list[Message] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    scope: dict[str, Any] = field(default_factory=dict)
    deadline: float = 0.0
    last_arrival: float = 0.0
    flushing: bool = False
    cancelled: bool = False
    flush_task: asyncio.Task[None] | None = None


class ProofSessionRegistry:
    """Owns the live proof sessions and their shutdown contract.

    The registry is independent of the ban executor: the conversation creates a
    session, attaches its flush task, and consumes the same object. Keeping
    the lifecycle here makes it testable without importing the executor.
    """

    __slots__ = ("_sessions",)

    def __init__(self) -> None:
        """Create an empty registry."""
        self._sessions: dict[tuple[int, int], ProofSession] = {}

    def get(self, key: tuple[int, int]) -> ProofSession | None:
        """Return the session of one conversation, when present."""
        return self._sessions.get(key)

    def add(self, key: tuple[int, int], session: ProofSession) -> None:
        """Register a new session for one conversation."""
        self._sessions[key] = session

    def pop(
        self, key: tuple[int, int], session: ProofSession | None = None
    ) -> ProofSession | None:
        """Remove one session, optionally only when it is still the same."""
        current = self._sessions.get(key)
        if current is None or (session is not None and current is not session):
            return None
        return self._sessions.pop(key)

    def items(self) -> Iterator[tuple[tuple[int, int], ProofSession]]:
        """Return a snapshot of the live sessions for cancellation paths."""
        return iter(list(self._sessions.items()))

    def values(self) -> list[ProofSession]:
        """Return the live sessions in insertion order."""
        return list(self._sessions.values())

    def __getitem__(self, key: tuple[int, int]) -> ProofSession:
        """Return the session of one conversation."""
        return self._sessions[key]

    def __setitem__(self, key: tuple[int, int], session: ProofSession) -> None:
        """Register a session through the mapping shape."""
        self._sessions[key] = session

    def __delitem__(self, key: tuple[int, int]) -> None:
        """Remove a session through the mapping shape."""
        del self._sessions[key]

    def __contains__(self, key: object) -> bool:
        """Return whether one conversation still has a session."""
        return key in self._sessions

    def __len__(self) -> int:
        """Return the number of live sessions."""
        return len(self._sessions)

    async def drain(self) -> None:
        """Let pending flushes finish within one bounded grace window.

        The registry is re-snapshotted until it empties or the budget ends,
        so a session created while the drain waits still belongs to it. The
        waits are shielded: a second cancellation during shutdown remembers
        the signal and keeps waiting instead of abandoning a half-applied
        ban. When the grace window expires every remaining flush, executing
        included, is cancelled and awaited: teardown stops the client and
        the database next, and a flush must never run underneath them. A
        decision already committed by then is durable; the worker delivers
        it on the next boot.
        """
        deadline = monotonic() + _PROOF_DRAIN_TIMEOUT_S
        cancelled: asyncio.CancelledError | None = None
        while True:
            live = [
                session.flush_task
                for session in self._sessions.values()
                if session.flush_task is not None and not session.flush_task.done()
            ]
            if not live:
                break
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            try:
                await asyncio.shield(asyncio.wait(live, timeout=remaining))
            except asyncio.CancelledError as exc:
                if cancelled is None:
                    cancelled = exc
        remaining_tasks = [
            session.flush_task
            for session in self._sessions.values()
            if session.flush_task is not None and not session.flush_task.done()
        ]
        if remaining_tasks:
            log.warning(
                "Proof flushes still running after %.0fs; cancelling %d task(s).",
                _PROOF_DRAIN_TIMEOUT_S,
                len(remaining_tasks),
            )
            for task in remaining_tasks:
                task.cancel()
            # * The join after cancellation is bounded too: a flush that
            # * suppresses cancellation must not hang shutdown forever. A
            # * survivor is left to loop teardown with its outcome observed.
            try:
                _done, pending = await asyncio.wait(
                    remaining_tasks, timeout=_PROOF_DRAIN_TIMEOUT_S
                )
            except asyncio.CancelledError as exc:
                if cancelled is None:
                    cancelled = exc
                pending = set(remaining_tasks)
            for task in pending:
                task.add_done_callback(_observe_late_flush)
            if pending:
                log.warning(
                    "Proof flushes survived cancellation; leaving %d task(s) to "
                    "loop teardown.",
                    len(pending),
                )
        if cancelled is not None:
            raise cancelled


async def replace_live_session(
    registry: ProofSessionRegistry,
    scope: dict[str, Any],
    chat_id: int,
    user_id: int,
    clear_state: Callable[[dict[str, Any]], None],
) -> bool:
    """Cancel an unfinished proof session before a new command replaces its scope.

    Returns False when the old session already entered execution: cancelling a
    ban mid-fan-out would leave a record with no enforcement.
    """
    key = (chat_id, user_id)
    session = registry.get(key)
    if session is None:
        return True
    if session.flushing:
        return False
    registry.pop(key, session)
    session.cancelled = True
    if session.flush_task is not None:
        session.flush_task.cancel()
        await asyncio.gather(session.flush_task, return_exceptions=True)
    clear_state(session.scope)
    clear_state(scope)
    return True


proof_sessions = ProofSessionRegistry()
