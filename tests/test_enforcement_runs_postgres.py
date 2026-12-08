# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Durable enforcement runs: atomic decisions, per-group delivery, repair."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING, cast

import pytest
from sqlalchemy import select

from tcbot import cfg
from tcbot.database import (
    bans_db,
    groups_db,
    kicks_db,
    moderation_delivery,
    mutes_db,
    notifications_db,
)
from tcbot.database import engine as engine_module
from tcbot.database.base import (
    moderation_actions,
    moderation_appeals,
    moderation_enforcement_runs,
    moderation_enforcement_targets,
    moderation_notification_tasks,
    telegram_chats,
    telegram_users,
)
from tcbot.database.types import as_int
from tcbot.utils.time_and_date import utc_now
from tests.postgres_support import reset_community, seed_chats, seed_users

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from tcbot.database.documents import EvidenceItemDoc


@pytest.fixture
async def run_db(postgres_db: str) -> AsyncIterator[str]:
    await reset_community()
    await seed_users(7)
    await seed_chats(-1001, cfg.proofs[0])
    yield postgres_db
    await reset_community()


def _proof() -> list[EvidenceItemDoc]:
    return [{"media_type": "photo", "archive_message_id": 501}]


async def test_unban_refuses_a_superseded_ban(run_db: str) -> None:
    """A stale unban must not revoke a different active decision."""
    await bans_db.create_ban(
        42,
        "spam",
        7,
        501,
        0,
        "liferun0002",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
    )

    revoked, run_id = await bans_db.revoke_ban_and_queue_unban(
        42,
        8,
        [-1001],
        expected_action_id=999_999,
    )

    assert revoked == 0
    assert run_id is None
    active = await engine_module.fetch_one(
        select(moderation_actions.c.id).where(
            moderation_actions.c.external_ref == "liferun0002",
            moderation_actions.c.status == "active",
        )
    )
    assert active is not None


async def test_unban_revokes_and_queues_the_delivery(run_db: str) -> None:
    await bans_db.create_ban(
        42,
        "spam",
        7,
        501,
        0,
        "liferun0001",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
    )
    await bans_db.submit_appeal("liferun0001", 42, "please", 900)

    revoked, run_id = await bans_db.revoke_ban_and_queue_unban(
        42,
        8,
        [-1001],
        review_chat_id=-1001,
        review_message_id=900,
    )

    assert revoked == 1
    assert run_id is not None
    actor = await engine_module.fetch_one(
        select(telegram_users.c.user_id).where(telegram_users.c.user_id == 8)
    )
    assert actor == {"user_id": 8}
    action = await engine_module.fetch_one(
        select(moderation_actions.c.status).where(
            moderation_actions.c.external_ref == "liferun0001"
        )
    )
    assert action == {"status": "revoked"}
    appeal = await engine_module.fetch_one(
        select(moderation_appeals.c.status).where(
            moderation_appeals.c.action_id
            == select(moderation_actions.c.id)
            .where(moderation_actions.c.external_ref == "liferun0001")
            .scalar_subquery()
        )
    )
    assert appeal == {"status": "withdrawn"}
    target = await engine_module.fetch_one(
        select(
            moderation_enforcement_targets.c.chat_id,
            moderation_enforcement_targets.c.status,
        ).where(moderation_enforcement_targets.c.run_id == run_id)
    )
    assert target == {"chat_id": -1001, "status": "pending"}
    card = await engine_module.fetch_one(
        select(
            moderation_notification_tasks.c.chat_id,
            moderation_notification_tasks.c.message_id,
            moderation_notification_tasks.c.state,
        ).where(
            moderation_notification_tasks.c.action_id
            == select(moderation_actions.c.id)
            .where(moderation_actions.c.external_ref == "liferun0001")
            .scalar_subquery()
        )
    )
    assert card == {"chat_id": -1001, "message_id": 900, "state": "pending"}

    claimed = await moderation_delivery.claim_run(run_id)
    assert claimed is not None
    targets = await moderation_delivery.claim_targets(run_id)
    assert [as_int(target["chat_id"]) for target in targets] == [-1001]
    await moderation_delivery.complete_target(
        as_int(targets[0]["id"]),
        expected_attempt=as_int(targets[0]["attempt_count"]),
        status="succeeded",
        outcome="succeeded",
    )
    report = await moderation_delivery.run_report(run_id)
    assert report is not None
    assert report["status"] == "completed"
    assert report["succeeded_count"] == 1
    assert report["failed_count"] == 0
    report_targets = cast("list[dict[str, object]]", report["targets"])
    assert report_targets[0]["title"] == "Group -1001"

    again = await bans_db.revoke_ban_and_queue_unban(42, 7, [-1001])
    assert again == (0, None)


