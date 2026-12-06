# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Alembic environment for the TCF Bot schema."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from alembic.script import ScriptDirectory
from dotenv import find_dotenv, load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from alembic import context

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tcbot import DB_SCHEMAS  # noqa: E402
from tcbot.database.base import metadata  # noqa: E402
from tcbot.database.connection_options import TIMEZONE_OPTION  # noqa: E402
from tcbot.database.migrations import (  # noqa: E402
    ensure_schema,
    is_safe_schema,
    set_database_url,
    stamp_bootstrap_schema,
)

config = context.config


def _configure_migration_logging() -> None:
    """Configure the Alembic logger without touching the application logging.

    ``fileConfig()`` reconfigures the root logger: it removes every handler
    the bot installed (including the Telegram error handler) and resets the
    root level. The bot applies the migrations during startup, so the
    standard call would silence the bot and stop the error reports the
    moment the database connects. The Alembic logger therefore owns its
    own handler and never propagates into the root logger.
    """
    migration_logger = logging.getLogger("alembic")
    migration_logger.handlers.clear()
    migration_logger.propagate = False
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)-5.5s [%(name)s] %(message)s"))
    migration_logger.addHandler(handler)
    migration_logger.setLevel(logging.INFO)


_configure_migration_logging()

# * The bot reads its settings from ``config.env`` when the file is
# * present, so the migration tooling reads it the same way. The
# * migration never needs the bot token: applying a schema change takes
# * the database URL and nothing else.
load_dotenv(find_dotenv("config.env") or find_dotenv(".env"))

# * The URL comes from the caller or from the environment, never from the
# * checked-in ini file, so no credential is ever written to the
# * repository. The migration tooling must stay independent of the bot
# * configuration: applying a schema change needs the database URL and
# * nothing else, so it never asks for the bot token.
url = (
    config.get_main_option("sqlalchemy.url", "").strip()
    or os.environ.get("DATABASE_URL", "").strip()
)
if not url:
    raise RuntimeError(
        "DATABASE_URL is required to run migrations; set it in config.env or "
        "in the environment."
    )
if url.startswith("postgres://"):
    url = "postgresql://" + url[len("postgres://") :]
if url.startswith("postgresql+psycopg://"):
    url = "postgresql://" + url[len("postgresql+psycopg://") :]
# * The URL goes back into the config through the shared helper, so a
# * percent-encoded password survives the ConfigParser interpolation.
set_database_url(config, url)

target_metadata = metadata


def run_migrations_offline() -> None:
    """Emit the migration SQL without connecting to a database."""
    schema = _db_schema()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        version_table_schema=schema,
    )
    with context.begin_transaction():
        # * Online mode pins the search path through the connection options.
        # * Offline mode has no connection, so emit the same pin as SQL or the
        # * generated script would create objects in the server default
        # * schema while the version table lives in the configured one.
        context.execute(f"SET search_path TO {schema}")
        context.run_migrations()


def _connection_options(url: str) -> str:
    """Return the libpq options for the migration connection.

    The timezone pin matches the application engines, so a revision that
    writes a timestamp stores it in the zone the runtime reads it back
    in. The schema pin matches the application engine as well, so the
    migration fills the same schema the application reads. The options
    the connection already carries are kept: the migration check runs
    inside a dedicated schema through ``PGOPTIONS`` or through an
    ``options`` parameter in the URL, and the connection parameter
    replaces both of them when it is set.
    """
    parts: list[str] = []
    url_options = make_url(url).query.get("options")
    if url_options:
        # * A repeated query parameter arrives as a tuple; libpq takes the
        # * options as one space-separated string.
        if isinstance(url_options, tuple):
            parts.extend(url_options)
        else:
            parts.append(url_options)
    env_options = os.environ.get("PGOPTIONS", "").strip()
    if env_options:
        parts.append(env_options)
    parts.append(TIMEZONE_OPTION)
    # * libpq applies the last occurrence of a repeated option, so the
    # * configured schema has to come last or URL/PGOPTIONS search paths
    # * would silently redirect the migration into another schema.
    parts.append(f"-c search_path={_db_schema()}")
    return " ".join(parts)


def _db_schema() -> str:
    """Return the schema the migration fills.

    The caller passes the application's schema through the Alembic config;
    the environment is the fallback for a hand-run ``alembic upgrade``.
    The deployment owns ``public``, the integration tests own ``test``,
    and a developer owns ``development``.
    """
    configured = config.get_main_option("db_schema", "").strip()
    # * The integration tests pass a dedicated scratch schema through the
    # * config. Those names are prefix-scoped; a name from the config is
    # * always checked as an identifier.
    if configured.startswith("tcbot_") and is_safe_schema(configured):
        return configured
    raw = configured or os.environ.get("DB_SCHEMA", "").strip() or "public"
    if raw not in DB_SCHEMAS:
        # * A typo must refuse here too: falling back to "public" would
        # * migrate the deployment schema while the operator believes a
        # * developer or test schema was filled. Boot already refuses.
        raise RuntimeError(
            f"Invalid DB_SCHEMA {raw!r}: expected one of {sorted(DB_SCHEMAS)} "
            "(or a tcbot_* scratch schema passed through the Alembic config)."
        )
    return raw


def run_migrations_online() -> None:
    """Run the migrations against a live database."""
    # * A synchronous engine is enough here: psycopg 3 drives the same
    # * server through its blocking API, and Alembic runs off the event
    # * loop anyway.
    # * The schema is created before the revisions run, so a fresh
    # * database comes up empty and a schema nobody created never sends
    # * the migration objects into the next schema of the search path.
    ensure_schema(url, _db_schema())
    connectable = create_engine(
        url,
        pool_pre_ping=True,
        connect_args={"options": _connection_options(url)},
    )
    try:
        with connectable.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                compare_type=True,
            )
            stamp_bootstrap_schema(
                context.get_context(),
                connection,
                ScriptDirectory.from_config(config),
                schema=_db_schema(),
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        # * A revision that raises must not leave the migration pool behind:
        # * the bot retries the boot, and every attempt would leak one.
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
