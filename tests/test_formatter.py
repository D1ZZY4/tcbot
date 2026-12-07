# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Rich HTML escaping and entity shapes used by catalog rendering."""

from __future__ import annotations

from tcbot.modules.helper.rich.button import (
    is_valid_username,
)
from tcbot.modules.helper.rich.button import (
    mention_button as user_ref,
)
from tcbot.modules.helper.rich.formats import code, pre
from tcbot.modules.helper.rich.link import link
from tcbot.modules.helper.rich.list import bullet_list
from tcbot.modules.helper.rich.style import bold, italic, strike, underline
from tcbot.utils.text import esc


def test_esc_escapes_html_metacharacters() -> None:
    assert esc('<b>&"') == "&lt;b&gt;&amp;&quot;"
    assert esc("plain. text! (with) - dashes -") == "plain. text! (with) - dashes -"
    assert esc("") == ""


def test_bold_wraps_and_escapes() -> None:
    assert bold("hi") == "<b>hi</b>"
    assert bold("a<b") == "<b>a&lt;b</b>"
    assert bold("") == ""


def test_italic_wraps_and_escapes() -> None:
    assert italic("hi") == "<i>hi</i>"
    assert italic("Tall_12") == "<i>Tall_12</i>"
    assert italic("") == ""


def test_code_keeps_inner_text_literal() -> None:
    assert code("a_b") == "<code>a_b</code>"
    assert code("") == ""


def test_pre_wraps_a_code_block() -> None:
    assert pre("x_y") == "<pre><code>x_y</code></pre>"
    assert pre("") == ""


def test_link_escapes_both_parts() -> None:
    assert link("a&b", "https://t.me/x?a=1&b=2") == (
        '<a href="https://t.me/x?a=1&amp;b=2">a&amp;b</a>'
    )
    assert link("Go", "https://t.me/x") == '<a href="https://t.me/x">Go</a>'


def test_user_ref_prefers_a_verified_username() -> None:
    assert user_ref(123, "A_B") == (
        '<tg-button type="url" url="tg://user?id=123">A_B</tg-button>'
    )
    assert user_ref(123, "Ann", username="ann_x") == (
        '<tg-button type="url" url="https://t.me/ann_x">Ann</tg-button>'
    )


def test_user_ref_without_an_addressable_account_renders_plain_text() -> None:
    assert user_ref(0, "anonymous admin") == "anonymous admin"


def test_safe_username_shape() -> None:
    assert is_valid_username("valid_name123")
    assert not is_valid_username("ab")
    assert not is_valid_username("has space")
    assert not is_valid_username(None)


def test_esc_keeps_unicode_and_newlines() -> None:
    assert esc("line one\nline two") == "line one\nline two"
    assert esc("Halo, apa kabar? Baik-baik saja.") == "Halo, apa kabar? Baik-baik saja."
    assert esc("emoji \U0001f600 stays") == "emoji \U0001f600 stays"


def test_underline_and_strike_escape_their_content() -> None:
    assert underline("a&b") == "<u>a&amp;b</u>"
    assert strike("a<b") == "<s>a&lt;b</s>"
    assert underline("") == ""
    assert strike("") == ""


def test_bullet_list_renders_items() -> None:
    assert bullet_list(["one", "two"]) == "<ul><li>one</li><li>two</li></ul>"
