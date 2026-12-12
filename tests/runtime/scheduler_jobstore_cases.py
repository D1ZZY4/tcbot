# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Scheduler job-store wiring: persistence, idempotent schedules, and fail-fast startup."""

from __future__ import annotations

import asyncio
import dataclasses
import pickle
from types import SimpleNamespace
from typing import Any, cast

import pytest
from apscheduler.job import Job
from apscheduler.jobstores.base import BaseJobStore, JobLookupError
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import (
    Column,
    LargeBinary,
    MetaData,
    Table,
    Text,
    create_engine,
    select,
)

from tcbot.database import scheduler as sched_mod
from tcbot.database.scheduler import catalog, jobstore
from tcbot.database.scheduler import jobs as sched_jobs

# * The URL is never dialled: the job store is replaced by a double.
_TEST_URL: str = "postgresql://tcbot@127.0.0.1:1/tcbot_placeholder"


class _FakeJobStore(BaseJobStore):
    """In-memory stand-in for the PostgreSQL job store."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__()
        self.kwargs = kwargs
        self.jobs: dict[str, Any] = {}
        self.started = False
        self.removed: list[str] = []

    def start(self, scheduler: Any, alias: str) -> None:
        super().start(scheduler, alias)
        self.started = True

    def lookup_job(self, job_id: str) -> Any:
        return self.jobs.get(job_id)

    def get_due_jobs(self, now: Any) -> list[Any]:  # type: ignore[override]
        return []

    def get_next_run_time(self) -> None:
        return None

    def get_all_jobs(self) -> list[Any]:  # type: ignore[override]
        return list(self.jobs.values())

    def add_job(self, job: Any) -> None:
        self.jobs[job.id] = job

    def update_job(self, job: Any) -> None:
        self.jobs[job.id] = job

    def remove_job(self, job_id: str) -> None:
        if job_id not in self.jobs:
            raise JobLookupError(job_id)
        del self.jobs[job_id]
        self.removed.append(job_id)

    def remove_all_jobs(self) -> None:
        self.jobs.clear()

    def shutdown(self) -> None:
        return None


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _FakeJobStore:
    """Install a job-store double that survives every scheduler boot."""
    created = _FakeJobStore()
    monkeypatch.setattr(sched_mod, "_build_job_store", lambda _url: created)
    return created


@pytest.fixture(autouse=True)
def _reset_scheduler() -> None:
    """Reset module state between tests so no live task crosses asyncio loops."""
    if sched_mod._sched_task is None:
        return
    asyncio.run(sched_mod.stop())


def _persisted_job_state(job_id: str, func_ref: str) -> bytes:
    """Return the pickle APScheduler 3.11.3 stores for one job.

    ``Job.__getstate__`` keeps the job id and the ``module:function`` callable
    reference in the same payload. A purge marker that matches only the module
    name therefore also matches the live job id, which is the collision this
    regression test exists to prevent. The store pickles the ``__getstate__``
    dict itself (``SQLAlchemyJobStore.add_job``), so the fixture does the same
    instead of pickling the Job object.
    """
    job = Job.__new__(Job)
    job._scheduler = None
    job.id = job_id
    job.func = None
    job.func_ref = func_ref
    job.trigger = IntervalTrigger(minutes=5, timezone=catalog._SCHEDULER_TIMEZONE)
    job.executor = "default"
    job.args = ()
    job.kwargs = {}
    job.name = job_id
    job.misfire_grace_time = 300
    job.coalesce = True
    job.max_instances = 1
    job.next_run_time = None
    return pickle.dumps(job.__getstate__())


def test_persisted_jobs_purge_unresolvable_callables_without_touching_live_workers() -> (
    None
):
    """Only a callable that no longer resolves is removed, never a live row.

    A row written before the job functions moved into ``scheduler.jobs`` still
    names ``tcbot.database.scheduler:<job>``. APScheduler cannot restore it and
    deletes it with an error report during the first boot, so the purge must
    remove it before the library reads the table. The live notification state
    also contains its own job id inside the pickle, which a marker-based purge
    once mistook for a retired callable.
    """
    engine = create_engine("sqlite://")
    metadata = MetaData()
    table = Table(
        "apscheduler_jobs",
        metadata,
        Column("id", Text, primary_key=True),
        Column("job_state", LargeBinary, nullable=False),
    )
    table.create(engine)
    live_enforcement = _persisted_job_state(
        "tcbot.enforcement_worker", "tcbot.workers.enforcement.core:run"
    )
    live_notification = _persisted_job_state(
        "tcbot.notification_worker", "tcbot.workers.review_cards:run"
    )
    # * The live notification state really does contain its own job id bytes.
    assert b"tcbot.notification_worker" in live_notification
    with engine.begin() as conn:
        conn.execute(
            table.insert(),
            [
                {"id": "tcbot.enforcement_worker", "job_state": live_enforcement},
                {"id": "tcbot.notification_worker", "job_state": live_notification},
                {
                    "id": "tcbot.legacy.enforcement",
                    "job_state": _persisted_job_state(
                        "tcbot.legacy.enforcement",
                        "tcbot.modules.helper.pipelines.moderation_enforcement:run",
                    ),
                },
                {
                    "id": "tcbot.legacy.notification",
                    "job_state": _persisted_job_state(
                        "tcbot.legacy.notification", "tcbot.notification_worker:run"
                    ),
                },
                {
                    "id": "tcbot.legacy.enforcement_worker",
                    "job_state": _persisted_job_state(
                        "tcbot.legacy.enforcement_worker",
                        "tcbot.enforcement_worker:run",
                    ),
                },
                {
                    "id": "tcbot.legacy.telegram_actions",
                    "job_state": _persisted_job_state(
                        "tcbot.legacy.telegram_actions",
                        "tcbot.modules.helper.pipelines.telegram_actions:ban_member",
                    ),
                },
                {
                    "id": catalog._CLEANUP_SCHEDULE_ID,
                    "job_state": _persisted_job_state(
                        catalog._CLEANUP_SCHEDULE_ID,
                        "tcbot.database.scheduler:expire_stale_records",
                    ),
                },
                {
                    "id": catalog._RETENTION_SCHEDULE_ID,
                    "job_state": _persisted_job_state(
                        catalog._RETENTION_SCHEDULE_ID,
                        "tcbot.database.scheduler:sweep_retention",
                    ),
                },
                {
                    "id": catalog._PROMOTION_EXPIRY_SCHEDULE_ID,
                    "job_state": _persisted_job_state(
                        catalog._PROMOTION_EXPIRY_SCHEDULE_ID,
                        "tcbot.database.scheduler:expire_promotion_requests",
                    ),
                },
                {
                    "id": "tcbot.live.cleanup",
                    "job_state": _persisted_job_state(
                        "tcbot.live.cleanup",
                        "tcbot.database.scheduler.jobs:expire_stale_records",
                    ),
                },
            ],
        )

    store = SimpleNamespace(engine=engine, jobs_t=table)
    jobstore._purge_unusable_jobs(store)  # type: ignore[arg-type]

    with engine.connect() as conn:
        ids = set(conn.execute(select(table.c.id)).scalars())
    assert ids == {
        "tcbot.enforcement_worker",
        "tcbot.notification_worker",
        "tcbot.live.cleanup",
    }


def test_purge_removes_rows_without_a_readable_tcbot_reference() -> None:
    """A row the purge cannot read must not reach the library restore path.

    APScheduler logs a ``LookupError`` traceback and deletes a row it cannot
    restore, which ships a scary exception report for a routine stale row on
    every boot the purge skips it. Rows with no readable ``tcbot.*``
    reference (foreign modules, corrupt payloads) are stale by the same
    resolvability rule; the catalog re-registers every wanted schedule.
    """
    engine = create_engine("sqlite://")
    metadata = MetaData()
    table = Table(
        "apscheduler_jobs",
        metadata,
        Column("id", Text, primary_key=True),
        Column("job_state", LargeBinary, nullable=False),
    )
    table.create(engine)
    with engine.begin() as conn:
        conn.execute(
            table.insert(),
            [
                {
                    "id": "tcbot.foreign",
                    "job_state": _persisted_job_state(
                        "tcbot.foreign", "legacy.module:old_func"
                    ),
                },
                {
                    "id": "tcbot.corrupt",
                    "job_state": b"not a pickle at all",
                },
                {
                    "id": "tcbot.stale",
                    "job_state": _persisted_job_state(
                        "tcbot.stale",
                        "tcbot.modules.helper.pipelines.moderation_enforcement:run",
                    ),
                },
            ],
        )

    store = SimpleNamespace(engine=engine, jobs_t=table)
    jobstore._purge_unusable_jobs(store)  # type: ignore[arg-type]

    with engine.connect() as conn:
        ids = set(conn.execute(select(table.c.id)).scalars())
    assert ids == set()


def test_stored_references_read_bytes_encoded_callables() -> None:
    """A bytes-encoded reference is still a reference for the purge."""
    payload = pickle.dumps({"func_ref": b"tcbot.workers.enforcement.core:run"})

    assert jobstore._stored_callable_references(payload) == (
        "tcbot.workers.enforcement.core:run",
    )


def _run_scheduler() -> None:
    """Start and stop the scheduler once with a job-store double installed."""

    async def _run() -> None:
        await sched_mod.start(_TEST_URL)
        await sched_mod.stop()

    asyncio.run(_run())


def test_unwind_survives_a_second_cancellation() -> None:
    """Cleanup must finish even when the caller is cancelled again mid-join."""

    async def _run() -> None:
        victim = asyncio.create_task(asyncio.Event().wait())
        unwind = asyncio.create_task(sched_mod._unwind_scheduler_task(victim))
        await asyncio.sleep(0)
        unwind.cancel()
        try:
            await unwind
        except asyncio.CancelledError:
            pytest.fail("scheduler unwind propagated a second cancellation")
        await asyncio.sleep(0)
        assert victim.done()

    asyncio.run(_run())


def test_schedule_match_checks_the_callable() -> None:
    """A stored job pointing at an older function must be replaced."""

    async def _old() -> None:
        return None

    async def _new() -> None:
        return None

    trigger = IntervalTrigger(minutes=5, timezone=catalog._SCHEDULER_TIMEZONE)
    job = SimpleNamespace(
        trigger=trigger,
        args=(),
        func=_old,
        misfire_grace_time=60,
        coalesce=True,
        max_instances=1,
    )
    assert catalog._schedule_matches(cast("Any", job), _old, trigger, (), 60) is True
    assert catalog._schedule_matches(cast("Any", job), _new, trigger, (), 60) is False
    # * A stored row that allows overlapping instances is a code change too:
    # * it must be rewritten once so one tick can never overlap another.
    job.max_instances = 9
    assert catalog._schedule_matches(cast("Any", job), _old, trigger, (), 60) is False


def test_schedules_land_in_the_persistent_job_store(store: _FakeJobStore) -> None:
    """Jobs must not fall back to APScheduler's in-memory default store."""
    _run_scheduler()

    assert store.started is True
    assert catalog._EXPIRY_SCHEDULE_ID in store.jobs
    job = store.jobs[catalog._EXPIRY_SCHEDULE_ID]
    assert job.args == ()
    assert job.coalesce is True
    assert job.misfire_grace_time == 900
    erasure = store.jobs[catalog._ERASURE_SCHEDULE_ID]
    assert erasure.args == ()
    assert erasure.misfire_grace_time == 600


