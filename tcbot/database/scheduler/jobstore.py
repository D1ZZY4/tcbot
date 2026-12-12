# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Persistent PostgreSQL job store for the moderation scheduler.

Owns the store construction, its pool bounds, and the pre-load purge of
persisted rows whose callable reference no longer resolves. The lifecycle
and the schedule catalog live in the package initializer and in
:mod:`tcbot.database.scheduler.catalog`.
"""

from __future__ import annotations

import importlib.util
import pickletools
import sys
from typing import Any

from apscheduler.jobstores.base import BaseJobStore
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from sqlalchemy import create_engine, select

from tcbot import cfg
from tcbot.database.connection_options import normalize_database_url, schema_options
from tcbot.utils.logger import get_logger

log = get_logger(__name__)

# * Alias of the persistent job store. Every job must name it explicitly:
# * APScheduler defaults to the ``default`` alias, which is auto-created as an
# * in-memory store, so a job registered without it never reaches the database
# * and dies with the process.
_JOBSTORE_ALIAS: str = "postgres"
# * The table the scheduler owns. APScheduler creates it on first use, so
# * the application migrations do not have to mirror the library schema.
_JOBSTORE_TABLE: str = "apscheduler_jobs"
# * The job store's own pool and timeouts. They are deliberately smaller
# * than the main client's: the store is single-threaded and it runs on
# * the event loop, where a long stall freezes the whole bot.
_JOBSTORE_POOL_SIZE: int = 2
_JOBSTORE_POOL_TIMEOUT_S: float = 5.0
_JOBSTORE_CONNECT_TIMEOUT_S: int = 2


class _PreparedJobStore(SQLAlchemyJobStore):
    """Job store whose table already exists when the scheduler starts.

    ``SQLAlchemyJobStore.start()`` does two things: it binds the store
    to its scheduler, and it creates the job table with a blocking
    ``CREATE TABLE`` and a catalog read. The scheduler starts on the event
    loop, so that DDL would stall the loop for the whole connect timeout
    while the database is unreachable. The table is created on the worker
    thread instead, and this subclass makes the library's own creation
    call a no-op.

    The binding is kept: a job that is read back from the store carries
    the scheduler, and the scheduler is what turns the next run time of
    a due job into a real date. Without it, every job that is overdue
    when the bot starts raises inside the scheduler, its next run time
    is never written back, and the job fires again on every tick.
    """

    def start(self, scheduler: Any, alias: str) -> None:
        """Bind the store to its scheduler without running the library's DDL."""
        BaseJobStore.start(self, scheduler, alias)


# * A persisted row is a pickle of the callable reference. The purge reads the
# * reference from the opcode stream and removes the row when it no longer
# * resolves. A hand-maintained retirement list missed the module move that
# * left `tcbot.database.scheduler:<job>` rows behind, so the job store logged
# * one restore failure per row and dropped their schedules. Resolvability is
# * the actual contract: only a callable Telegram can import may stay stored.
#
# * The state is never unpickled during the purge: `pickletools` walks the
# * opcode stream and yields the string constants, so a corrupt or foreign row
# * cannot execute code while the scheduler inspects it. APScheduler itself
# * refuses and deletes any row it cannot restore, so a row that reaches the
# * store is already trusted to be its own pickle.
def _stored_callable_references(job_state: bytes) -> tuple[str, ...]:
    """Return the ``module:function`` references stored in one job pickle.

    Only ``tcbot.*`` callables are considered: the scheduler persists nothing
    else, and restricting the match keeps an unrelated colon-shaped string in
    the row from being read as a callable reference. String and bytes
    payloads are both read, so an alternate pickle encoding of the same
    reference cannot hide it from the purge. An unreadable payload yields no
    references.
    """
    references: list[str] = []
    try:
        for opcode, argument, _position in pickletools.genops(job_state):
            if opcode.name in ("SHORT_BINBYTES", "BINBYTES", "BINBYTES8"):
                if not isinstance(argument, bytes):
                    continue
                argument = argument.decode("utf-8", "ignore")
            if opcode.name not in (
                "SHORT_BINUNICODE",
                "BINUNICODE",
                "BINUNICODE8",
                "UNICODE",
                "SHORT_BINBYTES",
                "BINBYTES",
                "BINBYTES8",
            ):
                continue
            if not isinstance(argument, str) or ":" not in argument:
                continue
            module_name = argument.partition(":")[0]
            if module_name == "tcbot" or module_name.startswith("tcbot."):
                references.append(argument)
    except Exception as exc:
        log.debug("Persisted job state could not be read: %s", exc)
        return ()
    return tuple(references)


