# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Presentation regressions: escaping, grid shape, and unknown-name fallbacks."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tcbot import database as db
from tcbot.database.documents import BanDoc
from tcbot.modules import bans
from tcbot.modules.helper import ban_info
from tcbot.modules.helper.ban_info import build_ban_detail
from tcbot.modules.helper.context import Ctx
from tcbot.modules.helper.identity import display_label, display_ref
from tcbot.modules.helper.logs.promotions import promote_request_log
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.menus.check import Check
from tcbot.modules.helper.menus.check import profile as check_profile
from tcbot.modules.helper.menus.check.common import reason_markup
from tcbot.modules.helper.rich.block import degrade_mention_buttons
from tcbot.modules.helper.rich.button import buttons_from_markup
from tcbot.modules.helper.rich.table import table, table_cell
from tcbot.utils.i18n import t


def test_outcome_card_escapes_labels_and_keeps_trusted_values() -> None:
    """A translated label is plain text; a rendered value stays rich markup."""
    text = replies.outcome_card("Summary", [("A & B", "<b>value</b>")])
    assert "<td>A &amp; B</td><td><b>value</b></td>" in text
    assert "<td>A & B</td>" not in text
    assert "&amp;amp;" not in text


def test_a_numeric_placeholder_is_never_a_person_name() -> None:
    """A prompt or outcome must not label a user with their numeric id."""
    rendered = display_ref(42, "42", locale="en-US")

    assert ">Unknown user</tg-button>" in rendered
    assert ">42</tg-button>" not in rendered
    assert display_label("42", "en-US") == "Unknown user"
    assert display_label("Alice", "en-US") == "Alice"


def test_a_blank_reason_uses_the_no_reason_fallback() -> None:
    """An empty stored reason is missing, not an empty italic cell."""
    fallback = t("checking.events.no_reason", "en-US")

    assert reason_markup(None, "en-US") == fallback
    assert reason_markup("", "en-US") == fallback
    assert reason_markup("   \n\t ", "en-US") == fallback
    assert "<i>spam now</i>" in reason_markup("  spam\nnow  ", "en-US")


def test_ban_detail_labels_are_bolded_without_double_escaping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A catalog label must reach bold() unescaped, like every other header."""
    real_t = ban_info.t

    def _label(key: str, locale: str | None = None, **kwargs: Any) -> str:
        if key.startswith("checking.ban_info.table."):
            return "A & B"
        return real_t(key, locale, **kwargs)

    async def _mention(_uid: int) -> tuple[str, None]:
        return "", None

    monkeypatch.setattr(ban_info, "t", _label)
    monkeypatch.setattr(db.users_cache, "get_user_mention_data", _mention)
    ban = cast("BanDoc", {"target_user_id": 42, "actor_user_id": 7, "ban_id": "abc"})

    text, _link = asyncio.run(build_ban_detail(ban, "Target", "en-US"))

    assert "<b>A &amp; B</b>" in text
    assert "&amp;amp;" not in text


def test_profile_lookup_failure_shows_the_unknown_label_not_the_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed profile read must not turn the numeric id into a nickname."""

    async def _boom(_bot: object, _target_id: int) -> tuple[str, None]:
        raise RuntimeError("db blip")

    async def _role_meta(_uid: int) -> tuple[None, None, None]:
        return None, None, None

    async def _none(*_args: object, **_kwargs: object) -> None:
        return None

    async def _zero(*_args: object, **_kwargs: object) -> int:
        return 0

    async def _no_groups(*_args: object, **_kwargs: object) -> list[Any]:
        return []

    async def _first_name(_uid: int, fallback: str) -> str:
        return fallback

    monkeypatch.setattr(check_profile, "resolve_user_info", _boom)
    monkeypatch.setattr(db.users_cache, "get_first_name", _first_name)
    monkeypatch.setattr(db.users_roles, "role_meta", _role_meta)
    monkeypatch.setattr(db.bans_db, "get_active_ban", _none)
    monkeypatch.setattr(db.mutes_db, "get_active_mute", _none)
    monkeypatch.setattr(db.bans_db, "user_ban_count", _zero)
    monkeypatch.setattr(db.bans_db, "user_appeal_count", _zero)
    monkeypatch.setattr(db.warns_db, "user_total_warns", _zero)
    monkeypatch.setattr(db.warns_db, "user_warn_groups", _no_groups)
    monkeypatch.setattr(db.kicks_db, "user_kick_count", _zero)
    monkeypatch.setattr(db.mutes_db, "user_mute_count", _zero)

    text, _markup = asyncio.run(
        Check.profile(object(), 42, locale="en-US")  # type: ignore[arg-type]
    )

    assert "Unknown user" in text
    assert ">42</tg-button>" not in text


def test_a_ragged_table_is_rejected_before_it_reaches_telegram() -> None:
    """Every data row has to fill the same grid width as the header."""
    with pytest.raises(ValueError, match="span 2 columns"):
        table(["A", "B"], [["x"]])
    with pytest.raises(ValueError, match="span 2 columns"):
        table([], [["a", "b"], ["c"]])


