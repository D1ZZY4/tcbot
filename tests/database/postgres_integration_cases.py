# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""End-to-end exercise of the data layer on a real PostgreSQL server.

The test server is the production backend: the schema is built from the
declared metadata, the community objects are applied from the schema
package, and the migrated helpers read and write through the shared
engine, exactly like the running bot does. The tests skip when no server
is configured, so the committed suite never depends on one.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from tcbot import cfg
from tcbot.database import (
    bans_db,
    erasure_db,
    groups_db,
    users_cache,
    users_roles,
    warns_db,
)
from tcbot.database import engine as engine_module
from tcbot.database.base import (
    chat_members,
    moderation_actions,
    moderation_cases,
    telegram_users,
)
from tcbot.utils.time_and_date import utc_now
from tests.postgres_support import reset_community, seed_action, seed_chats, seed_users

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# * Every test in this module needs a real PostgreSQL server.
pytestmark = [pytest.mark.postgres]


@pytest.fixture
async def postgres(postgres_db: str) -> AsyncIterator[str]:
    """Point the shared engine at the test server with an empty community."""
    await reset_community()
    await seed_users(7, 9, 42)
    await seed_chats(-1001, -1002, cfg.proofs[0])
    yield postgres_db
    await reset_community()


async def test_a_ban_is_written_and_read_back(postgres: str) -> None:
    """A created ban comes back with the fields the moderator entered."""
    created = await bans_db.create_ban(42, "spam", 7, 11, 12)
    ban_id = str(created.get("ban_id"))

    stored = await bans_db.get_ban(ban_id)
    assert stored is not None
    assert stored.get("target_user_id") == 42
    assert stored.get("reason") == "spam"
    assert stored.get("actor_user_id") == 7
    assert stored.get("proof_message_id") == 11
    assert stored.get("log_message_id") == 12
    assert stored.get("is_active") is True

    active = await bans_db.get_active_ban(42)
    assert active is not None
    assert str(active.get("ban_id")) == ban_id
    assert await bans_db.active_ban_count() == 1


async def test_a_timed_ban_stops_being_active_at_its_deadline(postgres: str) -> None:
    """Every active read agrees once a timed ban's deadline passes."""
    await bans_db.create_ban(
        42, "timed", 7, 11, 12, until_date=utc_now() + timedelta(hours=1)
    )
    # * Seed an elapsed ban directly so the check does not depend on a
    # * wall-clock sleep: over a remote pooler a one-second ban is already
    # * expired before the first assertion reaches the server.
    elapsed_at = utc_now() - timedelta(minutes=5)
    await seed_action(
        "ban",
        9,
        actor_user_id=7,
        reason="expired",
        external_ref="expiredtimedban",
        created_at=elapsed_at,
        expires_at=elapsed_at + timedelta(minutes=1),
    )

    assert await bans_db.active_ban_count() == 1
    assert await bans_db.get_active_ban(42) is not None
    assert await bans_db.get_active_ban(9) is None
    assert [
        int(doc.get("target_user_id") or 0)
        for doc in await bans_db.active_bans_page(0, 10)
    ] == [42]
    assert await bans_db.active_bans_for_users([9]) == []
    assert await bans_db.active_ban_user_ids() == [42]

    # * A single-record read agrees with the active queries: the stored
    # * status is still ``active`` until the daily sweep, but the document
    # * must not present an elapsed ban as in force.
    elapsed = await bans_db.get_ban("expiredtimedban")
    assert elapsed is not None
    assert elapsed.get("is_active") is False


async def test_the_database_refuses_a_second_active_ban(postgres: str) -> None:
    """One active ban per user, enforced by the database."""
    await bans_db.create_ban(42, "spam", 7, 11, 12)

    # * The second decision is filed under a case that does not require
    # * evidence, so the proof guard does not reject it first: the unique
    # * index is the constraint under test.
    await engine_module.run(
        pg_insert(moderation_cases).values(
            subject_user_id=42,
            title="Second ban",
            status="open",
            source="manual",
            opened_by_user_id=7,
            requires_evidence=False,
        )
    )
    case = await engine_module.fetch_one(
        moderation_cases.select().where(moderation_cases.c.title == "Second ban")
    )
    assert case is not None

    with pytest.raises(IntegrityError) as excinfo:
        await engine_module.run(
            pg_insert(moderation_actions).values(
                action_type="ban",
                scope_type="community",
                target_user_id=42,
                actor_user_id=7,
                reason="spam",
                status="active",
                case_id=case["id"],
                action_origin="automated",
                external_ref="secondban1",
            )
        )

    assert (
        engine_module.constraint_name(excinfo.value)
        == "uq_moderation_actions_active_ban"
    )