def _callable_resolves(reference: str) -> bool:
    """Return True when a stored ``module:function`` reference still imports.

    The purge runs on the job-store worker thread, so importing a module
    here never stalls the event loop: an unloaded module is imported and
    its attribute path checked exactly like a loaded one. Existence of the
    module alone is not enough, or a renamed function inside an unloaded
    module would survive the purge and fail at restore instead.
    """
    module_name, _, attribute = reference.partition(":")
    if not module_name or not attribute:
        return False
    module = sys.modules.get(module_name)
    if module is None:
        try:
            module = importlib.import_module(module_name)
        except Exception:
            return False
    target: object = module
    for name in attribute.split("."):
        try:
            target = getattr(target, name)
        except AttributeError:
            return False
    return callable(target)


def _purge_unusable_jobs(store: SQLAlchemyJobStore) -> None:
    """Delete persisted jobs whose callable reference no longer resolves.

    The cleanup runs on the job-store worker thread before the scheduler reads
    the table, so a row whose module moved or whose function was renamed can
    neither fail the load nor leave a schedule the reconciliation cannot see.
    A row with no readable ``tcbot.*`` reference is stale by the same rule:
    every job this application persists names a tcbot callable, and the
    catalog re-registers each wanted schedule on the same boot, so deleting
    an unreadable row costs at most one reset fire time while keeping it
    would only surface as a restore ``LookupError`` traceback at load. A
    failed purge is logged and does not block boot: the known-schedule
    reconciliation and the fresh-read sweep still run.
    """
    try:
        table = store.jobs_t
        with store.engine.begin() as conn:
            rows = conn.execute(select(table.c.id, table.c.job_state)).all()
            stale = [
                row.id
                for row in rows
                if not (
                    references := _stored_callable_references(
                        bytes(row.job_state or b"")
                    )
                )
                or not all(_callable_resolves(reference) for reference in references)
            ]
            if not stale:
                return
            conn.execute(table.delete().where(table.c.id.in_(stale)))
    except Exception:
        log.exception(
            "Persisted job purge failed; the schedule reconciliation will still "
            "replace the known worker schedules."
        )
        return
    log.info(
        "Removed %d persisted job(s) whose callable no longer resolves.",
        len(stale),
    )


def _build_job_store(database_url: str) -> SQLAlchemyJobStore:
    """Build the persistent PostgreSQL job store.

    Runs on a worker thread: the constructor creates a synchronous
    SQLAlchemy engine, which resolves the host of the connection string
    inside the constructor and would otherwise block the event loop. The
    job table is created here too, so the scheduler never runs DDL on the
    event loop.

    The store reads and writes on the event loop, so its client uses
    short timeouts and a two-connection pool: a database outage must
    stall the bot for seconds, not for the timeout of the main client,
    and the store never needs more than the two connections its
    single-threaded use can occupy.
    """
    engine = create_engine(
        normalize_database_url(database_url),
        pool_size=_JOBSTORE_POOL_SIZE,
        max_overflow=0,
        pool_timeout=_JOBSTORE_POOL_TIMEOUT_S,
        pool_pre_ping=True,
        connect_args={
            "connect_timeout": _JOBSTORE_CONNECT_TIMEOUT_S,
            # * The job table belongs to the same schema as the rest of the
            # * application. Without the search path a deployment that names
            # * a schema would create and read the table in ``public``.
            "options": schema_options(cfg.db_schema),
        },
    )
    try:
        store = _PreparedJobStore(engine=engine, tablename=_JOBSTORE_TABLE)
        # * The table creation is the library's own schema, so it is created
        # * here rather than in start(): the statement is idempotent and the
        # * check keeps the store usable on a database that already has it.
        store.jobs_t.create(store.engine, checkfirst=True)
        _purge_unusable_jobs(store)
    except BaseException:
        # * The caller never receives a store on a construction or DDL
        # * failure, so its finally block cannot dispose this engine.
        engine.dispose()
        raise
    return store