def test_worker_entry_points_are_registered_from_the_caller(
    store: _FakeJobStore,
) -> None:
    """The storage layer must not import the Telegram worker modules."""

    async def _worker() -> None:
        return None

    async def _run() -> None:
        await sched_mod.start(
            _TEST_URL,
            enforcement_job=_worker,
            notification_job=_worker,
        )
        await sched_mod.stop()

    asyncio.run(_run())

    assert store.jobs[catalog._ENFORCEMENT_WORKER_SCHEDULE_ID].func is _worker
    assert store.jobs[catalog._NOTIFICATION_WORKER_SCHEDULE_ID].func is _worker


def test_worker_jobs_are_removed_when_no_callable_is_supplied(
    store: _FakeJobStore,
) -> None:
    """Opting out of a worker must not leave its persisted job firing."""

    async def _worker() -> None:
        return None

    async def _with_workers() -> None:
        await sched_mod.start(
            _TEST_URL, enforcement_job=_worker, notification_job=_worker
        )
        await sched_mod.stop()

    async def _without_workers() -> None:
        await sched_mod.start(_TEST_URL)
        await sched_mod.stop()

    asyncio.run(_with_workers())
    assert catalog._ENFORCEMENT_WORKER_SCHEDULE_ID in store.jobs
    asyncio.run(_without_workers())
    assert catalog._ENFORCEMENT_WORKER_SCHEDULE_ID not in store.jobs
    assert catalog._NOTIFICATION_WORKER_SCHEDULE_ID not in store.jobs


