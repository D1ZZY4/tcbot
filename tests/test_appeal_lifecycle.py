# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""An appeal is a record, not a message.

The appeal against a ban has to be a row of its own: the reviewer
decides on that row, the rejection cooldown reads it, and the audit
trail of who lifted or refused a ban is built from it. The submission
and the review slot therefore land in one transaction, and the decisions
close the row they decided.

The rules the table enforces are checked against the database and not
against a double: only the banned user may appeal, only an active ban
may receive an appeal, and one decision carries one open appeal.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from tcbot import database as db
from tcbot.database import engine as engine_module
from tcbot.database.base import (
    moderation_actions,
    moderation_appeals,
    moderation_cases,
    moderation_notification_tasks,
)
from tcbot.utils.time_and_date import utc_now
from tests.postgres_support import (
    reset_community,
    seed_action,
    seed_chats,
    seed_users,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from sqlalchemy.ext.asyncio import AsyncSession

# * The public reference of the decision under test. The column accepts
# * ten to thirty-two lowercase alphanumerics.
_BAN_REF: str = "banappeal01"
_TARGET_ID: int = 9
_REVIEWER_ID: int = 1

pytestmark = [pytest.mark.postgres]


@pytest.fixture
async def ban_db(postgres_db: str) -> AsyncIterator[str]:
    """Start from an empty community that holds one active ban."""
    await reset_community()
    await seed_users(_REVIEWER_ID, _TARGET_ID)
    await seed_chats(-1001)
    yield postgres_db
    await reset_community()


async def _store_ban(
    sess: AsyncSession,
    *,
    active: bool = True,
    expires_in: float | None = None,
) -> int:
    """Store one active ban and return its action id.

    A decision is created in its initial status, so a ban that must not
    receive an appeal is created active and revoked afterwards: the
    insert guard refuses a decision that starts in a terminal state.
    ``expires_in`` gives a timed ban a near-future deadline; the insert
    guard refuses an expiry that is not after creation.
    """
    case = (
        (
            await sess.execute(
                pg_insert(moderation_cases)
                .values(
                    subject_user_id=_TARGET_ID,
                    title="Appeal under review",
                    status="open",
                    source="manual",
                    opened_by_user_id=_REVIEWER_ID,
                    requires_evidence=False,
                )
                .returning(moderation_cases.c.id)
            )
        )
        .mappings()
        .first()
    )
    assert case is not None
    values: dict[str, Any] = {
        "action_type": "ban",
        "scope_type": "community",
        "target_user_id": _TARGET_ID,
        "actor_user_id": _REVIEWER_ID,
        "reason": "spam",
        "status": "active",
        "external_ref": _BAN_REF,
        "case_id": case["id"],
        "metadata": {},
        # * The automated origin needs no archived proof, so the test can
        # * file the decision without one.
        "action_origin": "automated",
    }
    if expires_in is not None:
        values["expires_at"] = utc_now() + timedelta(seconds=expires_in)
    action = (
        (
            await sess.execute(
                pg_insert(moderation_actions)
                .values(**values)
                .returning(moderation_actions.c.id)
            )
        )
        .mappings()
        .first()
    )
    assert action is not None
    if not active:
        await sess.execute(
            moderation_actions.update()
            .where(moderation_actions.c.id == action["id"])
            .values(status="revoked")
        )
    return int(action["id"])


async def _appeals() -> list[dict[str, Any]]:
    """Return every appeal of the decision under test."""
    return await engine_module.fetch_all(
        moderation_appeals.select().order_by(moderation_appeals.c.id)
    )


async def _seed_ban(
    active: bool = True,  # noqa: FBT001, FBT002
    *,
    expires_in: float | None = None,
) -> int:
    """Store the decision under test in its own transaction."""

    async def _work(sess: AsyncSession) -> int:
        return await _store_ban(sess, active=active, expires_in=expires_in)

    return await engine_module.run_transaction(_work)


async def test_the_submission_records_the_appeal(ban_db: str) -> None:
    """A submitted appeal becomes a row of its own."""
    await _seed_ban()

    claimed = await db.bans_db.submit_appeal(
        _BAN_REF, _TARGET_ID, "please reconsider", 77
    )

    assert claimed is True
    rows = await _appeals()
    assert len(rows) == 1
    assert rows[0]["status"] == "pending"
    assert rows[0]["appellant_user_id"] == _TARGET_ID
    assert rows[0]["appeal_text"] == "please reconsider"
    assert rows[0]["reviewed_by_user_id"] is None


async def test_the_decision_carries_the_claimed_slot(ban_db: str) -> None:
    """The submission claims the review slot of the decision."""
    await _seed_ban()

    await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "please reconsider", 77)

    ban = await db.bans_db.get_ban(_BAN_REF)
    assert ban is not None
    assert ban.get("review_message_id") == 77


