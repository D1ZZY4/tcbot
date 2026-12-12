# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Corrective queue versioning, target disposition, and terminal warn clears."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from tcbot import cfg
from tcbot.database import bans_db, moderation_delivery, warns_db
from tcbot.database import engine as engine_module
from tcbot.database.base import (
    moderation_actions,
    moderation_enforcement_runs,
    moderation_enforcement_targets,
)
from tests.postgres_support import reset_community, seed_chats, seed_users

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from tcbot.database.documents import EvidenceItemDoc


@pytest.fixture
async def corrective_db(postgres_db: str) -> AsyncIterator[str]:
    await reset_community()
    await seed_users(7)
    await seed_chats(-1001, -1002, cfg.proofs[0])
    yield postgres_db
    await reset_community()


def _proof() -> list[EvidenceItemDoc]:
    return [{"media_type": "photo", "archive_message_id": 501}]


async def _ban_action_id(ref: str) -> int:
    row = await engine_module.fetch_one(
        select(moderation_actions.c.id).where(moderation_actions.c.external_ref == ref)
    )
    assert row is not None
    return int(row["id"])


async def test_a_cancelled_corrective_run_versions_instead_of_wedging(
    corrective_db: str,
) -> None:
    """A cancelled v1 corrective key must not poison every later queue call."""
    await bans_db.create_ban(
        42,
        "spam",
        7,
        501,
        0,
        "corrective0001",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
    )
    action_id = await _ban_action_id("corrective0001")

    first = await moderation_delivery.queue_stale_apply_revoke(
        action_id, [-1001], token="99"
    )
    assert first is not None
    await moderation_delivery.cancel_run(
        first, error_detail="test cancellation", expected=True
    )

    second = await moderation_delivery.queue_stale_apply_revoke(
        action_id, [-1001], token="99"
    )
    assert second is not None
    assert second != first
    key_row = await engine_module.fetch_one(
        select(moderation_enforcement_runs.c.idempotency_key).where(
            moderation_enforcement_runs.c.id == second
        )
    )
    assert key_row is not None
    assert str(key_row["idempotency_key"]).endswith(":v2")

    # * While v2 is queued, a later call with a new chat extends the same run.
    again = await moderation_delivery.queue_stale_apply_revoke(
        action_id, [-1002], token="99"
    )
    assert again == second
    target_rows = await engine_module.fetch_all(
        select(moderation_enforcement_targets.c.chat_id).where(
            moderation_enforcement_targets.c.run_id == second
        )
    )
    assert {int(row["chat_id"]) for row in target_rows} == {-1001, -1002}


async def test_run_target_disposition_counts_retryable_rows(
    corrective_db: str,
) -> None:
    """Pending targets count as retryable with no connected-chat condition."""
    await bans_db.create_ban(
        42,
        "spam",
        7,
        501,
        0,
        "corrective0002",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
        enforcement_chat_ids=[-1001],
    )
    action_id = await _ban_action_id("corrective0002")
    run_id = await moderation_delivery.queue_stale_apply_revoke(
        action_id, [-1001], token="7"
    )
    assert run_id is not None

    total, retryable = await moderation_delivery.run_target_disposition(run_id)

    assert total == 1
    assert retryable == 1


async def test_terminal_warn_candidates_find_landed_automated_bans(
    corrective_db: str,
) -> None:
    """A terminal automated ban with live warns in landed chats is a candidate."""
    await warns_db.add_warn(42, "spam", 7, -1001)
    doc = await bans_db.create_ban(
        42,
        "spam",
        7,
        0,
        0,
        action_origin="automated",
        origin_chat_id=-1001,
        enforcement_chat_ids=[-1001],
    )
    run_id = doc.get("enforcement_run_id")
    assert isinstance(run_id, int)

    runs = await moderation_delivery.claim_runs(1)
    assert [int(run["id"]) for run in runs] == [run_id]
    targets = await moderation_delivery.claim_targets(run_id, 10)
    assert len(targets) == 1
    settled = await moderation_delivery.complete_target(
        int(targets[0]["id"]),
        expected_attempt=int(targets[0]["attempt_count"]),
        status="succeeded",
        outcome="succeeded",
    )
    assert settled is True

    candidates = await moderation_delivery.terminal_warn_clear_candidates()
    assert candidates.get(42) == [-1001]

    await warns_db.clear_warns_for_chats(42, [-1001])
    candidates = await moderation_delivery.terminal_warn_clear_candidates()
    assert 42 not in candidates