async def test_a_revoke_run_sees_a_newer_active_decision(run_db: str) -> None:
    """A re-ban after an unban marks the old revoke as superseded.

    The worker has to know that the target is restricted again, so an old
    retried revoke cannot lift the newer ban.
    """
    await bans_db.create_ban(
        42,
        "first",
        7,
        501,
        0,
        "liferun0101",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
    )
    _, run_id = await bans_db.revoke_ban_and_queue_unban(42, 8, [-1001])
    assert run_id is not None

    await bans_db.create_ban(
        42,
        "second",
        7,
        502,
        0,
        "liferun0102",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
    )

    action = await moderation_delivery.load_run_action(run_id)
    assert action is not None
    assert action["newer_active"] is True
    assert action["active_ban"] is True


async def test_an_expired_newer_decision_does_not_supersede_a_revoke(
    run_db: str,
) -> None:
    """A decision past its deadline is not in force before the expiry sweep."""
    await bans_db.create_ban(
        42,
        "first",
        7,
        501,
        0,
        "liferun0103",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
    )
    _, run_id = await bans_db.revoke_ban_and_queue_unban(42, 8, [-1001])
    assert run_id is not None
    await bans_db.create_ban(
        42,
        "second",
        7,
        502,
        0,
        "liferun0104",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
        # * A real short deadline: the facts row is immutable by design, so
        # * the decision has to be filed with the expiry it will actually have.
        until_date=utc_now() + timedelta(seconds=1),
    )
    await asyncio.sleep(1.2)

    action = await moderation_delivery.load_run_action(run_id)
    assert action is not None
    assert action["newer_active"] is False
    assert action["active_ban"] is False


async def test_appeal_approval_is_one_decision(run_db: str) -> None:
    await bans_db.create_ban(
        42,
        "spam",
        7,
        501,
        0,
        "liferun0002",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
    )
    await bans_db.submit_appeal("liferun0002", 42, "please", 901)
    claimed = await bans_db.claim_appeal_decision("liferun0002", 901)
    assert claimed is True

    accepted, run_id = await bans_db.approve_appeal_and_queue_unban(
        "liferun0002", 7, "Owner", 7, [-1001]
    )

    assert accepted is True
    assert run_id is not None
    action = await engine_module.fetch_one(
        select(
            moderation_actions.c.status,
            moderation_actions.c.metadata,
        ).where(moderation_actions.c.external_ref == "liferun0002")
    )
    assert action is not None
    assert action["status"] == "revoked"
    assert "review_message_id" not in action["metadata"]
    appeal = await engine_module.fetch_one(
        select(
            moderation_appeals.c.status,
            moderation_appeals.c.reviewed_by_user_id,
        ).where(
            moderation_appeals.c.action_id
            == select(moderation_actions.c.id)
            .where(moderation_actions.c.external_ref == "liferun0002")
            .scalar_subquery()
        )
    )
    assert appeal == {"status": "accepted", "reviewed_by_user_id": 7}