def test_unchanged_schedule_keeps_its_persisted_fire_time(
    store: _FakeJobStore,
) -> None:
    """A restart must not reset the daily cadence of an unchanged schedule."""
    _run_scheduler()
    persisted_next_run = store.jobs[catalog._EXPIRY_SCHEDULE_ID].next_run_time

    _run_scheduler()

    assert store.jobs[catalog._EXPIRY_SCHEDULE_ID].next_run_time == persisted_next_run


def test_changed_recovery_settings_replace_the_stored_job(
    store: _FakeJobStore,
) -> None:
    """An upgrade that widens the misfire window must reach persisted jobs.

    Reconciliation used to keep a stored job when its cadence and callable
    matched, so a grace window from an older build survived forever. A bot
    restarting after that window could silently drop the daily expiry run.
    """
    _run_scheduler()
    persisted = store.jobs[catalog._EXPIRY_SCHEDULE_ID]
    persisted.misfire_grace_time = 1
    persisted.coalesce = False

    _run_scheduler()

    rewritten = store.jobs[catalog._EXPIRY_SCHEDULE_ID]
    assert rewritten.misfire_grace_time == 900
    assert rewritten.coalesce is True


def test_the_retired_warn_expiry_schedule_is_not_registered(
    store: _FakeJobStore,
) -> None:
    """The old warn-expiry job must not fire next to the expiry sweep."""
    _run_scheduler()

    assert catalog._LEGACY_WARN_EXPIRY_SCHEDULE_ID not in store.jobs


