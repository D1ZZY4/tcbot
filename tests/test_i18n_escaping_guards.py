# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The catalog renderer escapes dynamic values in rich mode, not in plain mode."""

from __future__ import annotations

from tcbot.utils.i18n import Safe, t

_CATALOG = {"en-US": {"notice": "User {name} acted", "trusted": "By {who}"}}


def test_rich_mode_escapes_html_metacharacters() -> None:
    rendered = t(
        "notice",
        "en-US",
        catalog=_CATALOG,
        name="<script>alert('x')</script>",
    )
    assert "&lt;script&gt;" in rendered
    assert "<script>" not in rendered


def test_plain_mode_keeps_the_value_verbatim() -> None:
    """Plain notices are still wrapped in rich HTML, so callers escape first."""
    raw = "<b>name</b>"
    plain = t("notice", "en-US", catalog=_CATALOG, name=raw, plain=True)
    rich = t("notice", "en-US", catalog=_CATALOG, name=raw)
    assert plain == f"User {raw} acted"
    assert "&lt;b&gt;" in rich and raw not in rich


def test_safe_fragments_pass_through_in_both_modes() -> None:
    trusted = Safe("<code>42</code>")
    assert t("trusted", "en-US", catalog=_CATALOG, who=trusted) == "By <code>42</code>"
    assert (
        t("trusted", "en-US", catalog=_CATALOG, who=trusted, plain=True)
        == "By <code>42</code>"
    )