def test_a_rowspan_table_is_left_to_the_caller() -> None:
    """A rowspan grid cannot be checked by summing one row."""
    html = table([], [[table_cell("X", rowspan=2), "a"], ["b"]])
    assert '<td rowspan="2">X</td>' in html


def test_table_headers_are_escaped_even_when_cells_are_raw() -> None:
    """A catalog header is plain text; raw data cells must not expose it."""
    html = table(["A & B"], [["<b>value</b>"]], raw_cells=True)
    assert "<th>A &amp; B</th>" in html
    assert "<td><b>value</b></td>" in html


def test_table_raw_header_markup_is_explicit() -> None:
    """Trusted header markup is opt-in, never a side effect of raw cells."""
    html = table([table_cell("<b>Header</b>", raw=True)], [["value"]])
    assert "<th><b>Header</b></th>" in html


def test_an_empty_button_label_drops_the_keyboard() -> None:
    """An empty label cannot become a valid rich button."""
    markup = {"inline_keyboard": [[{"text": "", "callback_data": "x"}]]}
    assert buttons_from_markup(markup) is None


def test_promotion_decision_card_is_rebuilt_and_escaped() -> None:
    """The decided card keeps its structure and escapes the reviewer's name."""
    base = promote_request_log(7, "Target", "target", "req-1")
    assert "<code>req-1</code>" in base
    assert "Approved" not in base

    decided = promote_request_log(
        7,
        "Target",
        "target",
        "req-1",
        decision="Approved",
        decided_by_id=99,
        decided_by_fname="Staff <b>Lead</b>",
        requested_at=datetime(2026, 1, 2, tzinfo=UTC),
    )
    assert "Approved" in decided
    assert "<code>99</code>" in decided
    assert "Staff &lt;b&gt;Lead&lt;/b&gt;" in decided
    assert "Staff <b>Lead</b>" not in decided
    assert "02-01-2026" in decided


def test_a_promotion_decision_never_uses_a_numeric_placeholder_as_a_name() -> None:
    """A stored numeric fallback is an ID, not the reviewer's nickname."""
    decided = promote_request_log(
        7,
        "Target",
        "target",
        "req-1",
        decision="Approved",
        decided_by_id=99,
        decided_by_fname="99",
    )

    assert ">Unknown user</tg-button>" in decided
    assert ">99</tg-button>" not in decided


def test_a_ban_confirmation_prompt_never_labels_a_user_with_their_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The re-ban card uses the localized unknown label, not the numeric id."""
    sent: list[str] = []

    async def _reply(_msg: object, text: str, **_kwargs: Any) -> object:
        sent.append(text)
        return SimpleNamespace(id=7)

    monkeypatch.setattr(bans, "reply_rich_result", _reply)
    ctx = Ctx(client=cast("Any", None), user_data={})
    msg = SimpleNamespace(chat=SimpleNamespace(id=-1001))

    result = asyncio.run(
        bans._ask_update_confirm(
            ctx,  # type: ignore[arg-type]
            msg,  # type: ignore[arg-type]
            42,
            "",
            "spam",
            {"ban_id": "ban-1"},  # type: ignore[arg-type]
            "en-US",
        )
    )

    assert result == bans.WAITING_UPDATE_CONFIRM
    assert len(sent) == 1
    assert "Unknown user" in sent[0]
    assert ">42</tg-button>" not in sent[0]


def test_refused_mention_leaves_no_text_inside_a_button_row() -> None:
    """A degraded mention becomes plain text, never a text-only button row."""
    payload = {
        "html": (
            '<tg-button-row><tg-button type="url" '
            'url="tg://user?id=42">Ann</tg-button></tg-button-row>'
            "<p>after</p>"
        )
    }
    degraded = degrade_mention_buttons(payload)

    assert degraded is not None
    assert "<tg-button-row>" not in degraded["html"]
    assert "Ann" in degraded["html"]


def test_refused_username_mention_degrades_to_its_label() -> None:
    """A refused https://t.me button degrades like a tg:// mention button."""
    payload = {
        "html": (
            '<tg-button-row><tg-button type="url" '
            'url="https://t.me/ann_example">Ann</tg-button></tg-button-row>'
            "<p>after</p>"
        )
    }
    degraded = degrade_mention_buttons(payload)

    assert degraded is not None
    assert "<tg-button-row>" not in degraded["html"]
    assert "https://t.me/ann_example" not in degraded["html"]
    assert "Ann" in degraded["html"]


def test_refused_mention_keeps_other_buttons_and_moves_the_label_out() -> None:
    """A mixed row keeps its button and carries the degraded label outside."""
    payload = {
        "html": (
            '<tg-button-row><tg-button type="url" '
            'url="tg://user?id=42">Ann</tg-button>'
            '<tg-button type="callback_data" data="go">Go</tg-button>'
            "</tg-button-row>"
        )
    }
    degraded = degrade_mention_buttons(payload)

    assert degraded is not None
    html = degraded["html"]
    assert "Ann" in html
    assert 'data="go"' in html
    row = html.split("<tg-button-row>", 1)[1].split("</tg-button-row>", 1)[0]
    assert "Ann" not in row