async def test_a_second_submission_is_refused(ban_db: str) -> None:
    """A decision that carries an open appeal does not take a second one."""
    await _seed_ban()

    first = await db.bans_db.submit_appeal(
        _BAN_REF, _TARGET_ID, "please reconsider", 77
    )
    second = await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "again please", 78)

    assert first is True
    assert second is False
    rows = await _appeals()
    assert len(rows) == 1
    assert rows[0]["appeal_text"] == "please reconsider"


async def test_the_acceptance_closes_the_appeal(ban_db: str) -> None:
    """An accepted appeal names the reviewer and the moment of the decision."""
    await _seed_ban()
    await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "please reconsider", 77)

    accepted, run_id = await db.bans_db.approve_appeal_and_queue_unban(
        _BAN_REF, _REVIEWER_ID, "Admin", _REVIEWER_ID, ()
    )

    assert accepted is True
    assert run_id is not None
    rows = await _appeals()
    assert rows[0]["status"] == "accepted"
    assert rows[0]["reviewed_by_user_id"] == _REVIEWER_ID
    assert rows[0]["resolved_at"] is not None


async def test_the_acceptance_shows_up_on_the_decision(ban_db: str) -> None:
    """The decision carries the outcome of the appeal it received."""
    await _seed_ban()
    await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "please reconsider", 77)

    await db.bans_db.approve_appeal_and_queue_unban(
        _BAN_REF, _REVIEWER_ID, "Admin", _REVIEWER_ID, ()
    )

    ban = await db.bans_db.get_ban(_BAN_REF)
    assert ban is not None
    assert ban.get("rejected_by_id") == _REVIEWER_ID
    # * An accepted appeal is not a rejection, so it must not start the
    # * rejection cooldown.
    assert ban.get("rejected_at") is None
    assert ban.get("is_active") is False


async def test_the_rejection_closes_the_appeal_and_frees_the_slot(
    ban_db: str,
) -> None:
    """A rejected appeal names the reviewer and releases the review slot."""
    await _seed_ban()
    await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "please reconsider", 77)

    assert await db.bans_db.reject_appeal(_BAN_REF, _REVIEWER_ID, "Admin") is True

    rows = await _appeals()
    assert rows[0]["status"] == "rejected"
    assert rows[0]["reviewed_by_user_id"] == _REVIEWER_ID
    assert rows[0]["resolved_at"] is not None
    ban = await db.bans_db.get_ban(_BAN_REF)
    assert ban is not None
    assert ban.get("review_message_id") is None
    assert ban.get("rejected_at") is not None


async def test_a_stale_release_does_not_start_the_cooldown(ban_db: str) -> None:
    """A stale review is withdrawn, not rejected, so reappeal stays open."""
    await _seed_ban()
    await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "please reconsider", 77)

    assert await db.bans_db.release_stale_review(_BAN_REF, 77) is True

    ban = await db.bans_db.get_ban(_BAN_REF)
    assert ban is not None
    assert ban.get("rejected_at") is None


async def test_a_rejected_decision_takes_a_new_appeal(ban_db: str) -> None:
    """A closed appeal releases the decision for a later appeal."""
    await _seed_ban()
    await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "please reconsider", 77)
    assert await db.bans_db.reject_appeal(_BAN_REF, _REVIEWER_ID, "Admin") is True

    claimed = await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "again please", 78)

    assert claimed is True
    rows = await _appeals()
    assert len(rows) == 2
    assert rows[0]["status"] == "rejected"
    assert rows[1]["status"] == "pending"


async def test_the_stale_release_withdraws_the_appeal(ban_db: str) -> None:
    """A stale card is released together with the appeal it belongs to."""
    await _seed_ban()
    await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "please reconsider", 77)

    withdrawn = await db.bans_db.release_stale_review(_BAN_REF, 77)

    assert withdrawn is True
    rows = await _appeals()
    assert rows[0]["status"] == "withdrawn"
    ban = await db.bans_db.get_ban(_BAN_REF)
    assert ban is not None
    assert ban.get("review_message_id") is None


async def test_the_stale_release_lets_a_new_appeal_in(ban_db: str) -> None:
    """A withdrawn appeal does not occupy the decision any more."""
    await _seed_ban()
    await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "please reconsider", 77)
    await db.bans_db.release_stale_review(_BAN_REF, 77)

    claimed = await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "again please", 78)

    assert claimed is True
    rows = await _appeals()
    assert len(rows) == 2
    assert rows[1]["status"] == "pending"