async def test_a_ban_apply_run_is_queued_with_the_decision(run_db: str) -> None:
    ban = await bans_db.create_ban(
        42,
        "spam",
        7,
        501,
        0,
        "liferun0003",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
        enforcement_chat_ids=[-1001],
    )

    run_id = ban.get("enforcement_run_id")
    assert isinstance(run_id, int)
    run = await engine_module.fetch_one(
        select(
            moderation_enforcement_runs.c.operation,
            moderation_enforcement_runs.c.status,
        ).where(moderation_enforcement_runs.c.id == run_id)
    )
    assert run == {"operation": "apply", "status": "queued"}
    target = await engine_module.fetch_one(
        select(moderation_enforcement_targets.c.chat_id).where(
            moderation_enforcement_targets.c.run_id == run_id
        )
    )
    assert target == {"chat_id": -1001}


async def test_a_mute_apply_run_keeps_the_requested_duration(run_db: str) -> None:
    _, run_id = await mutes_db.record_mute(
        43,
        -1001,
        "spam",
        7,
        requested_duration_seconds=3600,
        enforcement_chat_ids=[-1001],
    )

    assert isinstance(run_id, int)
    run = await engine_module.fetch_one(
        select(moderation_enforcement_runs.c.operation).where(
            moderation_enforcement_runs.c.id == run_id
        )
    )
    assert run == {"operation": "apply"}
    action = await engine_module.fetch_one(
        select(moderation_actions.c.metadata).where(
            moderation_actions.c.target_user_id == 43,
            moderation_actions.c.action_type == "mute",
        )
    )
    assert action is not None
    assert action["metadata"]["requested_duration_seconds"] == 3600


async def test_an_unmute_revokes_and_queues_the_restore(run_db: str) -> None:
    action_id, apply_run = await mutes_db.record_mute(
        43,
        -1001,
        "spam",
        7,
        enforcement_chat_ids=[-1001],
    )
    assert isinstance(apply_run, int)

    revoked, run_id = await mutes_db.revoke_mute_and_queue_unmute(43, 8, [-1001])

    assert revoked == 1
    assert isinstance(run_id, int)
    action = await engine_module.fetch_one(
        select(moderation_actions.c.status).where(moderation_actions.c.id == action_id)
    )
    assert action == {"status": "revoked"}
    run = await engine_module.fetch_one(
        select(
            moderation_enforcement_runs.c.operation,
            moderation_enforcement_runs.c.status,
        ).where(moderation_enforcement_runs.c.id == run_id)
    )
    assert run == {"operation": "revoke", "status": "queued"}
    target = await engine_module.fetch_one(
        select(moderation_enforcement_targets.c.chat_id).where(
            moderation_enforcement_targets.c.run_id == run_id
        )
    )
    assert target == {"chat_id": -1001}

    again = await mutes_db.revoke_mute_and_queue_unmute(43, 8, [-1001])
    assert again == (0, None)


async def test_review_card_outbox_round_trip(run_db: str) -> None:
    ban = await bans_db.create_ban(
        42,
        "spam",
        7,
        501,
        0,
        "liferun0004",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
    )
    action_id = as_int(ban.get("id"))
    await notifications_db.enqueue_review_card_edit(action_id, -1001, 900)

    tasks = await notifications_db.claim_due_tasks(10, retry_after=timedelta(minutes=5))
    assert tasks
    task = tasks[0]
    assert as_int(task.get("action_id")) == action_id
    assert as_int(task.get("message_id")) == 900

    task_id = as_int(task.get("id"))
    await notifications_db.complete_task(task_id, state="sent")
    row = await engine_module.fetch_one(
        select(
            moderation_notification_tasks.c.state,
            moderation_notification_tasks.c.attempts,
        ).where(moderation_notification_tasks.c.id == task_id)
    )
    assert row == {"state": "sent", "attempts": 1}


async def test_a_kick_can_queue_its_unban_repair(run_db: str) -> None:
    kick_id = await kicks_db.log_kick(44, -1001, "spam", 7)

    run_id = await moderation_delivery.queue_kick_unban_repair(kick_id, -1001, 7)

    assert run_id is not None
    run = await engine_module.fetch_one(
        select(
            moderation_enforcement_targets.c.chat_id,
        ).where(moderation_enforcement_targets.c.run_id == run_id)
    )
    assert run == {"chat_id": -1001}