async def test_the_warn_counter_increments(postgres: str) -> None:
    """Every warn raises the counter of the user in that group."""
    first = await warns_db.add_warn(42, "spam", 7, -1001)
    second = await warns_db.add_warn(42, "spam", 7, -1001)

    assert first == 1
    assert second == 2
    assert await warns_db.warn_count(42, -1001) == 2
    stored = await engine_module.fetch_one(
        text("SELECT chat_id, user_id, count FROM warn_counts WHERE chat_id = -1001")
    )
    assert stored is not None
    assert int(stored["count"]) == 2


async def test_the_group_locale_round_trips(postgres: str) -> None:
    """A group locale is stored, read back and cleared again."""
    await groups_db.add_group(-1001, "Test Group", 7)

    assert await groups_db.set_group_locale(-1001, "id-ID") is True
    assert await groups_db.get_group_locale(-1001) == "id-ID"

    assert await groups_db.set_group_locale(-1001, None) is True
    assert await groups_db.get_group_locale(-1001) is None


async def test_an_anonymous_join_request_stores_no_owner(postgres: str) -> None:
    """An anonymous add records a null owner instead of a bad user id."""
    await groups_db.add_pending(-1001, "Test Group", 0, 55)

    pending = await groups_db.get_pending(-1001)
    assert pending is not None
    assert pending.get("owner_id") == 0
    stored = await engine_module.fetch_one(
        text(
            "SELECT owner_user_id FROM join_requests "
            "WHERE chat_id = -1001 AND status = 'pending'"
        )
    )
    assert stored is not None
    assert stored["owner_user_id"] is None


async def test_a_group_connection_creates_the_missing_owner(postgres: str) -> None:
    """A group owner the member cache has never seen can still connect."""
    await groups_db.add_group(-1003, "Group", 77)

    assert await groups_db.is_connected(-1003, fresh=True) is True
    assert await users_cache.get_user(77) is not None


async def test_a_primary_group_can_hold_a_chat_scoped_decision(postgres: str) -> None:
    """The primary group is anchored for decisions but never federation-connected."""
    await groups_db.ensure_primary_group(-1003, "Primary Group")

    await warns_db.add_warn(42, "spam", 7, -1003)

    # * The registry row satisfies the moderation_actions FK, but the main
    # * group is not part of the federation connected set.
    assert await groups_db.is_connected(-1003, fresh=True) is False
    assert await warns_db.warn_count(42, -1003) == 1


async def test_a_profile_write_refreshes_last_seen(postgres: str) -> None:
    """Every profile write advances the last-sighting timestamp."""
    await users_cache.upsert_user(7, "Alice_1", "Alice", "Smith")
    old = datetime(2020, 1, 1, tzinfo=UTC)
    await engine_module.run(
        telegram_users.update()
        .where(telegram_users.c.user_id == 7)
        .values(last_seen_at=old)
    )

    await users_cache.upsert_user(7, None, "Alice")

    stored = await users_cache.get_user(7)
    assert stored is not None
    seen = stored.get("last_seen_at")
    assert isinstance(seen, datetime)
    assert seen > old


async def test_a_membership_harvest_records_the_group(postgres: str) -> None:
    """The membership cache is written for the retention sweep and directory."""
    await users_cache.upsert_user(7, "Alice_1", "Alice", "Smith")

    await users_cache.touch_chat_member(-1001, 7)

    row = await engine_module.fetch_one(
        chat_members.select().where(
            chat_members.c.chat_id == -1001, chat_members.c.user_id == 7
        )
    )
    assert row is not None
    assert row["status"] == "member"
    assert row["last_seen_at"] is not None


