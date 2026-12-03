# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Regression tests for newline-joined list render paths."""

from __future__ import annotations

from tcbot.modules.helper.rich.block import text_message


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
