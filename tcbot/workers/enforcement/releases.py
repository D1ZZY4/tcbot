# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Detached claim-release registry for the enforcement worker."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tcbot import database as db
from tcbot.database import moderation_delivery
from tcbot.utils.tasks import ClaimReleaseRegistry

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Sequence

# * run_id, target_id, attempt_count observed at claim time.
Claim = tuple[int, int, int]

# * Shutdown bound for draining detached claim releases before the
# * database closes; a release that outlives it is cancelled and observed.
_CLAIM_RELEASE_DRAIN_TIMEOUT_S: float = 10.0


# * Strong references to shielded claim releases. A second cancellation
# * detaches the shielded task from its caller; the registry keeps it owned
# * (and observable) until it finishes instead of relying on the caller.
_claim_releases = ClaimReleaseRegistry("Enforcement", "tcbot.workers.enforcement")


async def _release_and_defer(claims: Sequence[Claim], run_ids: Sequence[int]) -> None:
    """Return the claims this worker still owns, then defer their runs."""
    # * The target release is fenced by the attempt claimed here; a run-scoped
    # * write could terminalise another worker's delivery.
    pairs = [(target_id, attempt) for _run_id, target_id, attempt in claims]
    if db.mtproto.is_auth_dead():
        # * The session was invalidated before delivery: hand each claim's
        # * attempt increment back instead of spending it. This path is
        # * database-only, so it runs safely after parking, before close.
        await moderation_delivery.refund_claimed_targets(pairs)
    else:
        await moderation_delivery.release_claimed_targets(pairs)
    await moderation_delivery.defer_runs(run_ids)


def _start_claim_release(
    claims: Sequence[Claim], run_ids: Sequence[int]
) -> asyncio.Task[None]:
    """Own a shielded release so a second cancellation cannot strand it."""
    return _claim_releases.start(
        _release_and_defer(claims, run_ids), name="tcbot-enforcement-claim-release"
    )


async def drain_claim_releases() -> None:
    """Await detached claim releases within a bounded shutdown window."""
    await _claim_releases.drain(timeout=_CLAIM_RELEASE_DRAIN_TIMEOUT_S)


__all__ = ["Claim", "drain_claim_releases"]