async def test_an_erasure_request_is_swept(postgres: str) -> None:
    """The queued erasure anonymises the profile through the SQL function."""
    await users_cache.upsert_user(7, "Alice_1", "Alice", "Smith")

    request_id = await erasure_db.request_erasure(7, "account deletion")
    assert request_id > 0

    await engine_module.db_call(
        lambda: engine_module.run(text("SELECT sweep_pending_user_erasures(25)"))
    )

    row = await engine_module.fetch_one(
        telegram_users.select().where(telegram_users.c.user_id == 7)
    )
    assert row is not None
    assert row["erased_at"] is not None


async def test_an_erasure_request_never_removes_the_current_owner(
    postgres: str,
) -> None:
    """The current Owner cannot be erased; the request stays retained."""
    await users_roles.set_owner(7)
    request_id = await erasure_db.request_erasure(7, "account deletion")
    assert request_id > 0

    await engine_module.db_call(
        lambda: engine_module.run(text("SELECT sweep_pending_user_erasures(25)"))
    )

    row = await engine_module.fetch_one(
        telegram_users.select().where(telegram_users.c.user_id == 7)
    )
    assert row is not None
    assert row["erased_at"] is None
    request = await engine_module.fetch_one(
        text(
            "SELECT status FROM telegram_user_erasures WHERE id = :request_id"
        ).bindparams(request_id=request_id)
    )
    assert request is not None
    assert request["status"] == "retained"


async def test_the_member_cache_name_search_finds_the_user(postgres: str) -> None:
    """A profile written through the cache is found by the prefix search."""
    await users_cache.upsert_user(7, "Alice_1", "Alice", "Smith")

    found = await users_cache.search_by_name("ali")

    assert [doc.get("user_id") for doc in found] == [7]
    assert found[0].get("first_name") == "Alice"
    assert found[0].get("username") == "Alice_1"


async def test_the_member_cache_resolves_an_exact_username(postgres: str) -> None:
    """A username already observed on Telegram resolves without a live lookup."""
    await users_cache.upsert_user(11, "Ghost_1", "Ghost", "Hunter")

    assert await users_cache.get_by_username("@ghost_1") == (11, "Ghost")
    assert await users_cache.get_by_username("GHOST_1") == (11, "Ghost")
    assert await users_cache.get_by_username("nobody") is None
    assert await users_cache.get_by_username("@") is None


async def test_the_migrated_helpers_share_one_transaction_boundary(
    postgres: str,
) -> None:
    """The helpers read what the previous helper wrote, through one engine."""
    await users_cache.upsert_user(9, "Carol", "Carol")
    await warns_db.add_warn(9, "spam", 7, -1002)

    stored = await users_cache.get_user(9)
    counter = await warns_db.warn_count(9, -1002)

    assert stored is not None
    assert stored.get("first_name") == "Carol"
    assert counter == 1


async def test_schema_functions_are_not_executable_by_exposed_roles(
    postgres: str,
) -> None:
    """SECURITY DEFINER helpers refuse PUBLIC and exposed API roles.

    The schema functions run with the owner rights, so an EXECUTE grant to
    PUBLIC (the PostgreSQL default) or to ``anon``/``authenticated`` (the
    hosted-platform default) would let an exposed caller drive erasure,
    promotion, and MTProto-state functions around the application checks.
    The policies reapply revokes both on every schema build.
    """
    public_grants = await engine_module.fetch_all(
        text(
            "SELECT p.proname FROM pg_proc AS p "
            "JOIN pg_namespace AS n ON n.oid = p.pronamespace, "
            "aclexplode(p.proacl) AS a "
            "WHERE n.nspname = current_schema() "
            "AND a.grantee = 0 AND a.privilege_type = 'EXECUTE'"
        )
    )
    assert public_grants == []

    for role in ("anon", "authenticated"):
        exists = await engine_module.fetch_value(
            text("SELECT count(*) FROM pg_roles WHERE rolname = :role").bindparams(
                role=role
            )
        )
        if not exists:
            continue
        granted = await engine_module.fetch_all(
            text(
                "SELECT p.proname FROM pg_proc AS p "
                "JOIN pg_namespace AS n ON n.oid = p.pronamespace "
                "WHERE n.nspname = current_schema() "
                "AND has_function_privilege(:role, p.oid, 'EXECUTE')"
            ).bindparams(role=role)
        )
        assert granted == [], f"{role} can execute schema functions: {granted}"


def test_the_module_is_marked() -> None:
    """The module carries the postgres marker the CI selects on."""
    assert any(mark.name == "postgres" for mark in pytestmark)