def test_a_corrupt_stored_schedule_is_replaced(store: _FakeJobStore) -> None:
    """A stored job the code cannot compare must not fail the boot.

    A job row left behind by an older schema version can carry a shape
    this code cannot read. Replacing it is safe, so the schedule is
    rewritten instead of the scheduler refusing to start.
    """
    store.jobs[catalog._CLEANUP_SCHEDULE_ID] = object()

    _run_scheduler()

    replaced = store.jobs[catalog._CLEANUP_SCHEDULE_ID]
    assert replaced is not object()
    assert replaced.args == ()


def test_reconcile_reads_the_store_once_instead_of_per_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A boot must not spend one remote round trip per known schedule.

    Every job-store call checks a connection out of a remote pool, and a
    healthy boot used to issue one lookup and one removal per schedule.
    That path crossed the readiness window on a slow pooler and turned a
    working deploy into a restart loop. One bulk read builds the wanted set
    and a second bulk read sweeps unknown ids; an unchanged schedule costs
    no write at all.
    """
    local_store = _FakeJobStore()
    monkeypatch.setattr(sched_mod, "_build_job_store", lambda _url: local_store)
    reads: list[int] = []
    original_all = local_store.get_all_jobs

    def _get_all() -> list[Any]:
        reads.append(1)
        return original_all()

    local_store.get_all_jobs = _get_all  # type: ignore[method-assign]
    writes: list[str] = []
    removed: list[str] = []

    async def _run() -> None:
        await sched_mod.start(_TEST_URL)
        scheduler = sched_mod._scheduler
        assert scheduler is not None
        monkeypatch.setattr(
            scheduler, "add_job", lambda *a, **k: writes.append(k["id"])
        )
        monkeypatch.setattr(
            scheduler, "remove_job", lambda job_id, **k: removed.append(job_id)
        )
        reads.clear()
        await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: catalog._reconcile_schedules(
                scheduler,
                local_store,  # type: ignore[arg-type]
                database_jobs_in_pg_cron=False,
            ),
        )
        await sched_mod.stop()

    asyncio.run(_run())

    assert len(reads) == 2
    assert writes == []
    assert removed == []


def test_startup_failure_is_reported_on_the_module_global(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scheduler that cannot start must fail the boot, not log and continue."""
    monkeypatch.setattr(sched_mod, "_STARTUP_TIMEOUT_S", 2.0)

    def _boom(_url: str) -> _FakeJobStore:
        raise RuntimeError("jobstore handshake failed")

    monkeypatch.setattr(sched_mod, "_build_job_store", _boom)

    with pytest.raises(RuntimeError, match="APScheduler failed to start"):
        _run_scheduler()


