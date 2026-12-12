# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""MTProto bot session: automatic login, fail-fast boot, graceful runtime."""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace
from typing import Any

import pytest
from pyrogram.errors import FloodWait, SessionRevoked

from tcbot import database as db
from tcbot.database import mtproto, mtproto_harvest
from tcbot.modules.helper.extraction import refresh as refresh_mod
from tcbot.modules.helper.extraction.refresh import _fetch_live_identity


def _with_creds(monkeypatch: pytest.MonkeyPatch, api_id: int, api_hash: str) -> None:
    monkeypatch.setattr(mtproto, "_client", None)
    # * Lease globals reset: start() success claims ownership and spawns a
    # * heartbeat task, and handle_auth_failure parks permanently. Without
    # * resets one test's claimed/dead state would leak into the next.
    monkeypatch.setattr(mtproto, "_lease_owner", None)
    monkeypatch.setattr(mtproto, "_heartbeat_task", None)
    monkeypatch.setattr(mtproto, "_auth_dead", False)
    monkeypatch.setattr(
        mtproto,
        "cfg",
        dataclasses.replace(
            mtproto.cfg,
            api_id=api_id,
            api_hash=api_hash,
            # * The token prefix and the fake session id agree, so the identity
            # * check is exercised against a hermetic value, not the real token.
            bot_token="12345:test-token",
        ),
    )


async def _claim_ok(self: object, owner: str, *, ttl_s: float) -> bool:
    return True


async def _release_ok(self: object, owner: str) -> None:
    return None


async def _refresh_ok(self: object, owner: str, *, ttl_s: float) -> bool:
    return True


async def _clear_ok(self: object) -> None:
    return None


def _stub_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the owner lease so start()/stop() never touch the database."""
    monkeypatch.setattr(
        "tcbot.database.mtproto_store.PostgresStorage.claim_owner", _claim_ok
    )
    monkeypatch.setattr(
        "tcbot.database.mtproto_store.PostgresStorage.release_owner", _release_ok
    )
    monkeypatch.setattr(
        "tcbot.database.mtproto_store.PostgresStorage.refresh_owner", _refresh_ok
    )
    monkeypatch.setattr(
        "tcbot.database.mtproto_store.PostgresStorage.clear_session_for_relogin",
        _clear_ok,
    )


def test_client_raises_without_creds(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_creds(monkeypatch, 0, "")

    assert mtproto.cfg.mtproto_enabled is False
    with pytest.raises(RuntimeError, match="API_ID/API_HASH"):
        mtproto.client()


def test_client_builds_singleton_without_connecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _with_creds(monkeypatch, 12345, "hash")

    first = mtproto.client()

    assert first is not None
    assert mtproto.client() is first


def test_start_raises_when_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_creds(monkeypatch, 0, "")

    with pytest.raises(RuntimeError, match="API_ID/API_HASH"):
        asyncio.run(mtproto.start())


def test_start_connects_bot_session(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_creds(monkeypatch, 12345, "hash")
    _stub_lease(monkeypatch)
    fake = _FakeClient(connected=False)
    monkeypatch.setattr(mtproto, "_client", fake)

    assert asyncio.run(mtproto.start()) is True
    assert fake.start_called is True


def test_start_refuses_a_non_bot_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stored user session must never run under the bot credentials."""
    _with_creds(monkeypatch, 12345, "hash")
    _stub_lease(monkeypatch)
    fake = _FakeClient(connected=False)
    fake.me.is_bot = False
    monkeypatch.setattr(mtproto, "_client", fake)

    with pytest.raises(RuntimeError, match="not a bot identity"):
        asyncio.run(mtproto.start())
    assert fake.stopped is True
    assert mtproto._lease_owner is None


def test_start_refuses_a_session_for_another_bot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reused namespace must not silently impersonate another bot."""
    _with_creds(monkeypatch, 12345, "hash")
    _stub_lease(monkeypatch)
    fake = _FakeClient(connected=False)
    fake.me.id = 999
    monkeypatch.setattr(mtproto, "_client", fake)

    with pytest.raises(RuntimeError, match="belongs to bot 999"):
        asyncio.run(mtproto.start())
    assert fake.stopped is True
    assert mtproto._lease_owner is None


def test_a_failed_start_keeps_the_lease_when_the_client_stays_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A peer must not reuse the auth key of a client that never stopped."""
    _with_creds(monkeypatch, 12345, "hash")
    _stub_lease(monkeypatch)
    fake = _FakeClient(connected=False)

    async def _stuck_start() -> None:
        fake.is_connected = True
        raise TimeoutError("timed out")

    async def _stuck_stop() -> None:
        return

    fake.start = _stuck_start  # type: ignore[method-assign]
    fake.stop = _stuck_stop  # type: ignore[method-assign]
    monkeypatch.setattr(mtproto, "_client", fake)

    with pytest.raises(RuntimeError, match="timed out"):
        asyncio.run(mtproto.start())
    assert fake.is_connected is True
    assert mtproto._lease_owner is not None