async def test_a_kick_status_follows_its_delivery(run_db: str) -> None:
    """A failed kick is distinguishable, and its repair restores completed."""
    await seed_users(44)
    kick_id = await kicks_db.log_kick(44, -1001, "spam", 7)

    # * log_kick records the row failed and queues its repair in the same
    # * transaction, so there is no completed row left for a second failure.
    assert await kicks_db.mark_kick_failed(kick_id) is False
    status = await engine_module.fetch_value(
        select(moderation_actions.c.status).where(moderation_actions.c.id == kick_id)
    )
    assert status == "failed"

    assert await kicks_db.mark_kick_completed(kick_id) is True
    status = await engine_module.fetch_value(
        select(moderation_actions.c.status).where(moderation_actions.c.id == kick_id)
    )
    assert status == "completed"


async def test_an_exhausted_failed_target_can_be_re_driven(run_db: str) -> None:
    """An operator can retry a run whose automatic budget is spent."""
    ban = await bans_db.create_ban(
        42,
        "spam",
        7,
        501,
        0,
        "liferun0005",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
        enforcement_chat_ids=[-1001],
    )
    run_id = ban.get("enforcement_run_id")
    assert isinstance(run_id, int)

    assert await moderation_delivery.claim_run(run_id) is not None
    targets = await moderation_delivery.claim_targets(run_id)
    assert len(targets) == 1
    await moderation_delivery.complete_target(
        as_int(targets[0]["id"]),
        expected_attempt=as_int(targets[0]["attempt_count"]),
        status="failed",
        outcome="failed",
        error_kind="Forbidden",
        error_detail="not enough rights",
    )

    report = await moderation_delivery.run_report(run_id)
    assert report is not None
    assert report["status"] == "failed"
    listed = await moderation_delivery.list_unsettled_runs()
    assert any(as_int(row.get("id")) == run_id for row in listed)

    repaired = await moderation_delivery.redrive_run(run_id)
    assert repaired.state == "queued"
    assert repaired.targets == 1
    run = await engine_module.fetch_one(
        select(moderation_enforcement_runs.c.status).where(
            moderation_enforcement_runs.c.id == run_id
        )
    )
    assert run == {"status": "queued"}

    assert await moderation_delivery.claim_run(run_id) is not None
    retried = await moderation_delivery.claim_targets(run_id)
    assert len(retried) == 1
    assert as_int(retried[0]["attempt_count"]) == 2


async def test_a_repair_can_target_one_group(run_db: str) -> None:
    """A single chat id re-drives that group and leaves the others failed."""
    await seed_chats(-1002)
    ban = await bans_db.create_ban(
        42,
        "spam",
        7,
        501,
        0,
        "liferun0007",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
        enforcement_chat_ids=[-1001, -1002],
    )
    run_id = ban.get("enforcement_run_id")
    assert isinstance(run_id, int)
    assert await moderation_delivery.claim_run(run_id) is not None
    targets = await moderation_delivery.claim_targets(run_id)
    assert len(targets) == 2
    for target in targets:
        await moderation_delivery.complete_target(
            as_int(target["id"]),
            expected_attempt=as_int(target["attempt_count"]),
            status="failed",
            outcome="failed",
            error_kind="Forbidden",
            error_detail="not enough rights",
        )

    repaired = await moderation_delivery.redrive_run(run_id, chat_id=-1001)
    assert repaired.state == "queued"
    assert repaired.targets == 1

    rows = await engine_module.fetch_all(
        select(
            moderation_enforcement_targets.c.chat_id,
            moderation_enforcement_targets.c.next_retry_at,
        ).where(moderation_enforcement_targets.c.run_id == run_id)
    )
    retry_by_chat = {
        as_int(row["chat_id"]): row["next_retry_at"] is not None for row in rows
    }
    assert retry_by_chat == {-1001: True, -1002: False}


