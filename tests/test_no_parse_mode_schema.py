# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The broadcast persistence no longer carries a parse-mode remnant.

The rich transport owns every format decision, so no column, constraint,
or trigger clause may keep advertising the removed parse modes.
"""

from __future__ import annotations

from pathlib import Path

from tcbot.database.base import broadcast_campaigns

_SCHEMA_ROOT = Path(__file__).resolve().parents[1] / "tcbot" / "database" / "schema"


def test_broadcast_campaigns_has_no_parse_mode_column() -> None:
    """The table definition no longer declares the removed column."""
    assert "parse_mode" not in broadcast_campaigns.c


def test_broadcast_campaign_guard_has_no_parse_mode_clause() -> None:
    """The schema trigger no longer compares the removed column.

    The remaining immutability clauses stay, so a campaign still cannot
    change its content after leaving draft.
    """
    sql = (Path(_SCHEMA_ROOT) / "functions" / "automation.sql").read_text(
        encoding="utf-8"
    )
    start = sql.index("guard_broadcast_campaign")
    end = sql.index("$$;", start)
    guard = sql[start:end]
    assert "parse_mode" not in guard
    assert "NEW.message_text IS DISTINCT FROM OLD.message_text" in guard
    assert "NEW.message_payload IS DISTINCT FROM OLD.message_payload" in guard


def test_no_parse_mode_remains_anywhere_in_the_schema_sql() -> None:
    """The whole schema corpus is free of parse-mode references."""
    offenders: list[str] = []
    for path in (_SCHEMA_ROOT / "functions").glob("*.sql"):
        text = path.read_text(encoding="utf-8")
        if "parse_mode" in text:
            offenders.append(path.name)
    assert not offenders, "parse_mode references remain in: " + ", ".join(offenders)
