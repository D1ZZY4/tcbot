# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""A queued ban with failed groups ships the reason to the error channel."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from tcbot import database as db
from tcbot.modules.helper import guards
from tcbot.modules.helper.pipelines import ban_executor
from tcbot.utils.time_and_date import utc_now
from tcbot.workers.enforcement import core as enforcement
from tcbot.workers.enforcement import reporting


class _Log:
    def __init__(self) -> None:
        self.errors: list[tuple[str, dict[str, Any]]] = []
        self.warnings: list[str] = []

    def debug(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def info(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def warning(self, msg: str, *args: Any, **_kwargs: Any) -> None:
        self.warnings.append(msg % args if args else msg)

    def exception(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def error(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self.errors.append((msg % args if args else msg, kwargs))


class _Bot:
    username = "testbot"


def _meta() -> dict[str, Any]:
    return {
        "ban_target_id": 33,
        "ban_target_fname": "Target",
        "ban_reason": "spam",
        "ban_admin_id": 44,
        "ban_admin_fname": "Mod",
        "ban_prompt_msg_id": 0,
        "ban_prompt_chat_id": 0,
        "ban_locale": "en-US",
    }


@pytest.mark.asyncio
async def test_a_reban_with_a_failed_upload_writes_no_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A re-ban must not silently carry old proof when the new upload fails."""

    async def _refusal(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _groups() -> list[dict[str, Any]]:
        return []

    async def _locale(*_args: Any, **_kwargs: Any) -> str:
        return "en-US"

    async def _existing(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "ban_id": "ban00000001",
            "proof_message_id": 5,
            "timestamp": utc_now(),
        }

    async def _identity(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(username="testbot")

    async def _failed_upload(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(
            message_id=0,
            link="",
            expected_item_count=0,
            items=[],
            landed=False,
            documents=list,
        )

    edits: list[object] = []

    async def _edit(*_args: Any, **_kwargs: Any) -> Any:
        edits.append(_kwargs.get("text") or _args[3])
        return None

    recorded: list[object] = []

    async def _record(*_args: Any, **_kwargs: Any) -> Any:
        recorded.append(_args)
        return 0, True, "ban00000001", 1

    monkeypatch.setattr(guards, "enforcement_refusal", _refusal)
    monkeypatch.setattr(db.groups_db, "active_groups", _groups)
    monkeypatch.setattr(ban_executor, "locale_for_user", _locale)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _existing)
    monkeypatch.setattr(ban_executor, "bot_identity", _identity)
    monkeypatch.setattr(ban_executor, "upload_proof_media", _failed_upload)
    monkeypatch.setattr(ban_executor, "safe_edit_message", _edit)
    monkeypatch.setattr(ban_executor, "execute_ban_record", _record)

    meta = _meta()
    meta["ban_prompt_chat_id"] = -100
    meta["ban_prompt_msg_id"] = 77

    await ban_executor.execute_ban(_Bot(), [], meta)  # type: ignore[arg-type]

    assert recorded == []
    assert len(edits) == 1
    assert "proof media could not be uploaded" in str(edits[0])


@pytest.mark.asyncio
async def test_a_partial_enforcement_reports_its_actual_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _Log()
    monkeypatch.setattr(ban_executor, "log", log)
    # * The shared runner owns the operator-facing partial-failure report.
    monkeypatch.setattr(enforcement, "log", log)
    monkeypatch.setattr(reporting, "log", log)

    async def _refusal(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _groups() -> list[dict[str, Any]]:
        return [{"chat_id": -100}, {"chat_id": -200}]

    async def _none(*_args: Any, **_kwargs: Any) -> Any:
        return None

    async def _identity(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(username="testbot")

    async def _upload(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(
            message_id=5,
            link="https://t.me/c/1/5",
            expected_item_count=0,
            items=[],
            landed=True,
            documents=list,
        )

    async def _record(*_args: Any, **_kwargs: Any) -> tuple[int, bool, str, int, str]:
        return 7, True, "ban00000001", 23, ""

    async def _report(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"id": 23}

    def _failed_targets(_report: Any) -> list[dict[str, Any]]:
        return [
            {
                "chat_id": -100,
                "title": "Group",
                "last_error_detail": "CHAT_ADMIN_REQUIRED",
            }
        ]

    def _outcome(_report: Any, _total: int) -> Any:
        return SimpleNamespace(total=2, applied=1, failed=1, pending=0)

    monkeypatch.setattr(guards, "enforcement_refusal", _refusal)
    monkeypatch.setattr(db.groups_db, "active_groups", _groups)
    monkeypatch.setattr(ban_executor, "locale_for_user", _none)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _none)
    monkeypatch.setattr(ban_executor, "bot_identity", _identity)
    monkeypatch.setattr(ban_executor, "upload_proof_media", _upload)
    monkeypatch.setattr(ban_executor, "demote_before_enforcement", _refusal)
    # * The post-demote verify read must land on "no role" here; a failed
    # * read now aborts fail-closed before the record write.
    monkeypatch.setattr(db.users_roles, "get_effective_role", _none)
    monkeypatch.setattr(ban_executor, "execute_ban_record", _record)
    monkeypatch.setattr(enforcement, "deliver_queued_run", _none)
    monkeypatch.setattr(db.moderation_delivery, "run_report", _report)
    monkeypatch.setattr(
        db.moderation_delivery_report, "failed_report_targets", _failed_targets
    )
    monkeypatch.setattr(db.moderation_delivery_report, "delivery_outcome", _outcome)
    monkeypatch.setattr(db.users_cache, "upsert_user", _none)
    monkeypatch.setattr(ban_executor, "send_text", _none)

    await ban_executor.execute_ban(_Bot(), [], _meta())  # type: ignore[arg-type]

    # * A missing right is an expected group outcome: visible as a warning,
    # * with the stored refusal in the text, never an operator error incident.
    assert log.errors == []
    refusals = [line for line in log.warnings if "left 1/2 group" in line]
    assert len(refusals) == 1
    assert "CHAT_ADMIN_REQUIRED" in refusals[0]


@pytest.mark.asyncio
async def test_a_failed_demote_verify_read_aborts_before_the_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient verify-read failure must not file a ban past a surviving role."""

    async def _refusal(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _groups() -> list[dict[str, Any]]:
        return [{"chat_id": -100}]

    async def _none(*_args: Any, **_kwargs: Any) -> Any:
        return None

    async def _identity(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(username="testbot")

    async def _upload(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(
            message_id=5,
            link="https://t.me/c/1/5",
            expected_item_count=0,
            items=[],
            landed=True,
            documents=list,
        )

    async def _verify_fails(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("role store blip")

    edits: list[object] = []

    async def _edit(*_args: Any, **_kwargs: Any) -> Any:
        edits.append(_args[3] if len(_args) > 3 else _kwargs.get("text"))
        return None

    recorded: list[object] = []

    async def _record(*_args: Any, **_kwargs: Any) -> Any:
        recorded.append(_args)
        return 0, True, "ban00000001", 1, ""

    monkeypatch.setattr(guards, "enforcement_refusal", _refusal)
    monkeypatch.setattr(db.groups_db, "active_groups", _groups)
    monkeypatch.setattr(ban_executor, "locale_for_user", _none)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _none)
    monkeypatch.setattr(ban_executor, "bot_identity", _identity)
    monkeypatch.setattr(ban_executor, "upload_proof_media", _upload)
    monkeypatch.setattr(ban_executor, "demote_before_enforcement", _refusal)
    monkeypatch.setattr(db.users_roles, "get_effective_role", _verify_fails)
    monkeypatch.setattr(ban_executor, "safe_edit_message", _edit)
    monkeypatch.setattr(ban_executor, "execute_ban_record", _record)

    meta = _meta()
    meta["ban_prompt_chat_id"] = -100
    meta["ban_prompt_msg_id"] = 77

    await ban_executor.execute_ban(_Bot(), [], meta)  # type: ignore[arg-type]

    assert recorded == []
    assert len(edits) == 1
