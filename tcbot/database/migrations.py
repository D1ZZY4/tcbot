# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Alembic wiring: apply the pending schema migrations at startup."""

from __future__ import annotations

import contextlib
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from alembic import command
from tcbot.database.base import metadata
from tcbot.database.connection_options import advisory_scope
from tcbot.database.schema import apply_schema
from tcbot.utils.logger import get_logger

log = get_logger(__name__)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from alembic.config import Config as AlembicConfig
    from alembic.runtime.migration import MigrationContext
    from sqlalchemy.engine import Connection

# * The repository root holds ``alembic.ini`` and the ``alembic/`` script
# * directory. The package lives two levels below it.
_ROOT = Path(__file__).resolve().parents[2]
_ALEMBIC_INI = _ROOT / "alembic.ini"

# * Boot serialisation: two instances starting together must not apply the
# * same revision concurrently. The lock is session-scoped on a dedicated
# * connection, so it is released on unlock and on a dropped connection.
_MIGRATION_LOCK_NAME: str = "tcbot:migrations"
_MIGRATION_CONNECT_TIMEOUT_S: int = 10
# * Overall bound on waiting for a concurrent migrator. The blocking lock
# * wait had no deadline: a wedged holder hung every later boot silently
# * forever. Five minutes covers a large migration chain on a slow hosted
# * pooler while still failing a genuinely stuck boot loudly.
_MIGRATION_LOCK_TIMEOUT_S: float = 300.0
_MIGRATION_LOCK_POLL_S: float = 0.25
_MIGRATION_LOCK_HEARTBEAT_S: float = 15.0
# * A schema name reaches the server as part of a connection option and of a
# * CREATE SCHEMA statement, so the helper refuses anything that is not a
# * plain PostgreSQL identifier. Every caller validates it as well; this is
# * the last line of defence for a future caller that does not.
_SCHEMA_PATTERN: re.Pattern[str] = re.compile(r"^[a-z_][a-z0-9_]*$")


def is_safe_schema(schema: str) -> bool:
    """Return True when *schema* is a plain PostgreSQL identifier.

    The migration environment uses this for an explicitly configured scratch
    schema; deployment configuration is still restricted to the three project
    schemas by the config loader.
    """
    return bool(_SCHEMA_PATTERN.fullmatch(schema))


def set_database_url(config: AlembicConfig, database_url: str) -> None:
    """Store the database URL in the Alembic config.

    Alembic reads its configuration through a ``ConfigParser``, which
    interpolates ``%``. A percent-encoded password in the URL (for
    example ``p%40ss``) would therefore raise a ValueError and the bot
    could not boot. The percent signs are doubled here and unescaped by
    the parser on read, so the URL reaches the driver unchanged.

    The Alembic environment calls this helper too, so the URL survives the
    round trip through the config in both directions.
    """
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))


def stamp_bootstrap_schema(
    migration_context: MigrationContext,
    connection: Connection,
    scripts: ScriptDirectory,
    *,
    schema: str | None = None,
) -> None:
    """Stamp a schema that was created outside Alembic.

    A database bootstrapped from the declared metadata instead of by the
    migrations carries every table but no ``alembic_version`` row, so the
    first migration would try to create the tables again and the bot would
    crash-loop on boot with a duplicate-table error.

    Such a schema was built from the current metadata, so its tables have
    the head shape, but the SQL schema objects still have to be installed.
    Stamping the base would replay the legacy-data import and fail against
    tables the current schema no longer has, so the head is stamped after
    applying the schema objects. A database with a version row, and a
    database that is empty or only partially built, are left to the
    ordinary upgrade path: a partial schema must fail loudly in the
    migration instead of being stamped.

    Table names alone do not prove the head shape: each declared table's
    column set must also match the metadata, or the schema is left to the
    ordinary upgrade path instead of being stamped.
    """
    if migration_context.get_current_heads():
        return
    declared = set(metadata.tables)
    if not declared:
        return
    inspector = inspect(connection)
    if schema is None:
        # * Mirror schema._schema_of: the pinned first search_path entry
        # * names the schema being judged; an unpinned path refuses to guess.
        raw = connection.exec_driver_sql("SHOW search_path").scalar()
        schema = str(raw or "").split(",")[0].strip().strip('"')
        if not schema or schema.startswith("$"):
            return
    existing = set(inspector.get_table_names(schema=schema))
    if not declared.issubset(existing):
        return
    for name in declared:
        declared_columns = set(metadata.tables[name].columns.keys())
        existing_columns = {
            column["name"] for column in inspector.get_columns(name, schema=schema)
        }
        if declared_columns != existing_columns:
            return
    # * Column sets alone do not prove the head shape: a schema built
    # * from older metadata can carry the right columns but miss a later
    # * index. Create every declared index that is absent before
    # * stamping, so the stamped schema matches the metadata it claims.
    # * Types and constraints are not reconciled here; a schema whose
    # * columns merely share names with the metadata can still differ
    # * there, which is why the column check above stays strict.
    for table in metadata.tables.values():
        for index in table.indexes:
            index.create(connection, checkfirst=True)
    heads = scripts.get_heads()
    if len(heads) != 1:
        return
    # * create_all() only builds tables. Without this the stamped schema has
    # * no views, functions, triggers, policies, or reference data: the bot
    # * boots with a "current" revision and every permission read fails.
    apply_schema(connection)
    migration_context.stamp(scripts, heads[0])