def test_start_fatal_when_bot_session_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _with_creds(monkeypatch, 12345, "hash")
    _stub_lease(monkeypatch)
    monkeypatch.setattr(
        mtproto, "_client", _FakeClient(connected=False, error=RuntimeError("down"))
    )

    with pytest.raises(RuntimeError, match="bot session failed"):
        asyncio.run(mtproto.start())


def test_start_recovers_from_a_revoked_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revoked session is rebuilt once from the bot token under the lease."""
    _with_creds(monkeypatch, 12345, "hash")
    _stub_lease(monkeypatch)
    cleared: list[int] = []

    async def _clear(self: object) -> None:
        cleared.append(1)

    monkeypatch.setattr(
        "tcbot.database.mtproto_store.PostgresStorage.clear_session_for_relogin",
        _clear,
    )
    fake = _FakeClient(connected=False, start_errors=[SessionRevoked()])
    monkeypatch.setattr(mtproto, "_client", fake)

    assert asyncio.run(mtproto.start()) is True
    assert fake.is_connected is True
    assert cleared == [1]
    assert mtproto.is_auth_dead() is False


def test_start_fails_closed_when_session_recovery_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bad credentials must still fail boot after one recovery attempt."""
    _with_creds(monkeypatch, 12345, "hash")
    _stub_lease(monkeypatch)
    fake = _FakeClient(
        connected=False, start_errors=[SessionRevoked(), RuntimeError("bad token")]
    )
    monkeypatch.setattr(mtproto, "_client", fake)

    with pytest.raises(RuntimeError, match="recovery failed"):
        asyncio.run(mtproto.start())
    assert mtproto.is_auth_dead() is True


def test_resolve_parks_the_client_on_a_revoked_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lookup that reports a revoked session parks MTProto once."""
    _with_creds(monkeypatch, 12345, "hash")
    fake = _FakeClient(error=SessionRevoked())
    monkeypatch.setattr(mtproto, "_client", fake)

    assert asyncio.run(mtproto.resolve_user(42)) is None
    assert mtproto.is_auth_dead() is True
    assert fake.stopped is True
    assert mtproto._client is None


class _FakeMTUser:
    def __init__(
        self,
        fname: str = "Ghost",
        uname: str | None = "ghost",
        lname: str | None = None,
    ) -> None:
        self.first_name = fname
        self.username = uname
        self.last_name = lname


class _FloodWait(FloodWait):
    """Telegram FloodWait double with a five-second wait."""

    def __init__(self) -> None:
        super().__init__(5)


class _FakeClient:
    """Kurigram client double: never touches the network."""

    def __init__(
        self,
        *,
        connected: bool = True,
        error: Any = None,
        start_errors: list[BaseException] | None = None,
    ) -> None:
        self.is_connected = connected
        self._error = error
        self._start_errors = start_errors
        self._user: Any = _FakeMTUser()
        self._resolved: Any = None
        self.me = SimpleNamespace(id=12345, is_bot=True, username=None)
        self.start_called = False
        self.stopped = False

    async def start(self) -> None:
        self.start_called = True
        if self._start_errors is not None:
            if self._start_errors:
                raise self._start_errors.pop(0)
        elif self._error is not None:
            raise self._error
        self.is_connected = True

    async def stop(self) -> None:
        self.stopped = True
        self.is_connected = False

    async def get_users(self, _user_id: int) -> Any:
        if self._error is not None:
            raise self._error
        return self._user

    async def invoke(self, _query: Any) -> Any:
        if self._error is not None:
            raise self._error
        return self._resolved


def test_stop_clears_client(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeClient()
    monkeypatch.setattr(mtproto, "_client", fake)

    asyncio.run(mtproto.stop())

    assert fake.stopped is True
    assert mtproto._client is None


async def test_stop_releases_lease_when_cancelled_during_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second cancellation cannot skip disconnect or release the lease.

    Shutdown joins stop() with return_exceptions=True, so a cancel landing on
    the heartbeat wait used to bypass the CRITICAL teardown entirely and let
    a rolling-restart peer reuse the still-connected auth key.
    """
    fake = _FakeClient()
    monkeypatch.setattr(mtproto, "_client", fake)
    monkeypatch.setattr(mtproto, "_lease_owner", "owner-1")
    monkeypatch.setattr(
        "tcbot.database.mtproto_store.PostgresStorage.refresh_owner", _refresh_ok
    )
    released: list[str] = []
    ordered: list[bool] = []

    async def _release(_storage: Any, owner: str) -> None:
        # * The client must already be disconnected when the lease is freed.
        ordered.append(fake.stopped)
        released.append(owner)

    monkeypatch.setattr(mtproto, "_release_lease_quietly", _release)

    cancelled = asyncio.Event()

    async def _heartbeat() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # * Hold the gather open so the outer cancellation lands inside it.
            cancelled.set()
            await asyncio.sleep(3600)

    task = asyncio.create_task(_heartbeat())
    await asyncio.sleep(0)
    monkeypatch.setattr(mtproto, "_heartbeat_task", task)

    stopper = asyncio.create_task(mtproto.stop())
    await asyncio.wait_for(cancelled.wait(), timeout=1)
    stopper.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopper

    assert fake.stopped is True
    assert mtproto._client is None
    assert released == ["owner-1"]
    assert ordered == [True]
    assert mtproto._lease_owner is None


