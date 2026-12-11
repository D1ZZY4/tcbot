# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Regression tests for newline-joined list render paths."""

from __future__ import annotations

from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from tcbot.modules.helper.rich.block import message_with_buttons, text_message


def test_promote_list_renders_one_request_per_rich_item() -> None:
    """A joined request list must become a rich list, not one folded line."""
    payload = text_message(
        "\n".join(
            [
                "<b>2 requests</b>",
                "- Alice <code>7</code> | @alice | ID: <code>r-1</code>",
                "- Bob <code>8</code> | none | ID: <code>r-2</code>",
            ]
        )
    )
    html = payload["html"]

    assert "<p><b>2 requests</b></p>" in html
    assert "<ul>" in html
    assert html.count("<li>") == 2
    assert "\n" not in html


def test_warnlist_renders_an_ordered_rich_list() -> None:
    """Numbered warnings must keep one item per line in the rich payload."""
    payload = text_message(
        "\n".join(
            [
                "<b>Ann</b> has 2/3 warnings:",
                "1. spam",
                "2. abuse",
            ]
        )
    )
    html = payload["html"]

    assert "<ol>" in html
    assert "<li>spam</li>" in html
    assert "<li>abuse</li>" in html
    assert "\n" not in html


def test_a_command_line_in_a_notice_stays_a_paragraph() -> None:
    """A transport fragment must not mistake a command row for a help table."""
    payload = text_message("<code>/tcdemote</code> <code>/tcd</code>\nnext line")
    html = payload["html"]

    assert "<table" not in html
    assert "<p><code>/tcdemote</code> <code>/tcd</code></p>" in html


def test_an_oversized_plain_notice_is_truncated_inside_the_rich_limit() -> None:
    """Telegram refuses rich HTML past its limit; the transport caps it."""
    text = "\n".join(f"line {i} " + "x" * 50 for i in range(2000))

    html = text_message(text)["html"]

    assert len(html) <= 30_000
    assert html.endswith("…</p>")
    assert html.count("<p>") == html.count("</p>")


def test_an_oversized_structured_fragment_cuts_at_a_block_boundary() -> None:
    """Structured markup keeps whole blocks when the transport truncates it."""
    text = "".join(f"<p>item {i} " + "y" * 100 + "</p>" for i in range(500))

    html = text_message(text)["html"]

    assert len(html) <= 30_010
    assert html.endswith("<p>…</p>")
    assert html.count("<p>") == html.count("</p>")


def test_truncation_closes_containers_left_open_by_the_cut() -> None:
    """An inner block ending must not leave its outer container unclosed."""
    text = (
        "<details><summary>s</summary>"
        + "".join(f"<p>item {i} " + "y" * 100 + "</p>" for i in range(500))
        + "</details>"
    )

    html = text_message(text)["html"]

    assert len(html) <= 30_000
    assert html.count("<details") == html.count("</details>")
    assert html.endswith("<p>…</p>")


def test_buttons_appended_to_a_capped_fragment_stay_inside_the_telegram_limit() -> None:
    """Button rows cannot push a capped fragment past the hard rich limit."""
    text = "\n".join(f"line {i} " + "x" * 50 for i in range(2000))
    markup = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"Button {row}", callback_data=f"b{row}")]
            for row in range(60)
        ]
    )

    html = message_with_buttons(text_message(text), markup)["html"]

    assert len(html) <= 32_768
    assert "<tg-button" in html
