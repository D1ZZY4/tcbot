# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs
# © Copyright 2026 putraaxzy

"""/spy membership classification."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from pyrogram.enums import ChatMemberStatus
from pyrogram.errors import ChatAdminRequired, UserNotParticipant

from tcbot.modules import spy


def _member(status: ChatMemberStatus, *, is_member: bool = True) -> Any:
    return SimpleNamespace(status=status, is_member=is_member)


@pytest.mark.parametrize(
    ("status", "is_member", "expected"),
    [
        (ChatMemberStatus.OWNER, True, True),
        (ChatMemberStatus.ADMINISTRATOR, True, True),
        (ChatMemberStatus.MEMBER, True, True),
        (ChatMemberStatus.RESTRICTED, True, True),
        (ChatMemberStatus.RESTRICTED, False, False),
        (ChatMemberStatus.LEFT, False, False),
        (ChatMemberStatus.BANNED, False, False),
    ],
)
def test_presence(status: ChatMemberStatus, *, is_member: bool, expected: bool) -> None:
    """Only members currently inside the chat count."""
    assert spy.is_present(_member(status, is_member=is_member)) is expected


def test_memberships_splits_found_absent_and_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A not-participant refusal is absent, any other failure is unchecked."""
    groups = [
        {"chat_id": -1, "title": "In"},
        {"chat_id": -2, "title": "Left"},
        {"chat_id": -3, "title": "Never"},
        {"chat_id": -4, "title": "Broken"},
    ]
    answers: dict[int, object] = {
        -1: _member(ChatMemberStatus.MEMBER),
        -2: _member(ChatMemberStatus.LEFT, is_member=False),
        -3: UserNotParticipant(),
        -4: ChatAdminRequired(),
    }

    async def _active() -> list[dict[str, object]]:
        return groups

    class _Bot:
        async def get_chat_member(self, chat_id: int, _user_id: int) -> object:
            answer = answers[chat_id]
            if isinstance(answer, BaseException):
                raise answer
            return answer

    monkeypatch.setattr(spy.db.groups_db, "active_groups", _active)
    monkeypatch.setattr(spy, "cfg", SimpleNamespace(main_group=0))

    found, total, unchecked = asyncio.run(spy.memberships(_Bot(), 7))  # type: ignore[arg-type]

    assert [g["title"] for g in found] == ["In"]
    assert total == 4
    assert unchecked == 1


def test_cmd_spy_renders_found_groups_and_unchecked_footer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Staff get the header, the group list, and the unchecked count."""
    sent: list[str] = []
    media: list[object] = []

    async def _reply(_msg: object, text: str, **kwargs: object) -> None:
        sent.append(text)
        media.append(kwargs.get("media"))

    async def _photo(_bot: object, _uid: int) -> object:
        return "avatar"

    async def _access(_uid: object, **_kwargs: object) -> object:
        return spy.StaffAccess.ALLOWED

    async def _locale(_ctx: object) -> str:
        return "en-US"

    async def _target(*_args: object, **_kwargs: object) -> tuple[int, str]:
        return 7, "Alice"

    async def _memberships(_bot: object, _uid: int) -> tuple[list[Any], int, int]:
        return (
            [{"chat_id": -1, "title": "Dev <Room>"}, {"chat_id": -2, "title": ""}],
            5,
            1,
        )

    monkeypatch.setattr(spy, "reply_rich", _reply)
    monkeypatch.setattr(spy.guards, "staff_access", _access)
    monkeypatch.setattr(spy, "locale_for_update", _locale)
    monkeypatch.setattr(spy.extraction, "extract_target", _target)
    monkeypatch.setattr(spy, "memberships", _memberships)
    monkeypatch.setattr(spy, "profile_photo", _photo)

    ctx = SimpleNamespace(
        effective_message=SimpleNamespace(text="/spy 7"),
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=1),
        bot=None,
        update_id=1,
        callback_query=None,
    )
    asyncio.run(spy.cmd_spy(ctx))  # type: ignore[arg-type]

    (text,) = sent
    assert text.startswith('<img src="tg://photo?id=pp"/>')
    assert media == [["avatar"]]
    assert "Dev &lt;Room&gt;" in text
    assert "<code>-2</code>" in text
    assert "2 of 5" in text
    assert "<footer>1 group(s) could not be checked.</footer>" in text


def test_cmd_spy_fetches_the_avatar_alongside_memberships(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Memberships wait on the avatar gate, so only concurrency completes."""
    sent: list[str] = []
    media: list[object] = []

    async def _reply(_msg: object, text: str, **kwargs: object) -> None:
        sent.append(text)
        media.append(kwargs.get("media"))

    async def _run() -> None:
        gate = asyncio.Event()

        async def _photo(_bot: object, _uid: int) -> object:
            gate.set()
            return "avatar"

        async def _memberships(_bot: object, _uid: int) -> tuple[list[Any], int, int]:
            await asyncio.wait_for(gate.wait(), timeout=2)
            return ([{"chat_id": -1, "title": "Dev"}], 1, 0)

        async def _access(_uid: object, **_kwargs: object) -> object:
            return spy.StaffAccess.ALLOWED

        async def _locale(_ctx: object) -> str:
            return "en-US"

        async def _target(*_args: object, **_kwargs: object) -> tuple[int, str]:
            return 7, "Alice"

        monkeypatch.setattr(spy, "reply_rich", _reply)
        monkeypatch.setattr(spy.guards, "staff_access", _access)
        monkeypatch.setattr(spy, "locale_for_update", _locale)
        monkeypatch.setattr(spy.extraction, "extract_target", _target)
        monkeypatch.setattr(spy, "memberships", _memberships)
        monkeypatch.setattr(spy, "profile_photo", _photo)

        ctx = SimpleNamespace(
            effective_message=SimpleNamespace(text="/spy 7"),
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=1),
            bot=None,
            update_id=1,
            callback_query=None,
        )
        await spy.cmd_spy(ctx)  # type: ignore[arg-type]

    asyncio.run(_run())

    assert media == [["avatar"]]
    assert "1 of 1" in sent[0]