async def test_a_cancelled_run_is_not_re_driven(run_db: str) -> None:
    ban = await bans_db.create_ban(
        42,
        "spam",
        7,
        501,
        0,
        "liferun0006",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
        enforcement_chat_ids=[-1001],
    )
    run_id = ban.get("enforcement_run_id")
    assert isinstance(run_id, int)
    assert await moderation_delivery.claim_run(run_id) is not None
    await moderation_delivery.cancel_run(
        run_id, error_detail="superseded", expected=True
    )
    metadata = await engine_module.fetch_value(
        select(moderation_enforcement_runs.c.metadata).where(
            moderation_enforcement_runs.c.id == run_id
        )
    )
    assert metadata == {"cancel_reason": "superseded"}

    assert (await moderation_delivery.redrive_run(run_id)).state == "cancelled"
    assert (await moderation_delivery.redrive_run(999_999)).state == "missing"


async def test_cancel_run_terminalises_pending_targets(run_db: str) -> None:
    """A cancelled run leaves no pending target that a worker could claim."""
    ban = await bans_db.create_ban(
        45,
        "spam",
        7,
        501,
        0,
        "liferun0010",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
        enforcement_chat_ids=[-1001],
    )
    run_id = ban.get("enforcement_run_id")
    assert isinstance(run_id, int)
    assert await moderation_delivery.claim_run(run_id) is not None

    await moderation_delivery.cancel_run(
        run_id, error_detail="unaddressable target", expected=True
    )

    run = await engine_module.fetch_one(
        select(moderation_enforcement_runs.c.status).where(
            moderation_enforcement_runs.c.id == run_id
        )
    )
    assert run == {"status": "cancelled"}
    target = await engine_module.fetch_one(
        select(
            moderation_enforcement_targets.c.status,
            moderation_enforcement_targets.c.last_error_kind,
            moderation_enforcement_targets.c.last_error_detail,
            moderation_enforcement_targets.c.next_retry_at,
        ).where(moderation_enforcement_targets.c.run_id == run_id)
    )
    assert target is not None
    assert target["status"] == "failed"
    assert target["last_error_kind"] == "expected_cancel"
    assert target["last_error_detail"] == "unaddressable target"
    assert target["next_retry_at"] is None
    assert await moderation_delivery.claim_targets(run_id) == []


async def test_cancel_run_clears_a_failed_target_retry(run_db: str) -> None:
    """A terminal cancellation leaves no retry deadline that can never fire."""
    ban = await bans_db.create_ban(
        53,
        "spam",
        7,
        501,
        0,
        "liferuncancelretry1",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
        enforcement_chat_ids=[-1001],
    )
    run_id = ban.get("enforcement_run_id")
    assert isinstance(run_id, int)
    assert await moderation_delivery.claim_run(run_id) is not None
    target = (await moderation_delivery.claim_targets(run_id))[0]
    assert await moderation_delivery.complete_target(
        as_int(target["id"]),
        expected_attempt=as_int(target["attempt_count"]),
        status="failed",
        outcome="failed",
        error_kind="RuntimeError",
        error_detail="transient",
        retry_after=timedelta(minutes=5),
    )

    outcome = await moderation_delivery.cancel_run(
        run_id, error_detail="operator cancelled", expected=True
    )

    assert outcome == "cancelled"
    run = await engine_module.fetch_one(
        select(moderation_enforcement_runs.c.status).where(
            moderation_enforcement_runs.c.id == run_id
        )
    )
    assert run == {"status": "cancelled"}
    row = await engine_module.fetch_one(
        select(
            moderation_enforcement_targets.c.status,
            moderation_enforcement_targets.c.next_retry_at,
        ).where(moderation_enforcement_targets.c.id == as_int(target["id"]))
    )
    assert row == {"status": "failed", "next_retry_at": None}


