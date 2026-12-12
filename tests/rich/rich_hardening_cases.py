# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Rich hardening: escaped fallbacks, the hard cap, and mention degrade."""

from __future__ import annotations

import pytest

from tcbot.modules.helper import ban_info
from tcbot.modules.helper.rich import block as rich_block


def test_ban_date_fallback_is_escaped_for_raw_cells(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A metacharacter-bearing translation cannot enter a raw cell bare."""
    monkeypatch.setattr(ban_info, "t", lambda *args, **kwargs: "Unknown & <pending>")

    assert ban_info.ban_date_text({}, "en-US") == "Unknown &amp; &lt;pending&gt;"
    assert ban_info.ban_time_text({}, "en-US") == "Unknown &amp; &lt;pending&gt;"


def test_input_rich_enforces_the_hard_character_cap() -> None:
    """A direct html_message payload without buttons is capped at conversion."""
    payload = rich_block.html_message("<p>" + "x" * 40_000 + "</p>")

    converted = rich_block.input_rich(payload)

    assert len(converted.html) <= rich_block._RICH_HTML_HARD_MAX_CHARS


def test_degraded_mention_label_is_separated_from_the_surviving_row() -> None:
    """The rescued label must not fuse with the surviving button row."""
    html = (
        '<tg-button-row><tg-button type="url" url="tg://user?id=42">Ann</tg-button>'
        '<tg-button type="callback" callback_data="check:x">Go</tg-button>'
        "</tg-button-row>"
    )
    payload = rich_block.html_message(html)

    degraded = rich_block.degrade_mention_buttons(payload)

    assert degraded is not None
    assert "Ann\n<tg-button-row>" in degraded["html"]
