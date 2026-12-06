# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Deleted-account sweep: bounded batch, resumable cursor, and provenance."""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import Any

import pytest

from tcbot.database import erasure_db, identity_sweep, mtproto, users_roles


@contextlib.asynccontextmanager
async def _no_session() -> Any:
    """Stand-in for engine.session(); the sweep helpers are stubbed."""
    yield None


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    *,
    batch: list[int],
    next_cursor: int,
    deleted: set[int] | None = None,
    owner: int | None = 501,
    lookup_error: Exception | None = None,
    fail_ids: set[int] | None = None,
) -> tuple[list[tuple[int, str, str]], list[int]]:
    """Wire the sweep with stubs and return the erasure calls and cursor writes."""
    requests: list[tuple[int, str, str]] = []
    written: list[int] = []

    async def _read(_sess: Any) -> int:
        return 500

    async def _next(_sess: Any, _cursor: int) -> tuple[list[int], int]:
        return batch, next_cursor

    async def _write(_sess: Any, cursor: int) -> None:
        written.append(cursor)

    async def _deleted(ids: list[int]) -> set[int]:
        _ = ids
        if lookup_error is not None:
            raise lookup_error
        return deleted or set()

    async def _owner(*, fresh: bool = False) -> int | None:
        _ = fresh
        return owner

    async def _request(user_id: int, reason: str, *, source: str = "operator") -> int:
        if fail_ids and user_id in fail_ids:
            raise RuntimeError("erasure queue unavailable")
        requests.append((user_id, reason, source))
        return len(requests)

    class _Conn:
        async def execute(self, _stmt: Any, _params: Any = None) -> Any:
            return SimpleNamespace(scalar=lambda: True)

    @contextlib.asynccontextmanager
    async def _read_connection() -> Any:
        yield _Conn()

    monkeypatch.setattr(identity_sweep.engine, "session", _no_session)
    monkeypatch.setattr(identity_sweep.engine, "read_connection", _read_connection)
    monkeypatch.setattr(identity_sweep, "_read_cursor", _read)
    monkeypatch.setattr(identity_sweep, "_next_batch", _next)
    monkeypatch.setattr(identity_sweep, "_write_cursor", _write)
    monkeypatch.setattr(mtproto, "deleted_user_ids", _deleted)
    monkeypatch.setattr(users_roles, "get_owner_id", _owner)
    monkeypatch.setattr(erasure_db, "request_erasure", _request)
    return requests, written


def test_deleted_accounts_are_queued_with_sweep_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only accounts Telegram reports deleted are queued, and as a sweep."""
    requests, written = _wire(
        monkeypatch, batch=[501, 502, 503], next_cursor=503, deleted={502, 503}
    )

    assert asyncio.run(identity_sweep.recheck_deleted_accounts()) == 2

    assert [user_id for user_id, _reason, _source in requests] == [502, 503]
    assert all(source == "sweep" for _uid, _reason, source in requests)
    assert written == [503]


def test_the_owner_is_never_queued(monkeypatch: pytest.MonkeyPatch) -> None:
    """The current Owner cannot be erased, so the sweep never asks for it."""
    checked: list[list[int]] = []

    requests, _written = _wire(
        monkeypatch, batch=[501, 502], next_cursor=502, deleted={501}
    )

    async def _record(ids: list[int]) -> set[int]:
        checked.append(list(ids))
        return {uid for uid in ids if uid == 501}

    monkeypatch.setattr(mtproto, "deleted_user_ids", _record)

    assert asyncio.run(identity_sweep.recheck_deleted_accounts()) == 0
    assert requests == []
    assert checked == [[502]]


def test_a_lookup_failure_keeps_the_cursor_for_a_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unknown answer must not be treated as a live account."""
    _requests, written = _wire(
        monkeypatch,
        batch=[502],
        next_cursor=502,
        lookup_error=RuntimeError("mtproto parked"),
    )

    assert asyncio.run(identity_sweep.recheck_deleted_accounts()) == 0
    assert written == []


def test_a_failed_erasure_request_keeps_the_cursor_for_a_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deleted account whose erasure could not be queued is rechecked."""
    requests, written = _wire(
        monkeypatch,
        batch=[502, 503],
        next_cursor=503,
        deleted={502, 503},
        fail_ids={503},
    )

    assert asyncio.run(identity_sweep.recheck_deleted_accounts()) == 1

    assert [user_id for user_id, _reason, _source in requests] == [502]
    assert written == []


def test_a_live_batch_only_advances_the_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests, written = _wire(monkeypatch, batch=[502], next_cursor=502, deleted=set())

    assert asyncio.run(identity_sweep.recheck_deleted_accounts()) == 0
    assert requests == []
    assert written == [502]


class _Result:
    def __init__(self, rows: list[int]) -> None:
        self._rows = rows

    def scalars(self) -> Any:
        return iter(self._rows)


class _BatchSession:
    def __init__(self, rows: list[int]) -> None:
        self._rows = rows

    async def execute(self, _stmt: Any) -> _Result:
        return _Result(self._rows)


def test_the_batch_wraps_at_the_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A short batch is the tail: the next run restarts from the first id."""
    monkeypatch.setattr(identity_sweep, "SWEEP_BATCH", 3)

    ids, cursor = asyncio.run(
        identity_sweep._next_batch(_BatchSession([1, 2]), 0)  # type: ignore[arg-type]
    )
    assert (ids, cursor) == ([1, 2], 0)

    ids, cursor = asyncio.run(
        identity_sweep._next_batch(_BatchSession([1, 2, 3]), 0)  # type: ignore[arg-type]
    )
    assert (ids, cursor) == ([1, 2, 3], 3)


def test_deleted_user_ids_reads_the_deleted_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Client:
        is_connected = True

        async def get_users(self, ids: list[int]) -> list[Any]:
            return [SimpleNamespace(id=uid, is_deleted=uid == 2) for uid in ids]

    monkeypatch.setattr(mtproto, "_client", _Client())
    monkeypatch.setattr(mtproto, "_auth_dead", False)

    assert asyncio.run(mtproto.deleted_user_ids([1, 2, 3])) == {2}


def test_deleted_user_ids_refuses_a_disconnected_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mtproto, "_client", None)
    monkeypatch.setattr(mtproto, "_auth_dead", False)

    with pytest.raises(RuntimeError, match="not connected"):
        asyncio.run(mtproto.deleted_user_ids([1]))