async def test_bulk_redrive_skips_a_permanent_target(run_db: str) -> None:
    await seed_chats(-1002)
    ban = await bans_db.create_ban(
        46,
        "spam",
        7,
        501,
        0,
        "liferun0011",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
        enforcement_chat_ids=[-1001, -1002],
    )
    run_id = ban.get("enforcement_run_id")
    assert isinstance(run_id, int)
    assert await moderation_delivery.claim_run(run_id) is not None
    targets = await moderation_delivery.claim_targets(run_id)
    assert len(targets) == 2
    for target in targets:
        permanent = as_int(target["chat_id"]) == -1001
        await moderation_delivery.complete_target(
            as_int(target["id"]),
            expected_attempt=as_int(target["attempt_count"]),
            status="failed",
            outcome="failed",
            error_kind="permanent" if permanent else "Forbidden",
            error_detail="no address" if permanent else "temporary",
        )

    repaired = await moderation_delivery.redrive_run(run_id)
    assert repaired.state == "queued"
    assert repaired.targets == 1
    rows = await engine_module.fetch_all(
        select(
            moderation_enforcement_targets.c.chat_id,
            moderation_enforcement_targets.c.next_retry_at,
        ).where(moderation_enforcement_targets.c.run_id == run_id)
    )
    assert {
        as_int(row["chat_id"]): row["next_retry_at"] is not None for row in rows
    } == {-1001: False, -1002: True}


async def test_single_chat_redrive_overrides_the_permanent_guard(run_db: str) -> None:
    """After restoring access an operator can retry one permanent group."""
    ban = await bans_db.create_ban(
        47,
        "spam",
        7,
        501,
        0,
        "liferun0012",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
        enforcement_chat_ids=[-1001],
    )
    run_id = ban.get("enforcement_run_id")
    assert isinstance(run_id, int)
    assert await moderation_delivery.claim_run(run_id) is not None
    targets = await moderation_delivery.claim_targets(run_id)
    await moderation_delivery.complete_target(
        as_int(targets[0]["id"]),
        expected_attempt=as_int(targets[0]["attempt_count"]),
        status="failed",
        outcome="failed",
        error_kind="permanent",
        error_detail="no rights",
    )

    skipped = await moderation_delivery.redrive_run(run_id)
    assert skipped.state == "permanent_only"
    assert skipped.targets == 1

    retried = await moderation_delivery.redrive_run(
        run_id, chat_id=-1001, include_permanent=True
    )
    assert retried.state == "queued"
    assert retried.targets == 1


async def test_defer_runs_returns_only_untouched_claims(run_db: str) -> None:
    """A stopped run goes back to the queue; an in-flight target stays owned."""
    first = await bans_db.create_ban(
        42,
        "spam",
        7,
        501,
        0,
        "liferun0008",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
        enforcement_chat_ids=[-1001],
    )
    second = await bans_db.create_ban(
        43,
        "spam",
        7,
        502,
        0,
        "liferun0009",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
        enforcement_chat_ids=[-1001],
    )
    first_id = first["enforcement_run_id"]
    second_id = second["enforcement_run_id"]
    assert isinstance(first_id, int)
    assert isinstance(second_id, int)
    assert await moderation_delivery.claim_run(first_id) is not None
    assert await moderation_delivery.claim_run(second_id) is not None
    assert await moderation_delivery.claim_targets(second_id)

    assert await moderation_delivery.defer_runs([first_id, second_id]) == 1

    statuses = {
        row["id"]: row["status"]
        for row in await engine_module.fetch_all(
            select(
                moderation_enforcement_runs.c.id,
                moderation_enforcement_runs.c.status,
            ).where(moderation_enforcement_runs.c.id.in_([first_id, second_id]))
        )
    }
    assert statuses == {first_id: "queued", second_id: "running"}


