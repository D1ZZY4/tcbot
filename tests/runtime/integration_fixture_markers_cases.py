# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Integration fixtures keep service-backed tests out of local runs."""

from __future__ import annotations

from tests.postgres_support import external_fixture_groups


def test_integration_fixtures_get_their_markers() -> None:
    """The Redis fixture must be auto-marked like the shared database fixture."""
    assert external_fixture_groups(["postgres_db"]) == ("postgres",)
    assert external_fixture_groups(["clean_postgres_db"]) == ("postgres",)
    assert external_fixture_groups(["redis_server"]) == ("redis",)
    assert external_fixture_groups(["postgres_url", "redis_server"]) == (
        "postgres",
        "redis",
    )
    assert external_fixture_groups([]) == ()
