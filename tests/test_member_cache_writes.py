# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Member-cache write amplification: an unchanged profile must not be rewritten."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy.exc import IntegrityError

from tcbot import database as db
from tcbot.database import users_cache
from tcbot.database.cache import CACHE_MISS, user_mention_cache
from tests.postgres_support import reset_community

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@pytest.fixture
async def member_db(postgres_db: str) -> AsyncIterator[str]:
    """Start from an empty user table and a cold mention cache."""
    await reset_community()
    user_mention_cache.clear()
    yield postgres_db
    await reset_community()
    user_mention_cache.clear()


def _count_writes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count the profile writes the helper performs."""
    writes: list[int] = []
    real_run = users_cache.run

    async def _run(stmt: Any) -> int:
        writes.append(1)
        return await real_run(stmt)

    monkeypatch.setattr(users_cache, "run", _run)
    return writes


async def test_repeated_messages_write_once(
    member_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A member who keeps chatting under one name must not be rewritten.

    The member-cache handler runs for every update. Without the mention
    cache being populated on write, every message would cost one database
    write and one queued Redis delete for a profile that never changed.
    """
    writes = _count_writes(monkeypatch)

    results = [
        await db.users_cache.harvest_user_identity(7, "alice", "Alice", "Smith")
        for _ in range(20)
    ]

    assert results[0] is True
    assert not any(results[1:]), "an unchanged profile must not be rewritten"
    assert len(writes) == 1


async def test_a_numeric_first_name_is_not_rewritten_per_message(
    member_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A placeholder-shaped name must not cost one write per message."""
    writes = _count_writes(monkeypatch)

    results = [
        await db.users_cache.harvest_user_identity(7, None, "12345", None)
        for _ in range(20)
    ]

    assert results[0] is True
    assert not any(results[1:])
    assert len(writes) == 1


async def test_a_changed_name_is_written_again(
    member_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real identity change still reaches the database."""
    writes = _count_writes(monkeypatch)

    await db.users_cache.harvest_user_identity(7, "alice", "Alice", "Smith")
    await db.users_cache.harvest_user_identity(7, "alice", "Alicia", "Smith")

    assert len(writes) == 2
    stored = await db.users_cache.get_user(7)
    assert stored is not None
    assert stored.get("first_name") == "Alicia"


async def test_a_partial_write_invalidates_rather_than_lying(
    member_db: str,
) -> None:
    """A write that preserves the stored username must not cache a guess.

    The moderator paths pass ``username=None`` to mean "keep the stored
    value". Caching the incoming triple would claim a username the database
    never received.
    """
    await db.users_cache.upsert_user(7, None, "Alice")

    assert user_mention_cache.get(7) is CACHE_MISS


def test_an_erased_profile_write_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A harvest that tries to repopulate an erased row must not crash the update."""
    invalidated: list[int] = []

    async def _deny(_op: Any, **_kwargs: Any) -> Any:
        orig = SimpleNamespace(
            diag=SimpleNamespace(constraint_name="ck_telegram_users_erased_identity")
        )
        raise IntegrityError("insert", {}, orig)

    class _Cache:
        def invalidate(self, key: int) -> None:
            invalidated.append(key)

    monkeypatch.setattr(users_cache, "db_call", _deny)
    monkeypatch.setattr(users_cache, "user_mention_cache", _Cache())

    asyncio.run(users_cache.upsert_user(7, "alice", "Alice"))

    assert invalidated == [7]


def test_other_integrity_errors_still_propagate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the erasure guard is swallowed; a real write error must surface."""

    async def _deny(_op: Any, **_kwargs: Any) -> Any:
        orig = SimpleNamespace(diag=SimpleNamespace(constraint_name="other_constraint"))
        raise IntegrityError("insert", {}, orig)

    monkeypatch.setattr(users_cache, "db_call", _deny)

    with pytest.raises(IntegrityError):
        asyncio.run(users_cache.upsert_user(7, "alice", "Alice"))


def test_a_resolved_identity_stays_process_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live resolve must not publish a failure sentinel to Redis.

    A resolve that failed for a transient reason also resolves to no
    identity. Sharing that sentinel through L2 would show the numeric
    fallback for every process until the Redis TTL, so the helper only
    fills its own in-memory layer.
    """
    local: list[tuple[int, Any]] = []
    shared: list[tuple[int, Any]] = []

    class _Cache:
        def put(self, key: int, value: Any) -> None:
            shared.append((key, value))

        def put_local(self, key: int, value: Any) -> None:
            local.append((key, value))

    monkeypatch.setattr(users_cache, "user_mention_cache", _Cache())

    users_cache.remember_identity(7, None, None, None)
    users_cache.remember_identity(8, "Alice", "alice", "Smith")

    assert shared == []
    assert local == [
        (7, [None, None, None]),
        (8, ["Alice", "alice", "Smith"]),
    ]


def test_a_placeholder_name_is_never_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A target resolved by numeric ID must not store the ID as the nickname."""
    calls: list[tuple[str, object]] = []

    async def _db(op: Any) -> int:
        calls.append(("sql", op))
        return 1

    class _Cache:
        def invalidate(self, key: int) -> None:
            calls.append(("invalidate", key))

        def put(self, key: int, value: Any) -> None:
            calls.append(("put", value))

    monkeypatch.setattr(users_cache, "db_call", _db)
    monkeypatch.setattr(users_cache, "user_mention_cache", _Cache())

    written = asyncio.run(users_cache.upsert_user(8847027087, None, "8847027087"))

    assert written is False
    assert calls == [("invalidate", 8847027087)]


def test_a_real_name_still_reaches_the_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The placeholder guard must not block a live identity write."""
    calls: list[str] = []

    async def _db(_op: Any) -> int:
        calls.append("sql")
        return 1

    class _Cache:
        def invalidate(self, _key: int) -> None:
            calls.append("invalidate")

        def put(self, _key: int, _value: Any) -> None:
            calls.append("put")

    monkeypatch.setattr(users_cache, "db_call", _db)
    monkeypatch.setattr(users_cache, "user_mention_cache", _Cache())

    written = asyncio.run(users_cache.upsert_user(7, "alice", "Alice"))

    assert written is True
    assert calls[0] == "sql"


def test_a_stored_placeholder_reads_as_an_empty_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reader must never launder the stored ID into a display name."""

    async def _db(_op: Any) -> dict[str, object]:
        return {"first_name": "8847027087", "username": None, "last_name": None}

    monkeypatch.setattr(users_cache, "db_call", _db)

    assert asyncio.run(users_cache._fetch_mention_triple(8847027087))[0] == ""


def test_a_stored_real_name_reads_verbatim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A genuine nickname is returned unchanged to every caller."""

    async def _db(_op: Any) -> dict[str, object]:
        return {"first_name": "Alice", "username": "alice", "last_name": "Smith"}

    monkeypatch.setattr(users_cache, "db_call", _db)

    assert asyncio.run(users_cache._fetch_mention_triple(7))[0] == "Alice"