async def test_the_stale_release_leaves_a_newer_review_untouched(
    ban_db: str,
) -> None:
    """A stale release must match the card it judged, not whatever is live."""
    await _seed_ban()
    await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "please reconsider", 77)

    withdrawn = await db.bans_db.release_stale_review(_BAN_REF, 76)

    assert withdrawn is False
    ban = await db.bans_db.get_ban(_BAN_REF)
    assert ban is not None
    assert ban.get("review_message_id") == 77
    rows = await _appeals()
    assert rows[0]["status"] == "pending"


async def test_only_the_banned_user_may_appeal(ban_db: str) -> None:
    """The database refuses an appeal from somebody else."""
    await _seed_ban()

    with pytest.raises(Exception):  # noqa: B017
        await db.bans_db.submit_appeal(_BAN_REF, 42, "not my ban", 77)

    assert await _appeals() == []


async def test_a_refused_submission_leaves_the_slot_free(ban_db: str) -> None:
    """A refused submission does not claim the review slot of the decision.

    The claim and the appeal row are one unit of work: when the insert
    fails, the claim has to fail with it. A claim that survived the
    failure would block every later appeal for the decision, because the
    slot would stay occupied by an appeal row that does not exist.
    """
    await _seed_ban()

    with pytest.raises(Exception):  # noqa: B017
        await db.bans_db.submit_appeal(_BAN_REF, 42, "not my ban", 77)

    ban = await db.bans_db.get_ban(_BAN_REF)
    assert ban is not None
    assert ban.get("review_message_id") is None


async def test_the_banned_user_may_appeal_after_a_refused_submission(
    ban_db: str,
) -> None:
    """The refused submission left nothing behind that blocks a later appeal."""
    await _seed_ban()

    with pytest.raises(Exception):  # noqa: B017
        await db.bans_db.submit_appeal(_BAN_REF, 42, "not my ban", 77)

    claimed = await db.bans_db.submit_appeal(
        _BAN_REF, _TARGET_ID, "please reconsider", 78
    )

    assert claimed is True
    rows = await _appeals()
    assert len(rows) == 1
    assert rows[0]["appellant_user_id"] == _TARGET_ID


async def test_only_an_active_ban_may_receive_an_appeal(ban_db: str) -> None:
    """The database refuses an appeal against a decision that was lifted."""
    await _seed_ban(active=False)

    claimed = await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "too late", 77)

    assert claimed is False
    assert await _appeals() == []


async def test_a_staff_unban_withdraws_the_pending_appeal(ban_db: str) -> None:
    """A ban lifted outside an appeal decision closes that appeal.

    Leaving it pending would block every later appeal with no reviewer able
    to decide it, because an appeal decision needs an active ban.
    """
    await _seed_ban()
    assert await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "please reconsider", 77)

    revoked, run_id = await db.bans_db.revoke_ban_and_queue_unban(
        _TARGET_ID, _REVIEWER_ID, (-1001,)
    )

    assert revoked == 1
    assert run_id is not None
    rows = await _appeals()
    assert [row["status"] for row in rows] == ["withdrawn"]
    ban = await db.bans_db.get_ban(_BAN_REF)
    assert ban is not None
    assert ban.get("is_active") is False


async def test_the_approval_path_accepts_and_revokes_in_one_transaction(
    ban_db: str,
) -> None:
    """The approval decision cannot leave an accepted appeal on an active ban."""
    await _seed_ban()
    assert await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "please reconsider", 77)

    accepted, run_id = await db.bans_db.approve_appeal_and_queue_unban(
        _BAN_REF, _REVIEWER_ID, "Admin", _REVIEWER_ID, ()
    )

    rows = await _appeals()
    assert accepted is True
    assert run_id is not None
    assert [row["status"] for row in rows] == ["accepted"]
    ban = await db.bans_db.get_ban(_BAN_REF)
    assert ban is not None
    assert ban.get("is_active") is False


async def test_the_card_outbox_sees_a_settled_rejection(ban_db: str) -> None:
    """The outbox must close a rejected card although the ban stays active."""
    await _seed_ban()
    assert await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "please reconsider", 77)
    ban = await db.bans_db.get_ban(_BAN_REF)
    assert ban is not None
    action_id = ban.get("id")
    assert action_id is not None
    await db.notifications_db.enqueue_review_card_edit(action_id, -1001, 77)
    tasks = await db.notifications_db.claim_due_tasks(
        10, retry_after=timedelta(minutes=5)
    )
    task = next(task for task in tasks if int(str(task["action_id"])) == action_id)

    before = await db.notifications_db.load_task_action(int(str(task["id"])))
    assert before is not None
    assert before["status"] == "active"
    assert before["has_pending_appeal"] is True
    assert before["review_message_id"] == "77"

    assert await db.bans_db.reject_appeal(_BAN_REF, _REVIEWER_ID, "Admin") is True

    after = await db.notifications_db.load_task_action(int(str(task["id"])))
    assert after is not None
    assert after["has_pending_appeal"] is False
    assert after["review_message_id"] is None


