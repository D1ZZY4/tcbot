# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""ASCII fast paths of the text measurement helpers match the general rule."""

from __future__ import annotations

import pytest

from tcbot.utils.text import _slow_display_width, display_width, truncate


@pytest.mark.parametrize(
    "value",
    [
        "",
        "abc",
        "a b\tc",
        "foo_bar-1.2",
        "line one\nline two",
        "~!@#$%^&*()_+-=[]{};:'\",.<>/?\\|`",
    ],
)
def test_ascii_width_is_one_column_per_character(value: str) -> None:
    """The fast path must agree with the cluster walk on every ASCII shape."""
    assert display_width(value) == len(value)
    assert display_width(value) == _slow_display_width(value)


def test_non_ascii_width_still_uses_the_cluster_rule() -> None:
    """The fast path must not change wide, combining, or joined glyphs."""
    assert display_width("漢字") == 4
    assert display_width("e\u0301") == 1
    assert display_width("👨\u200d👩\u200d👧") == 2
    assert display_width("🇮🇩") == 2
    assert display_width(12345) == 5


@pytest.mark.parametrize(
    ("value", "limit", "expected"),
    [
        ("short", 10, "short"),
        ("exact", 5, "exact"),
        ("abcdef", 5, "ab..."),
        ("abc   defg", 7, "abc..."),
        ("hello world", 8, "hello..."),
        ("x", 1, "."),
        ("abc", 2, ".."),
    ],
)
def test_ascii_truncation_keeps_the_documented_result(
    value: str, limit: int, expected: str
) -> None:
    """The fast path reproduces the slicing, rstrip, and marker budget."""
    assert truncate(value, limit) == expected


def test_a_non_ascii_marker_keeps_the_general_path() -> None:
    """A wide marker is measured, not counted as its code-point length."""
    assert truncate("abcdef", 5, marker="…") == "abcd…"


def test_non_ascii_text_keeps_the_general_path() -> None:
    """Mixed-width text still truncates by display columns, not characters."""
    assert truncate("漢字漢字", 6) == "漢..."


def test_a_non_positive_limit_is_still_refused() -> None:
    """The fast path must not bypass input validation."""
    with pytest.raises(ValueError, match="positive"):
        truncate("x", 0)