def test_startup_failure_does_not_leave_a_live_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed start must clear the task handle so the next start is clean."""
    monkeypatch.setattr(sched_mod, "_STARTUP_TIMEOUT_S", 2.0)

    def _boom(_url: str) -> _FakeJobStore:
        raise RuntimeError("jobstore handshake failed")

    monkeypatch.setattr(sched_mod, "_build_job_store", _boom)

    with pytest.raises(RuntimeError):
        _run_scheduler()
    assert sched_mod._sched_task is None
    assert sched_mod.is_ready() is False


def test_the_job_store_is_bound_to_its_scheduler() -> None:
    """The store has to carry the scheduler it belongs to.

    A job that is read back from the store inherits the scheduler of the
    store. The scheduler is what turns the next run time of a due job
    into a real date, so a store that is not bound makes every overdue
    job raise instead of being rescheduled, and the job fires again on
    every tick.
    """
    store = jobstore._PreparedJobStore.__new__(jobstore._PreparedJobStore)
    sentinel = object()

    jobstore._PreparedJobStore.start(store, sentinel, "postgres")  # type: ignore[arg-type]

    assert store._scheduler is sentinel
    assert store._alias == "postgres"


def test_the_job_store_uses_the_application_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The job table must live in the configured schema, not in ``public``.

    The store owns a synchronous engine of its own, so it does not inherit
    the search path of the async engine. Without the explicit option a
    developer working in ``development`` would create and read
    ``apscheduler_jobs`` in the deployment schema.
    """
    captured: dict[str, Any] = {}

    class _FakeJobsTable:
        @staticmethod
        def create(engine: object, *, checkfirst: bool) -> None:
            captured["created_on"] = engine
            captured["checkfirst"] = checkfirst

    class _FakeStore:
        def __init__(self, *, engine: object, tablename: str) -> None:
            self.engine = engine
            self.jobs_t = _FakeJobsTable()
            captured["tablename"] = tablename

    def _fake_create_engine(url: str, **kwargs: Any) -> object:
        captured["url"] = url
        captured["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(jobstore, "create_engine", _fake_create_engine)
    monkeypatch.setattr(jobstore, "_PreparedJobStore", _FakeStore)
    purged: list[object] = []
    monkeypatch.setattr(jobstore, "_purge_unusable_jobs", purged.append)
    monkeypatch.setattr(
        jobstore, "cfg", dataclasses.replace(jobstore.cfg, db_schema="development")
    )

    store = jobstore._build_job_store(_TEST_URL)

    assert store.engine is captured["created_on"]
    assert purged == [store]
    assert captured["tablename"] == jobstore._JOBSTORE_TABLE
    options = captured["kwargs"]["connect_args"]["options"]
    assert "search_path=development" in options
    assert "timezone=UTC" in options


def test_an_unknown_persisted_schedule_is_removed_on_boot(
    store: _FakeJobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resolvable job outside the catalogue must not keep firing forever."""
    store.jobs["tcbot.unknown_legacy"] = SimpleNamespace(
        id="tcbot.unknown_legacy", func=sched_jobs.expire_due_decisions
    )

    _run_scheduler()

    assert "tcbot.unknown_legacy" not in store.jobs


def test_a_failed_fresh_read_still_sweeps_stale_ids(
    store: _FakeJobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second job-store read can fail without disabling the sweep."""
    store.jobs["tcbot.unknown_legacy"] = SimpleNamespace(
        id="tcbot.unknown_legacy", func=sched_jobs.expire_due_decisions
    )
    original = catalog._stored_jobs
    calls = 0

    def _flaky(jobstore: Any) -> Any:
        nonlocal calls
        calls += 1
        return original(jobstore) if calls == 1 else None

    monkeypatch.setattr(catalog, "_stored_jobs", _flaky)

    _run_scheduler()

    assert "tcbot.unknown_legacy" not in store.jobs


def test_schedule_removal_retries_a_transient_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient job-store refusal must not leave a retired schedule live."""
    attempts: list[str] = []

    class _Scheduler:
        def remove_job(self, job_id: str, *, jobstore: str) -> None:
            attempts.append(job_id)
            if len(attempts) == 1:
                raise RuntimeError("pool checkout refused")
            _ = jobstore

    monkeypatch.setattr(catalog.time, "sleep", lambda _seconds: None)

    catalog._remove_job(
        cast("Any", _Scheduler()),
        catalog._LEGACY_SYNC_SCHEDULE_ID,
        "Enforcement sync",
        stored=None,
    )

    assert len(attempts) == 2


def test_reconcile_refuses_to_boot_ready_when_a_stale_removal_keeps_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale schedule that cannot be removed must fail startup loudly."""
    monkeypatch.setattr(catalog.time, "sleep", lambda _seconds: None)

    class _Scheduler:
        def add_job(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def remove_job(self, _job_id: str, *, jobstore: str) -> None:
            raise RuntimeError("pool checkout refused")

    store = SimpleNamespace(
        get_all_jobs=lambda: [SimpleNamespace(id="tcbot.unknown_legacy")]
    )

    with pytest.raises(RuntimeError, match="Stale schedule removal failed"):
        catalog._reconcile_schedules(
            cast("Any", _Scheduler()),
            cast("Any", store),
            database_jobs_in_pg_cron=True,
        )