async def test_an_old_worker_cannot_overwrite_a_requeued_card_edit(
    ban_db: str,
) -> None:
    """A new card edit must survive the previous worker's completion."""
    await _seed_ban()
    ban = await db.bans_db.get_ban(_BAN_REF)
    assert ban is not None
    action_id = int(str(ban.get("id")))
    await db.notifications_db.enqueue_review_card_edit(action_id, -1001, 77)
    tasks = await db.notifications_db.claim_due_tasks(
        10, retry_after=timedelta(minutes=5)
    )
    task = next(task for task in tasks if int(str(task["action_id"])) == action_id)
    claimed_attempts = int(str(task["attempts"]))

    await db.notifications_db.enqueue_review_card_edit(action_id, -1001, 88)
    task_id = int(str(task["id"]))
    await db.notifications_db.complete_task(
        task_id,
        state="sent",
        expected_attempts=claimed_attempts,
    )

    row = await engine_module.fetch_one(
        select(
            moderation_notification_tasks.c.message_id,
            moderation_notification_tasks.c.state,
            moderation_notification_tasks.c.attempts,
        ).where(moderation_notification_tasks.c.id == task_id)
    )
    assert row == {"message_id": 88, "state": "pending", "attempts": 0}


async def test_an_expired_ban_withdraws_its_pending_appeal(ban_db: str) -> None:
    """Automatic expiry must not leave an appeal that no reviewer can decide."""
    await _seed_ban(expires_in=2.0)
    assert await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "please reconsider", 77)
    await asyncio.sleep(2.2)

    expired = await engine_module.db_call(
        lambda: engine_module.fetch_value(select(func.expire_due_moderation_actions()))
    )

    assert expired == 1
    rows = await _appeals()
    assert [row["status"] for row in rows] == ["withdrawn"]
    ban = await db.bans_db.get_ban(_BAN_REF)
    assert ban is not None
    assert ban.get("is_active") is False
    assert ban.get("review_message_id") is None


async def test_an_elapsed_ban_cannot_have_its_appeal_approved(ban_db: str) -> None:
    """An approval needs a ban that is still in force, not only stored active.

    The daily sweep is what moves an elapsed ban to ``expired``. Before it
    runs, the stored status still reads ``active``, so the approval write
    has to apply the deadline itself instead of recording a staff decision
    about a restriction nobody can enforce.
    """
    now = utc_now()
    action_id = await seed_action(
        "ban",
        _TARGET_ID,
        actor_user_id=_REVIEWER_ID,
        external_ref=_BAN_REF,
        created_at=now - timedelta(hours=2),
        # * The submission guard needs the ban alive when the appeal is
        # * written. A one-second window raced the database round trip on a
        # * remote server and refused the appeal before the test could insert
        # * it, so the record is aged deterministically below instead.
        expires_at=now + timedelta(hours=1),
    )
    await engine_module.run(
        moderation_appeals.insert().values(
            action_id=action_id,
            appellant_user_id=_TARGET_ID,
            appeal_text="please reconsider",
            status="pending",
            submitted_at=now,
        )
    )

    async def _elapse(sess: AsyncSession) -> None:
        """Move the stored deadline into the past, as the daily sweep will see it.

        An active row past its deadline is a real state: the sweep has not
        touched it yet. The facts guard exists to keep ``expires_at``
        immutable, so it is switched off only inside this transaction to
        build that state, and it is enabled again when the transaction
        commits.
        """
        await sess.execute(text("ALTER TABLE moderation_actions DISABLE TRIGGER USER"))
        await sess.execute(
            moderation_actions.update()
            .where(moderation_actions.c.id == action_id)
            .values(expires_at=utc_now() - timedelta(seconds=1))
        )
        await sess.execute(text("ALTER TABLE moderation_actions ENABLE TRIGGER USER"))

    await engine_module.run_transaction(_elapse)

    accepted, run_id = await db.bans_db.approve_appeal_and_queue_unban(
        _BAN_REF, _REVIEWER_ID, "Admin", _REVIEWER_ID, (-1001,)
    )

    assert accepted is False
    assert run_id is None
    rows = await _appeals()
    assert [row["status"] for row in rows] == ["pending"]


async def test_the_appeal_count_follows_the_records(ban_db: str) -> None:
    """The appeal count of a user counts the rows that exist."""
    await _seed_ban()

    assert await db.bans_db.user_appeal_count(_TARGET_ID) == 0

    await db.bans_db.submit_appeal(_BAN_REF, _TARGET_ID, "please reconsider", 77)

    assert await db.bans_db.user_appeal_count(_TARGET_ID) == 1
