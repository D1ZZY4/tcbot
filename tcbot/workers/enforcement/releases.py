# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Detached claim-release registry for the enforcement worker."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from tcbot.database import moderation_delivery
from tcbot.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Sequence

# * Logger name kept at the pre-split path so log filters and test capture
# * keyed on the worker module keep matching after the package split.
log = get_logger("tcbot.workers.enforcement")

# * run_id, target_id, attempt_count observed at claim time.
Claim = tuple[int, int, int]

# * Shutdown bound for draining detached claim releases before the
# * database closes; a release that outlives it is cancelled and observed.
_CLAIM_RELEASE_DRAIN_TIMEOUT_S: float = 10.0


# * Strong references to shielded claim releases. A second cancellation
# * detaches the shielded task from its caller; the registry keeps it owned
# * (and observable) until it finishes instead of relying on the caller.
_claim_release_tasks: set[asyncio.Task[None]] = set()


def _observe_release(task: asyncio.Task[None]) -> None:
    """Observe a compensating release that outlives a cancelled caller."""
    _claim_release_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Enforcement claim release failed: %s", exc, exc_info=exc)


async def _release_and_defer(claims: Sequence[Claim], run_ids: Sequence[int]) -> None:
    """Return the claims this worker still owns, then defer their runs."""
    # * The target release is fenced by the attempt claimed here; a run-scoped
    # * write could terminalise another worker's delivery.
    pairs = [(target_id, attempt) for _run_id, target_id, attempt in claims]
    await moderation_delivery.release_claimed_targets(pairs)
    await moderation_delivery.defer_runs(run_ids)


def _start_claim_release(
    claims: Sequence[Claim], run_ids: Sequence[int]
) -> asyncio.Task[None]:
    """Own a shielded release so a second cancellation cannot strand it."""
    task = asyncio.create_task(
        _release_and_defer(claims, run_ids), name="tcbot-enforcement-claim-release"
    )
    _claim_release_tasks.add(task)
    task.add_done_callback(_observe_release)
    return task


async def drain_claim_releases() -> None:
    """Await detached claim releases within a bounded shutdown window.

    A second cancellation can detach a shielded release from its caller;
    the registry keeps it owned until it finishes. Both phases wait with
    ``asyncio.wait`` against a remaining budget, so a task that never
    finishes (or suppresses one cancellation) cannot hold the join past
    the deadline the way an unbounded gather could. Survivors are
    cancelled, joined within a second bounded window, and reported at
    warning level if they still outlive it; the done callbacks still
    observe their outcomes.
    """
    if not _claim_release_tasks:
        return
    loop = asyncio.get_running_loop()
    cancelled: asyncio.CancelledError | None = None

    async def _wait_until(bound: float) -> None:
        nonlocal cancelled
        while _claim_release_tasks:
            live = [task for task in list(_claim_release_tasks) if not task.done()]
            if not live:
                return
            remaining = bound - loop.time()
            if remaining <= 0:
                return
            try:
                await asyncio.shield(asyncio.wait(live, timeout=remaining))
            except asyncio.CancelledError as exc:
                if cancelled is None:
                    cancelled = exc

    await _wait_until(loop.time() + _CLAIM_RELEASE_DRAIN_TIMEOUT_S)
    if _claim_release_tasks:
        for task in list(_claim_release_tasks):
            task.cancel()
        await _wait_until(loop.time() + _CLAIM_RELEASE_DRAIN_TIMEOUT_S)
        if _claim_release_tasks:
            log.warning(
                "Enforcement claim releases survived cancellation at shutdown; "
                "leaving %d task(s).",
                len(_claim_release_tasks),
            )
    if cancelled is not None:
        raise cancelled


__all__ = ["Claim", "drain_claim_releases"]
