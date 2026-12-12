# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Rose export import: parsing, dedupe, and no-overwrite application."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

from tcbot.database import engine as engine_module
from tcbot.database.base import moderation_actions
from tests.postgres_support import reset_community, seed_chats, seed_users

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "import_rose_bans.py"


def _load_importer() -> ModuleType:
    spec = importlib.util.spec_from_file_location("tcbot_import_rose_bans", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # * Dataclass processing resolves sys.modules[cls.__module__].
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_plan_import_validates_and_dedupes_rows(tmp_path: Path) -> None:
    """Chat ids, protected ids, duplicates, and bad usernames are handled."""
    importer = _load_importer()
    source = tmp_path / "fbanned_users.csv"
    source.write_text(
        "id,firstname,lastname,username,reason\n"
        "123456789,Ann,Lee,ann_lee,[cheat](https://t.me/example/1) and spam\n"
        "123456789,Ann,Lee,ann_lee,duplicate row\n"
        "-1001234567890,,,,a channel id, not a user\n"
        "777000,,,,service account\n"
        "42,,,,too small\n"
        "987654321,Bob,,bad name!,plain reason\n",
        encoding="utf-8",
    )

    plan = importer.plan_import(source)

    assert [row.user_id for row in plan.rows] == [123456789, 987654321]
    assert plan.rows[0].reason == "cheat https://t.me/example/1 and spam"
    assert plan.rows[0].username == "ann_lee"
    assert plan.rows[1].username is None
    assert plan.skipped["duplicate_in_file"] == 1
    assert plan.skipped["chat_or_nonpositive_id"] == 1
    assert plan.skipped["protected_id"] == 1
    assert plan.skipped["id_too_small"] == 1


@pytest.mark.postgres
async def test_apply_import_files_automated_bans_once(postgres_db: str) -> None:
    """Imported bans land automated with a tcbot ban id, exactly once."""
    importer = _load_importer()
    await reset_community()
    await seed_users(1, 123456789)
    await seed_chats(5)
    rows = [
        importer.RoseRow(
            user_id=123456789,
            first_name="Ann",
            last_name="Lee",
            username="ann_lee",
            reason="cheat https://t.me/example/1",
        )
    ]

    imported, skipped = await importer.apply_import(
        rows, actor_id=1, enforcement_chat_ids=[5]
    )
    assert skipped == 0
    assert len(imported) == 1
    assert imported[0][0] == 123456789
    assert imported[0][1]

    stored = await engine_module.fetch_one(
        moderation_actions.select().where(
            moderation_actions.c.target_user_id == 123456789
        )
    )
    assert stored is not None
    assert stored["status"] == "active"
    assert stored["action_origin"] == "automated"
    assert stored["external_ref"] == imported[0][1]

    again, skipped_again = await importer.apply_import(
        rows, actor_id=1, enforcement_chat_ids=[5]
    )
    assert again == []
    assert skipped_again == 1
    await reset_community()
