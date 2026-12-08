# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The database objects that SQLAlchemy cannot express.

The tables live in ``tcbot.database.base``. The views, the functions,
the triggers, the access policies, and the reference data live here, as
SQL, so the migration and the test schema apply exactly the same
objects.

The SQL is the deployed contract of the community: it is exported from
the database with ``scripts/dump_schema.py`` and reviewed here. The
``%SCHEMA%`` placeholder stands for the schema the objects live in, so
the same files apply to the deployment and to the schema an integration
test owns.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from sqlalchemy import text

from .loader import (
    SCHEMA_FILES,
    SCHEMA_PLACEHOLDER,
    execute_statements,
    file_statements,
    read_schema_file,
)

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection

# * The name patterns of the objects the schema files create. The drop
# * statements are derived from them, so the objects that are removed
# * are the objects the files create.
_VIEW_PATTERN = re.compile(r"CREATE OR REPLACE VIEW\s+(\S+)", re.IGNORECASE)
_FUNCTION_PATTERN = re.compile(
    r"CREATE OR REPLACE FUNCTION\s+(\S+?)\s*\(", re.IGNORECASE
)
_TRIGGER_PATTERN = re.compile(
    r"CREATE TRIGGER\s+(\S+)\s+.*?\bON\s+(\S+)",
    re.IGNORECASE | re.DOTALL,
)
# * The schema name is interpolated into identifiers and string literals, so
# * only the plain lowercase identifier shape the project supports is accepted.
_SCHEMA_NAME_RE = re.compile(r"[a-z_][a-z0-9_]*\Z")

__all__ = [
    "SCHEMA_FILES",
    "SCHEMA_PLACEHOLDER",
    "apply_schema",
    "drop_schema",
    "read_schema_file",
    "seed_statements",
]


def _schema_of(connection: Connection) -> str:
    """Return the bare schema name the connection writes to.

    The first entry of the search path is the schema the objects belong
    to. ``current_schema()`` is deliberately not used: it returns the
    first schema of the path that *exists*, so a path that names a
    schema nobody created would silently place the views, the
    functions, and the triggers in the next schema of the path instead
    of failing. A path whose first entry is ``$user`` (or empty) carries
    no pinned schema at all, so applying is refused instead of guessing
    the fallback schema.

    The name is returned unquoted because ``%SCHEMA%`` is substituted
    into both identifier positions and single-quoted SQL literals such as
    ``SET search_path TO 'pg_catalog', '%SCHEMA%'``. Quoting it here
    would produce the literal ``'"public"'``, which names no schema.
    All supported schema names are plain lowercase identifiers.
    """
    raw = connection.exec_driver_sql("SHOW search_path").scalar()
    first = str(raw or "").split(",")[0].strip().strip('"')
    if not first or first.startswith("$"):
        raise ValueError(
            f"Cannot apply the schema objects: search_path {raw!r} does not "
            "pin a schema first. Connect with -c search_path=<schema>."
        )
    # * The name is substituted unquoted into identifiers and literals. A
    # * connection setting is operator-controlled, but the loader must not be
    # * the one place that trusts it.
    if not _SCHEMA_NAME_RE.fullmatch(first):
        raise ValueError(
            f"Cannot apply the schema objects: search_path entry {first!r} "
            "is not a plain schema identifier."
        )
    return first


def apply_schema(connection: Connection) -> None:
    """Create the views, functions, triggers, policies, and reference data.

    The statements are idempotent: the views and the functions are
    replaced, the triggers are dropped and recreated, the policies are
    replaced, and the reference data is inserted with an upsert.
    """
    schema = _schema_of(connection)
    existing = _existing_tables(connection, schema)
    for name in SCHEMA_FILES:
        statements = file_statements(name, schema)
        if name == "triggers.sql":
            statements = _drop_statements(name, schema, existing) + _created_statements(
                statements, existing
            )
        execute_statements(connection, statements)


def drop_schema(connection: Connection) -> None:
    """Remove the views, functions, and triggers of the schema.

    The views come first: they depend on the tables, and a table cannot
    be dropped while a view still reads it.
    """
    schema = _schema_of(connection)
    existing = _existing_tables(connection, schema)
    statements: list[str] = []
    for name in SCHEMA_FILES:
        statements.extend(_drop_statements(name, schema, existing))
    execute_statements(connection, statements)


def seed_statements(schema: str) -> list[str]:
    """Return the reference data statements of the given schema.

    The reference data is idempotent, so a caller can apply it again
    after it removed the rows it owns.
    """
    return file_statements("seed.sql", schema)


def _created_statements(statements: list[str], existing: set[str]) -> list[str]:
    """Skip CREATE TRIGGER statements whose target table does not exist yet.

    The SQL files are current while an early Alembic revision may run them
    against an older table set. Drops are already filtered by ``existing``;
    creates must use the same rule or a forward-referenced table aborts the
    whole reapply script before the deployment reaches the revision that
    introduces it.
    """
    kept: list[str] = []
    for statement in statements:
        match = _TRIGGER_PATTERN.search(statement)
        if match is not None:
            table = match.group(2).rsplit(".", 1)[-1].replace('"', "")
            if table not in existing:
                continue
        kept.append(statement)
    return kept


def _existing_tables(connection: Connection, schema: str) -> set[str]:
    """Return the tables the schema holds.

    A trigger can only be dropped from a table that exists, and the
    cleanup of a schema that was never built would fail on the first
    missing table.
    """
    rows = connection.execute(
        text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = :schema"
        ),
        {"schema": schema.strip('"')},
    ).scalars()
    return {str(name) for name in rows}


def _drop_statements(name: str, schema: str, existing: set[str]) -> list[str]:
    """Return the statements that remove the objects of one schema file.

    The names come from the file itself, so the objects that are
    dropped are the objects the file creates.
    """
    raw = read_schema_file(name)
    if name == "views.sql":
        views = [match.group(1) for match in _VIEW_PATTERN.finditer(raw)]
        return [
            f"DROP VIEW IF EXISTS {view.replace(SCHEMA_PLACEHOLDER, schema)} CASCADE"
            for view in views
        ]
    if name.startswith("functions/"):
        functions = [match.group(1) for match in _FUNCTION_PATTERN.finditer(raw)]
        return [
            f"DROP FUNCTION IF EXISTS "
            f"{function.replace(SCHEMA_PLACEHOLDER, schema)} CASCADE"
            for function in functions
        ]
    if name == "triggers.sql":
        triggers: list[str] = []
        for match in _TRIGGER_PATTERN.finditer(raw):
            trigger = match.group(1)
            raw_table = match.group(2).replace(SCHEMA_PLACEHOLDER, schema)
            # * _existing_tables reports unqualified names, so compare the
            # * table name after the schema qualifier instead of the
            # * qualified name.
            table = raw_table.rsplit(".", 1)[-1].replace('"', "")
            if table not in existing:
                continue
            triggers.append(f"DROP TRIGGER IF EXISTS {trigger} ON {raw_table} CASCADE")
        return triggers
    return []