async def test_a_stale_attempt_cannot_settle_a_newer_claim(run_db: str) -> None:
    """A worker whose lease was replaced must not record the new attempt."""
    ban = await bans_db.create_ban(
        48,
        "spam",
        7,
        501,
        0,
        "liferunstale1",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
        enforcement_chat_ids=[-1001],
    )
    run_id = ban.get("enforcement_run_id")
    assert isinstance(run_id, int)
    assert await moderation_delivery.claim_run(run_id) is not None
    first = (await moderation_delivery.claim_targets(run_id))[0]
    first_id = as_int(first["id"])
    first_attempt = as_int(first["attempt_count"])
    assert await moderation_delivery.complete_target(
        first_id,
        expected_attempt=first_attempt,
        status="failed",
        outcome="failed",
        error_kind="TimedOut",
        error_detail="network down",
        retry_after=timedelta(seconds=0),
    )
    await moderation_delivery.requeue_stale_runs(timedelta(seconds=0))
    assert await moderation_delivery.claim_run(run_id) is not None
    second = (await moderation_delivery.claim_targets(run_id))[0]
    second_attempt = as_int(second["attempt_count"])
    assert second_attempt == first_attempt + 1

    settled = await moderation_delivery.complete_target(
        first_id,
        expected_attempt=first_attempt,
        status="succeeded",
        outcome="succeeded",
    )

    assert settled is False
    row = await engine_module.fetch_one(
        select(
            moderation_enforcement_targets.c.status,
            moderation_enforcement_targets.c.attempt_count,
        ).where(moderation_enforcement_targets.c.id == first_id)
    )
    assert row == {"status": "in_progress", "attempt_count": second_attempt}
    assert await moderation_delivery.complete_target(
        first_id,
        expected_attempt=second_attempt,
        status="succeeded",
        outcome="succeeded",
    )


async def test_cancelling_a_run_keeps_another_workers_claim(run_db: str) -> None:
    """A cancellation must not terminalise a delivery that is in flight."""
    ban = await bans_db.create_ban(
        49,
        "spam",
        7,
        501,
        0,
        "liferuncancel1",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
        enforcement_chat_ids=[-1001],
    )
    run_id = ban.get("enforcement_run_id")
    assert isinstance(run_id, int)
    assert await moderation_delivery.claim_run(run_id) is not None
    target = (await moderation_delivery.claim_targets(run_id))[0]
    target_id = as_int(target["id"])
    attempt = as_int(target["attempt_count"])

    outcome = await moderation_delivery.cancel_run(
        run_id, error_detail="superseded while delivering"
    )

    assert outcome == "in_progress"
    row = await engine_module.fetch_one(
        select(
            moderation_enforcement_runs.c.status,
            moderation_enforcement_runs.c.metadata,
        ).where(moderation_enforcement_runs.c.id == run_id)
    )
    assert row is not None
    assert row["status"] == "running"
    assert row["metadata"]["cancel_reason"] == "superseded while delivering"
    target_row = await engine_module.fetch_one(
        select(moderation_enforcement_targets.c.status).where(
            moderation_enforcement_targets.c.id == target_id
        )
    )
    assert target_row == {"status": "in_progress"}
    assert await moderation_delivery.complete_target(
        target_id,
        expected_attempt=attempt,
        status="succeeded",
        outcome="succeeded",
    )


async def test_a_cancel_reason_survives_an_already_completed_run(run_db: str) -> None:
    """A late cancellation annotates the run without rewriting its verdict."""
    ban = await bans_db.create_ban(
        50,
        "spam",
        7,
        501,
        0,
        "liferuncancel2",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
        enforcement_chat_ids=[-1001],
    )
    run_id = ban.get("enforcement_run_id")
    assert isinstance(run_id, int)
    assert await moderation_delivery.claim_run(run_id) is not None
    target = (await moderation_delivery.claim_targets(run_id))[0]
    assert await moderation_delivery.complete_target(
        as_int(target["id"]),
        expected_attempt=as_int(target["attempt_count"]),
        status="succeeded",
        outcome="succeeded",
    )

    outcome = await moderation_delivery.cancel_run(
        run_id, error_detail="a concurrent expiry asked first"
    )

    assert outcome == "terminal"
    row = await engine_module.fetch_one(
        select(
            moderation_enforcement_runs.c.status,
            moderation_enforcement_runs.c.metadata,
        ).where(moderation_enforcement_runs.c.id == run_id)
    )
    assert row is not None
    assert row["status"] == "completed"
    assert row["metadata"]["cancel_reason"] == "a concurrent expiry asked first"


