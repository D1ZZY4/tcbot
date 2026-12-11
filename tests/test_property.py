# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Property-based checks for rich HTML escaping, list parsing, and links."""

from __future__ import annotations

from html import unescape

from hypothesis import given, settings
from hypothesis import strategies as st

from tcbot import parse_list
from tcbot.modules.helper.rich.link import chat_id_to_link_id, message_link
from tcbot.utils.text import esc

# * Keep examples fast: the suite already covers behaviour with unit tests,
# * these invariants are ordering/shape checks only.
MAX_EXAMPLES = 50

_HTML_SPECIAL_ALPHABET = "abcXYZ019 <>\"'&*_[]`\\"


def _is_fully_escaped(text: str) -> bool:
    """No raw HTML metacharacter may survive rich escaping."""
    return not any(char in text for char in "<>\"'")


@given(st.text(alphabet=_HTML_SPECIAL_ALPHABET, max_size=40))
@settings(max_examples=MAX_EXAMPLES)
def test_esc_escapes_every_html_special(text: str) -> None:
    """esc() output must leave no raw HTML metacharacter."""
    assert _is_fully_escaped(esc(text))
    # * A round trip also covers '&', which is meaningful only as the start
    # * of an entity. Unescaping once must restore the original text.
    assert unescape(esc(text)) == text


@given(st.text(max_size=60))
@settings(max_examples=MAX_EXAMPLES)
def test_parse_list_never_raises(text: str) -> None:
    """parse_list returns non-empty strings for any input shape."""
    result = parse_list(text)
    assert isinstance(result, list)
    assert all(isinstance(item, str) for item in result)
    # * Both the literal and the CSV fallback drop blank entries: an empty
    # * string would become an empty prefix, module name, or guard entry.
    assert all(item != "" for item in result)


@given(
    st.integers(min_value=-(10**12), max_value=10**12),
    st.integers(min_value=1, max_value=10**9),
)
@settings(max_examples=MAX_EXAMPLES)
def test_message_link_roundtrip_style(chat_id: int, message_id: int) -> None:
    """message_link strips one -100 prefix and formats the canonical URL."""
    link = message_link(chat_id, message_id)
    # * The expected URL spells the strip rule out with plain string
    # * operations instead of calling chat_id_to_link_id, so a wrong strip
    # * inside either function cannot agree with itself.
    expected_id = (
        str(chat_id)[4:]
        if str(chat_id).startswith("-100")
        else str(chat_id).lstrip("-")
    )
    assert link == f"https://t.me/c/{expected_id}/{message_id}"
    assert message_id != 0
    assert chat_id_to_link_id(chat_id) == expected_id