def ensure_schema(database_url: str, schema: str) -> None:
    """Create the schema of the application when it does not exist yet.

    The deployment owns ``public``, a developer owns ``development``, and
    the integration tests own ``test``. Those are the only schemas the
    project uses. The schema is created here when it is missing, so a
    fresh database comes up empty and a schema nobody created never
    sends the migration objects into the next schema of the search path.
    """
    if not schema or schema == "public":
        return
    if not _SCHEMA_PATTERN.fullmatch(schema):
        raise ValueError(
            f"Refusing to create a schema named {schema!r}: the name has to be "
            "a plain PostgreSQL identifier."
        )
    engine = create_engine(
        scoped_url(database_url, schema),
        pool_pre_ping=True,
        connect_args={"connect_timeout": _MIGRATION_CONNECT_TIMEOUT_S},
    )
    try:
        with engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
    finally:
        engine.dispose()


def scoped_url(database_url: str, schema: str) -> str:
    """Return *database_url* with the search path of *schema*.

    The query parameters of the URL are kept: a URL that carries
    ``sslmode`` or any other option still has to carry it when the
    schema is added.
    """
    parsed = make_url(database_url)
    query = dict(parsed.query)
    options = query.get("options")
    search = f"-c search_path={schema}"
    query["options"] = f"{options} {search}" if options else search
    return parsed.set(query=query).render_as_string(hide_password=False)


@contextlib.contextmanager
def _migration_lock(database_url: str, schema: str) -> Iterator[None]:
    """Serialise concurrent migration runs on one PostgreSQL advisory lock.

    The lock is session-scoped on a dedicated connection, so it is released
    on unlock and on a dropped connection. The second instance waits, then
    finds the schema at head instead of racing the same DDL.
    """
    lock_engine = create_engine(
        database_url,
        pool_pre_ping=True,
        connect_args={"connect_timeout": _MIGRATION_CONNECT_TIMEOUT_S},
    )
    scope = advisory_scope(schema, _MIGRATION_LOCK_NAME)
    try:
        with lock_engine.connect() as conn:
            # * Try-lock polling with an overall deadline: a blocking
            # * pg_advisory_lock would wait forever behind a wedged holder,
            # * and a plain lock_timeout gives no heartbeat. This runs on a
            # * worker thread (upgrade_head is called via to_thread), so a
            # * synchronous poll sleep never stalls the event loop.
            started = time.monotonic()
            next_heartbeat = started + _MIGRATION_LOCK_HEARTBEAT_S
            while not conn.execute(
                text("SELECT pg_try_advisory_lock(hashtextextended(:scope, 0))"),
                {"scope": scope},
            ).scalar():
                remaining = _MIGRATION_LOCK_TIMEOUT_S - (time.monotonic() - started)
                if remaining <= 0:
                    raise RuntimeError(
                        f"Timed out after {_MIGRATION_LOCK_TIMEOUT_S:.0f}s waiting "
                        f"for the migration lock for schema {schema!r}; another "
                        "instance may be migrating or stuck."
                    )
                now = time.monotonic()
                if now >= next_heartbeat:
                    log.warning(
                        "Waiting for the migration lock for schema %s "
                        "(%ds elapsed); another instance is migrating.",
                        schema,
                        int(now - started),
                    )
                    next_heartbeat = now + _MIGRATION_LOCK_HEARTBEAT_S
                time.sleep(min(_MIGRATION_LOCK_POLL_S, remaining))
            conn.commit()
            try:
                yield
            finally:
                conn.execute(
                    text("SELECT pg_advisory_unlock(hashtextextended(:scope, 0))"),
                    {"scope": scope},
                )
                conn.commit()
    finally:
        lock_engine.dispose()


def upgrade_head(database_url: str, schema: str | None = None) -> None:
    """Apply every pending migration under a cross-instance lock.

    The URL is passed in rather than read from the environment: the
    application loads its configuration from ``config.env`` as well, so
    the process environment alone is not the single source of truth. The
    same applies to the schema: when the caller names one, it travels to
    the Alembic environment through the config, so the migration fills the
    schema the application will read even when ``DB_SCHEMA`` is not in the
    process environment.
    """
    config = Config(str(_ALEMBIC_INI))
    # * ``alembic.ini`` names the script directory relatively. Alembic
    # * resolves that against the process working directory, so a service
    # * started outside the repository would not find its migrations. Pin
    # * the absolute path from this module instead.
    config.set_main_option("script_location", str(_ROOT / "alembic"))
    set_database_url(config, database_url)
    if schema:
        config.set_main_option("db_schema", schema)
    with _migration_lock(database_url, schema or "public"):
        command.upgrade(config, "head")