async def test_a_terminal_join_repair_does_not_block_the_next_episode(
    run_db: str,
) -> None:
    """A later join gets a new repair after the previous one finished."""
    ban = await bans_db.create_ban(
        51,
        "spam",
        7,
        501,
        0,
        "liferunjoin1",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
        enforcement_chat_ids=[-1001],
    )
    action_id = as_int(ban.get("id"))
    assert action_id > 0

    first = await moderation_delivery.queue_join_enforcement(action_id, -1001)
    assert first is not None
    assert await moderation_delivery.claim_run(first) is not None
    target = (await moderation_delivery.claim_targets(first))[0]
    assert await moderation_delivery.complete_target(
        as_int(target["id"]),
        expected_attempt=as_int(target["attempt_count"]),
        status="succeeded",
        outcome="succeeded",
    )

    second = await moderation_delivery.queue_join_enforcement(action_id, -1001)

    assert second is not None
    assert second != first
    second_target = await engine_module.fetch_one(
        select(moderation_enforcement_targets.c.chat_id).where(
            moderation_enforcement_targets.c.run_id == second
        )
    )
    assert second_target == {"chat_id": -1001}


async def test_a_claim_release_touches_only_the_owned_targets(run_db: str) -> None:
    """A release is target-scoped: the sibling claim stays in progress."""
    await seed_chats(-1002)
    ban = await bans_db.create_ban(
        52,
        "spam",
        7,
        501,
        0,
        "liferunrelease1",
        destination_chat_id=cfg.proofs[0],
        proof_items=_proof(),
        proof_expected_count=1,
        enforcement_chat_ids=[-1001, -1002],
    )
    run_id = ban.get("enforcement_run_id")
    assert isinstance(run_id, int)
    assert await moderation_delivery.claim_run(run_id) is not None
    targets = await moderation_delivery.claim_targets(run_id)
    assert len(targets) == 2
    released_target, kept_target = targets
    released_id = as_int(released_target["id"])
    kept_id = as_int(kept_target["id"])

    assert (
        await moderation_delivery.release_claimed_targets(
            [(released_id, as_int(released_target["attempt_count"]))]
        )
        == 1
    )

    row = await engine_module.fetch_one(
        select(
            moderation_enforcement_targets.c.status,
            moderation_enforcement_targets.c.last_error_kind,
        ).where(moderation_enforcement_targets.c.id == released_id)
    )
    assert row == {"status": "failed", "last_error_kind": "worker_cancelled"}
    kept = await engine_module.fetch_one(
        select(moderation_enforcement_targets.c.status).where(
            moderation_enforcement_targets.c.id == kept_id
        )
    )
    assert kept == {"status": "in_progress"}
    assert await moderation_delivery.complete_target(
        kept_id,
        expected_attempt=as_int(kept_target["attempt_count"]),
        status="succeeded",
        outcome="succeeded",
    )


async def test_a_destination_is_registered_without_rewriting_a_group(
    run_db: str,
) -> None:
    await groups_db.ensure_destinations([(-100555, False)])

    channel = await engine_module.fetch_one(
        select(telegram_chats.c.chat_type).where(telegram_chats.c.chat_id == -100555)
    )
    assert channel == {"chat_type": "channel"}

    await groups_db.ensure_destinations([(-1001, False)])

    group = await engine_module.fetch_one(
        select(telegram_chats.c.chat_type).where(telegram_chats.c.chat_id == -1001)
    )
    assert group == {"chat_type": "supergroup"}
