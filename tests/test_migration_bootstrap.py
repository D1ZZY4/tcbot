# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""A schema bootstrapped outside Alembic must still boot the bot.

A database created from the declared metadata carries every table but no
``alembic_version`` row, so the first migration would try to create the
tables again and the bot would crash-loop on boot with a duplicate-table
error. The migration environment stamps the head revision in that case:
the schema already has the head shape, and replaying the legacy import
from the base revision would fail against tables that no longer exist.

A database that is empty, or that carries only part of the schema, must
not be stamped: a partial schema has to fail loudly in the migration.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Index

from tcbot.database import migrations
from tcbot.database.base import metadata

if TYPE_CHECKING:
    from collections.abc import Iterator


class _FakeMigrationContext:
    """Migration-context double recording the stamp."""

    def __init__(self, heads: tuple[str, ...]) -> None:
        self._heads = heads
        self.stamped: list[str] = []

    def get_current_heads(self) -> tuple[str, ...]:
        return self._heads

    def stamp(self, scripts: Any, revision: str) -> None:
        self.stamped.append(revision)


class _FakeScripts:
    """Script-directory double exposing the real single head revision.

    Deriving the head from the checked-in Alembic scripts keeps this test
    meaningful when a new revision is added: a hardcoded value would keep
    passing while production stamped an obsolete revision.
    """

    def get_heads(self) -> list[str]:
        root = Path(__file__).resolve().parent.parent
        scripts = ScriptDirectory.from_config(Config(str(root / "alembic.ini")))
        return list(scripts.get_heads())


def _patch_inspector(
    monkeypatch: pytest.MonkeyPatch,
    tables: set[str],
    *,
    drop_columns: dict[str, set[str]] | None = None,
) -> None:
    dropped = drop_columns or {}

    class _Inspector:
        def get_table_names(self, schema: str | None = None) -> list[str]:
            _ = schema
            return sorted(tables)

        def get_columns(
            self, table_name: str, schema: str | None = None
        ) -> list[dict[str, str]]:
            _ = schema
            return [
                {"name": column.key}
                for column in metadata.tables[table_name].columns
                if column.key not in dropped.get(table_name, set())
            ]

    monkeypatch.setattr(migrations, "inspect", lambda _connection: _Inspector())


def _declared() -> set[str]:
    return set(metadata.tables)


@pytest.fixture(autouse=True)
def _schema_applied(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[object]]:
    """Record schema-object installation without touching a database."""
    applied: list[object] = []
    monkeypatch.setattr(
        migrations, "apply_schema", lambda connection: applied.append(connection)
    )
    yield applied


def test_a_bootstrapped_schema_is_stamped_at_the_head_revision(
    monkeypatch: pytest.MonkeyPatch, _schema_applied: list[object]
) -> None:
    """Every declared table present and no version row: stamp the head."""
    _patch_inspector(monkeypatch, _declared())
    created: list[str | None] = []
    monkeypatch.setattr(
        Index,
        "create",
        lambda self, bind=None, checkfirst=False: created.append(self.name),
    )
    context = _FakeMigrationContext(heads=())
    connection = object()

    migrations.stamp_bootstrap_schema(
        context, connection, _FakeScripts(), schema="public"
    )  # type: ignore[arg-type]

    assert context.stamped == _FakeScripts().get_heads()
    assert _schema_applied == [connection]
    assert created


def test_the_legacy_index_migration_skips_a_bootstrapped_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A metadata-built schema has no member_cache, so 0002 must be a no-op."""
    path = Path(__file__).resolve().parent.parent / "alembic/versions/0002.py"
    spec = importlib.util.spec_from_file_location("legacy_0002", path)
    assert spec is not None and spec.loader is not None
    legacy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(legacy)

    created: list[tuple[Any, ...]] = []

    class _Op:
        def get_bind(self) -> object:
            return object()

        def create_index(self, *args: Any, **_kwargs: Any) -> None:
            created.append(args)

    class _Inspector:
        def __init__(self, _bind: object) -> None:
            pass

        def has_table(self, name: str) -> bool:
            return name == "member_cache" and False

    monkeypatch.setattr(legacy.sa, "inspect", lambda bind: _Inspector(bind))
    monkeypatch.setattr(legacy, "op", _Op())

    legacy.upgrade()

    assert created == []


def test_a_stamped_database_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, _schema_applied: list[object]
) -> None:
    """A version row means the migration owns the schema."""
    _patch_inspector(monkeypatch, _declared())
    context = _FakeMigrationContext(heads=("0002",))

    migrations.stamp_bootstrap_schema(
        context, object(), _FakeScripts(), schema="public"
    )  # type: ignore[arg-type]

    assert context.stamped == []
    assert _schema_applied == []


def test_a_schema_missing_a_column_is_not_stamped(
    monkeypatch: pytest.MonkeyPatch, _schema_applied: list[object]
) -> None:
    """Every table present but one column short: not the head shape."""
    _patch_inspector(
        monkeypatch,
        _declared(),
        drop_columns={"moderation_actions": {"expires_at"}},
    )
    context = _FakeMigrationContext(heads=())

    migrations.stamp_bootstrap_schema(
        context, object(), _FakeScripts(), schema="public"
    )  # type: ignore[arg-type]

    assert context.stamped == []
    assert _schema_applied == []


def test_a_partial_schema_is_not_stamped(
    monkeypatch: pytest.MonkeyPatch, _schema_applied: list[object]
) -> None:
    """A half-built schema must fail in the migration, not be stamped."""
    declared = _declared()
    _patch_inspector(monkeypatch, declared - {"moderation_actions"})
    context = _FakeMigrationContext(heads=())

    migrations.stamp_bootstrap_schema(
        context, object(), _FakeScripts(), schema="public"
    )  # type: ignore[arg-type]

    assert context.stamped == []
    assert _schema_applied == []


def test_an_empty_database_is_not_stamped(
    monkeypatch: pytest.MonkeyPatch, _schema_applied: list[object]
) -> None:
    """An empty database is the normal fresh-deployment case."""
    _patch_inspector(monkeypatch, set())
    context = _FakeMigrationContext(heads=())

    migrations.stamp_bootstrap_schema(
        context, object(), _FakeScripts(), schema="public"
    )  # type: ignore[arg-type]

    assert context.stamped == []
    assert _schema_applied == []