def test_resolve_none_when_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_creds(monkeypatch, 0, "")

    assert asyncio.run(mtproto.resolve_user(42)) is None


def test_resolve_maps_triple(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_creds(monkeypatch, 12345, "hash")
    monkeypatch.setattr(mtproto, "_client", _FakeClient())

    assert asyncio.run(mtproto.resolve_user(42)) == ("Ghost", "ghost", None)


def test_resolve_none_on_unknown_peer(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_creds(monkeypatch, 12345, "hash")
    monkeypatch.setattr(
        mtproto, "_client", _FakeClient(error=RuntimeError("peer invalid"))
    )

    assert asyncio.run(mtproto.resolve_user(42)) is None


def test_resolve_none_on_flood_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_creds(monkeypatch, 12345, "hash")
    monkeypatch.setattr(mtproto, "_client", _FakeClient(error=_FloodWait()))

    assert asyncio.run(mtproto.resolve_user(42)) is None


def test_resolve_none_when_disconnected(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_creds(monkeypatch, 12345, "hash")
    monkeypatch.setattr(mtproto, "_client", _FakeClient(connected=False))

    assert asyncio.run(mtproto.resolve_user(42)) is None


def test_resolve_propagates_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_creds(monkeypatch, 12345, "hash")
    monkeypatch.setattr(mtproto, "_client", _FakeClient(error=asyncio.CancelledError()))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(mtproto.resolve_user(42))


class _BlindBot:
    """Bot double whose Bot API lookups always fail."""

    async def get_chat(self, _ident: object) -> object:
        raise RuntimeError("unknown peer")


def test_fetch_live_identity_prefers_mtproto_over_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _hit(user_id: int) -> tuple[str, str | None, str | None]:
        return ("Ghost", "ghost", None)

    async def _must_not_run() -> object:
        raise AssertionError("group sweep must be skipped on MTProto hit")

    monkeypatch.setattr(db.mtproto, "resolve_user", _hit)
    monkeypatch.setattr(db.groups_db, "active_groups", _must_not_run)

    assert asyncio.run(
        _fetch_live_identity(_BlindBot(), 42)  # type: ignore[arg-type]
    ) == (
        "Ghost",
        "ghost",
        None,
    )


def test_concurrent_sweeps_share_one_probe_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Twenty sweeps must not exceed the process-wide probe bound.

    Peak concurrency is measured on the fake bot itself, synchronized on
    events rather than sleeps: the probes block until the test observes
    the gate full, then releases them all.
    """
    release = asyncio.Event()
    state = {"active": 0, "peak": 0}

    class _MeteredBot:
        async def get_users(self, _target_id: int) -> object:
            raise RuntimeError("no bot-api user")

        async def get_chat_member(self, _chat_id: int, _target_id: int) -> object:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            try:
                await release.wait()
            finally:
                state["active"] -= 1
            user = SimpleNamespace(
                first_name="Target", username="t", last_name=None, is_bot=False
            )
            return SimpleNamespace(user=user)

    async def _no_mtproto(_user_id: int) -> None:
        return None

    async def _groups() -> list[dict[str, object]]:
        return [{"chat_id": -1000 - index} for index in range(30)]

    monkeypatch.setattr(db.mtproto, "resolve_user", _no_mtproto)
    monkeypatch.setattr(db.groups_db, "active_groups", _groups)

    async def _scenario() -> list[object]:
        async def _run_all() -> list[object]:
            return await asyncio.gather(
                *(
                    _fetch_live_identity(_MeteredBot(), 1000 + index)  # type: ignore[arg-type]
                    for index in range(20)
                )
            )

        task = asyncio.create_task(_run_all())
        for _ in range(1000):
            if state["active"] >= refresh_mod._RESOLVE_SWEEP_CONCURRENCY:
                break
            await asyncio.sleep(0)
        release.set()
        return await asyncio.wait_for(task, timeout=10)

    results = asyncio.run(_scenario())

    assert state["peak"] == refresh_mod._RESOLVE_SWEEP_CONCURRENCY
    assert results == [("Target", "t", None)] * 20


class _FakeMember:
    def __init__(
        self,
        uid: int,
        fname: str | None,
        uname: str | None = None,
        *,
        bot: bool = False,
    ) -> None:
        self.user = SimpleNamespace(
            id=uid, first_name=fname, username=uname, last_name=None, is_bot=bot
        )


class _HarvestClient(_FakeClient):
    def __init__(
        self, members: list[_FakeMember], error: BaseException | None = None
    ) -> None:
        super().__init__()
        self._members = members
        self._harvest_error = error

    async def get_chat_members(self, _chat_id: int, limit: int = 0):  # type: ignore[no-untyped-def]
        for member in self._members[: limit or len(self._members)]:
            yield member
        if self._harvest_error is not None:
            raise self._harvest_error


def test_harvest_group_members_caches_humans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harvested: list[tuple[int, str | None, str, str | None]] = []

    async def _harvest(
        uid: int,
        uname: str | None,
        fname: str,
        lname: str | None = None,
        *,
        background: bool = False,
    ) -> bool:
        assert background is True
        harvested.append((uid, uname, fname, lname))
        return True

    members = [
        _FakeMember(1, "A", "a"),
        _FakeMember(2, None),
        _FakeMember(3, "C"),
        _FakeMember(4, "B", bot=True),
    ]
    monkeypatch.setattr(mtproto, "_client", _HarvestClient(members))
    monkeypatch.setattr("tcbot.database.users_cache.harvest_user_identity", _harvest)

    assert asyncio.run(mtproto_harvest.harvest_group_members(-1001, limit=10)) == 2
    assert harvested == [(1, "a", "A", None), (3, None, "C", None)]


def test_harvest_group_members_stops_early_on_flood(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harvested: list[int] = []

    async def _harvest(
        uid: int,
        uname: str | None,
        fname: str,
        lname: str | None = None,
        *,
        background: bool = False,
    ) -> bool:
        assert background is True
        harvested.append(uid)
        return True

    monkeypatch.setattr(
        mtproto, "_client", _HarvestClient([_FakeMember(1, "A")], error=_FloodWait())
    )
    monkeypatch.setattr("tcbot.database.users_cache.harvest_user_identity", _harvest)

    assert asyncio.run(mtproto_harvest.harvest_group_members(-1001)) == 1
    assert harvested == [1]


def test_harvest_resumes_at_the_stored_offset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slice after the stored cursor skips the members already covered."""
    harvested: list[int] = []
    saved: list[tuple[int, bool]] = []

    async def _harvest(
        uid: int,
        uname: str | None,
        fname: str,
        lname: str | None = None,
        *,
        background: bool = False,
    ) -> bool:
        assert background is True
        harvested.append(uid)
        return True

    async def _load(chat_id: int) -> int:
        return 1

    async def _save(chat_id: int, offset: int, *, complete: bool) -> None:
        saved.append((offset, complete))

    members = [_FakeMember(i, f"M{i}") for i in range(1, 5)]
    monkeypatch.setattr(mtproto, "_client", _HarvestClient(members))
    monkeypatch.setattr("tcbot.database.users_cache.harvest_user_identity", _harvest)
    monkeypatch.setattr(mtproto_harvest, "_load_harvest_offset", _load)
    monkeypatch.setattr(mtproto_harvest, "_save_harvest_state", _save)

    result = asyncio.run(mtproto_harvest.harvest_group_members_result(-1001, limit=2))

    assert harvested == [2, 3]
    assert result.harvested == 2
    assert result.scanned == 2
    assert result.complete is False
    assert result.next_offset == 3
    assert saved == [(3, False)]


def _resolved_peer(*users: Any) -> Any:
    return SimpleNamespace(users=list(users))


def test_resolve_username_maps_triple(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeClient()
    fake._resolved = _resolved_peer(
        SimpleNamespace(id=42, first_name="Ghost", username="ghost")
    )
    monkeypatch.setattr(mtproto, "_client", fake)

    assert asyncio.run(mtproto.resolve_username("@ghost")) == (42, "Ghost", "ghost")


def test_resolve_username_none_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mtproto, "_client", _FakeClient(error=RuntimeError("taken")))

    assert asyncio.run(mtproto.resolve_username("ghost")) is None


def test_resolve_username_none_when_disconnected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mtproto, "_client", _FakeClient(connected=False))

    assert asyncio.run(mtproto.resolve_username("ghost")) is None


def test_is_bot_user_maps_the_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeClient()
    fake._user = SimpleNamespace(first_name="Ghost", is_bot=True)
    monkeypatch.setattr(mtproto, "_client", fake)

    assert asyncio.run(mtproto.is_bot_user(42)) is True


def test_is_bot_user_returns_none_for_a_group_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chat peer has no ``is_bot`` flag; it must not read as a human."""
    fake = _FakeClient()
    fake._user = SimpleNamespace(id=-1001, title="Group")
    monkeypatch.setattr(mtproto, "_client", fake)

    assert asyncio.run(mtproto.is_bot_user(-1001)) is None


def test_is_bot_user_returns_none_for_a_nameless_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeClient()
    fake._user = SimpleNamespace(first_name="", is_bot=False)
    monkeypatch.setattr(mtproto, "_client", fake)

    assert asyncio.run(mtproto.is_bot_user(42)) is None


def test_start_claims_the_lease_for_an_already_connected_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connected client without this process's lease must claim it once."""
    _with_creds(monkeypatch, 12345, "hash")
    _stub_lease(monkeypatch)
    fake = _FakeClient(connected=True)
    monkeypatch.setattr(mtproto, "_client", fake)

    async def _scenario() -> tuple[bool, bool, Any]:
        assert await mtproto.start() is True
        owner = mtproto._lease_owner
        heartbeat = mtproto._heartbeat_task
        assert await mtproto.start() is True
        assert mtproto._heartbeat_task is heartbeat
        if heartbeat is not None:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
        return owner is not None, heartbeat is not None, heartbeat

    owned, had_heartbeat, heartbeat = asyncio.run(_scenario())

    assert owned is True
    assert had_heartbeat is True
    assert heartbeat is not None and heartbeat.done()


def test_start_refuses_an_already_connected_client_without_the_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A peer holding the lease refuses a second connected start."""
    _with_creds(monkeypatch, 12345, "hash")

    async def _claim_denied(self: object, owner: str, *, ttl_s: float) -> bool:
        return False

    monkeypatch.setattr(
        "tcbot.database.mtproto_store.PostgresStorage.claim_owner", _claim_denied
    )
    monkeypatch.setattr(mtproto, "_client", _FakeClient(connected=True))

    assert asyncio.run(mtproto.start()) is False
    assert mtproto._lease_owner is None
    assert mtproto._heartbeat_task is None


def test_an_unexpected_heartbeat_failure_requests_fatal_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A heartbeat dying outside its handled refresh paths fences the client."""
    _with_creds(monkeypatch, 12345, "hash")
    monkeypatch.setattr(mtproto, "_fatal_event", None)
    monkeypatch.setattr(mtproto, "_fatal_reason", None)
    monkeypatch.setattr(mtproto, "_stopping", False)

    async def _scenario() -> str:
        async def _dies() -> None:
            raise RuntimeError("heartbeat exploded")

        task = asyncio.get_running_loop().create_task(_dies())
        monkeypatch.setattr(mtproto, "_heartbeat_task", task)
        task.add_done_callback(mtproto._heartbeat_done)
        await asyncio.gather(task, return_exceptions=True)
        return await asyncio.wait_for(mtproto.wait_for_fatal_shutdown(), timeout=1)

    reason = asyncio.run(_scenario())

    assert "heartbeat failed" in reason


def test_a_heartbeat_failure_during_stop_is_not_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cleanup-time heartbeat failure stays local to the teardown."""
    _with_creds(monkeypatch, 12345, "hash")
    monkeypatch.setattr(mtproto, "_fatal_event", None)
    monkeypatch.setattr(mtproto, "_fatal_reason", None)
    monkeypatch.setattr(mtproto, "_stopping", True)

    async def _scenario() -> None:
        async def _dies() -> None:
            raise RuntimeError("heartbeat exploded")

        task = asyncio.get_running_loop().create_task(_dies())
        monkeypatch.setattr(mtproto, "_heartbeat_task", task)
        task.add_done_callback(mtproto._heartbeat_done)
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)

    asyncio.run(_scenario())

    assert mtproto._fatal_event is None
