# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""i18n engine, locale persistence, and language selection flow."""

from __future__ import annotations

import ast
import asyncio
import importlib
import inspect
import re
import string
from html import entities as html_entities
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

from tcbot import cfg
from tcbot.database import engine as engine_module
from tcbot.database import groups_db, settings_db, users_roles
from tcbot.database.base import community_settings, user_settings
from tcbot.database.cache import singletons
from tcbot.modules import (
    admins,
    appeals,
    bans,
    check,
    connect,
    disconnecting,
    kick,
    language,
    maintenance,
    mute,
    netspeed,
    stats,
    unban,
    warns,
)
from tcbot.modules import help as helpmod
from tcbot.modules import (
    start as start_mod,
)
from tcbot.modules.helper import buttons
from tcbot.modules.helper.identity import can_manage_group
from tcbot.modules.helper.locale import effective_locale, locale_for_update
from tcbot.modules.helper.menus import replies
from tcbot.modules.helper.pipelines.appeal_review import LOCK_HOURS
from tcbot.modules.helper.rich.formats import code, pre
from tcbot.modules.helper.rich.style import bold
from tcbot.utils.i18n import (
    DEFAULT_LOCALE,
    I18nError,
    Safe,
    available_locales,
    display_name,
    is_known_locale,
    load_catalog,
    resolve_locale,
    t,
)
from tcbot.utils.prefixes import _PrefixedCommandFilter
from tcbot.utils.text import esc
from tests.postgres_support import reset_community, seed_users

ROOT = Path(__file__).resolve().parent.parent / "i18n"


def placeholders(template: str) -> set[str]:
    """Return the ``{name}`` placeholders used by a template."""
    names: set[str] = set()
    for _, name, _, _ in string.Formatter().parse(template):
        if name:
            names.add(name.split(".", 1)[0].split("[", 1)[0])
    return names


def _catalog() -> dict[str, dict[str, str]]:
    return load_catalog(ROOT)


def _keys_used_in_code() -> set[str]:
    """Return every catalog key the source refers to by its literal name.

    Only literal keys count: a key built at runtime from a prefix cannot
    be resolved statically, so the dynamic prefixes are listed separately
    in :data:`_DYNAMIC_KEY_PREFIXES`.
    """
    used: set[str] = set()
    pattern = re.compile(r"""["']([a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+)["']""")
    for path in sorted((ROOT.parent / "tcbot").rglob("*.py")):
        for match in pattern.finditer(path.read_text(encoding="utf-8")):
            used.add(match.group(1))
    return used


# * Key prefixes that are completed at runtime, so the keys under them
# * cannot be matched statically. Every key below them is exempt from the
# * orphan check.
_DYNAMIC_KEY_PREFIXES = (
    "about.section.",
    "admins.promote.",
    "admins.decision.",
    "admins.list.",
    "admins.request.",
    "admins.error.",
    "banning.applied.",
    "checking.appeals_list.",
    "checking.ban_info.table.",
    "checking.bans.",
    "checking.events.",
    "checking.profile.table.",
    "checking.warns.",
    "connecting.",
    "disconnecting.",
    "demote.dm.verb.",
    "identity.note.",
    "identity.refuse.",
    "kicking.",
    "muting.",
    "netspeed.result.field.",
    "privacy.msg.item",
    "privacy.section.",
    "proof.action.",
    "reason.",
    "stats.",
    "warnings.",
)


def test_no_catalog_key_is_orphaned() -> None:
    """Every catalog entry must be reachable from the source.

    An unused entry is dead weight in every locale: a translator spends
    time on a string no user will ever read, and the two locales can
    drift apart unnoticed. The dynamic prefixes are exempt because
    their keys are completed at runtime.
    """
    catalog = _catalog()
    used = _keys_used_in_code()
    orphans: list[str] = []
    for locale, keys in catalog.items():
        for key in keys:
            if any(key.startswith(prefix) for prefix in _DYNAMIC_KEY_PREFIXES):
                continue
            if key in used:
                continue
            orphans.append(f"{locale}:{key}")
    assert not orphans, "unused catalog entries: " + ", ".join(sorted(orphans))


def test_every_literal_translation_key_exists() -> None:
    """Reject a literal key passed to ``t()`` that no catalog defines.

    The orphan check guards catalog entries that code no longer uses. This
    guards the opposite direction: a renamed or mistyped key such as a
    leftover ``stats.roster.founder`` after the role rename compiles, passes
    the orphan check, and only surfaces as a raw ``[key]`` marker in a user
    message at runtime. Keys built at runtime are not literals and are left
    to the rendering tests.
    """
    catalog = _catalog()
    defined = set(catalog[DEFAULT_LOCALE])
    source_root = ROOT.parent / "tcbot"
    missing: set[tuple[str, str, int]] = set()
    for path in sorted(source_root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            is_t = (isinstance(func, ast.Name) and func.id == "t") or (
                isinstance(func, ast.Attribute) and func.attr == "t"
            )
            if not is_t or not node.args:
                continue
            first = node.args[0]
            if (
                isinstance(first, ast.Constant)
                and isinstance(first.value, str)
                and first.value not in defined
            ):
                missing.add((str(path), str(first.value), node.lineno))
    assert not missing, "undefined translation keys: " + ", ".join(
        f"{key} ({path}:{line})" for path, key, line in sorted(missing)
    )


# ──────────────────────── Catalog loading ───────────────────────── #


def test_default_locale_catalog_loads() -> None:
    catalog = _catalog()
    assert DEFAULT_LOCALE in catalog
    assert "button.back" in catalog[DEFAULT_LOCALE]
    assert "button.language_name" in catalog[DEFAULT_LOCALE]
    assert "language.title_user" in catalog[DEFAULT_LOCALE]


def test_available_locales_sorted() -> None:
    assert available_locales(_catalog()) == sorted(available_locales(_catalog()))
    assert DEFAULT_LOCALE in available_locales(_catalog())


def test_unknown_locale_rejected() -> None:
    assert is_known_locale("xx-YY", _catalog()) is False
    assert is_known_locale("", _catalog()) is False
    assert is_known_locale(None, _catalog()) is False


def test_locale_match_case_insensitive() -> None:
    assert is_known_locale("en-us", _catalog()) is True
    assert display_name("en-us", _catalog()) == display_name("en-US", _catalog())


def test_missing_catalog_root_raises() -> None:
    with pytest.raises(I18nError):
        load_catalog(Path("/nonexistent-i18n-root"))


def test_a_template_error_is_not_a_missing_key() -> None:
    """A bad catalog template must not be swallowed by ``except KeyError``."""
    assert not issubclass(I18nError, KeyError)
    assert issubclass(I18nError, ValueError)
    with pytest.raises(I18nError) as caught:
        t("m", "en-US", catalog={"en-US": {"m": "unbalanced *span"}})
    assert "unbalanced" in str(caught.value)
    assert not str(caught.value).startswith("'")


# ─────────────────────────── Lookup (t) ─────────────────────────── #


def test_t_default_and_explicit() -> None:
    catalog = _catalog()
    assert t("button.cancel", None, catalog=catalog) == t(
        "button.cancel", "en-US", catalog=catalog
    )
    assert t("button.cancel", "xx-YY", catalog=catalog) == t(
        "button.cancel", "en-US", catalog=catalog
    )


def test_t_custom_catalog_without_default_locale() -> None:
    """A key present in the requested locale must not require en-US."""
    catalog = {"id-ID": {"greeting": "Halo {name}."}}
    assert t("greeting", "id-ID", catalog=catalog, name="Dizzy") == "Halo Dizzy."


def test_t_escapes_string_values() -> None:
    """Every HTML metacharacter is escaped exactly once."""
    out = t(
        "language.current_user",
        "en-US",
        catalog=_catalog(),
        language="<b>&\"'",
    )
    assert out == "Your language: &lt;b&gt;&amp;&quot;&#x27;."


def test_t_passes_safe_and_numbers_through() -> None:
    catalog = _catalog()
    marked = Safe("<b>x</b>")
    out = t("language.current_user", "en-US", catalog=catalog, language=marked)
    assert out == "Your language: <b>x</b>."
    synthetic = {"en-US": {"n": "Count {n}."}}
    assert t("n", "en-US", catalog=synthetic, n=5) == "Count 5."


def test_t_plain_mode_leaves_text_verbatim() -> None:
    catalog = _catalog()
    out = t("language.denied", "en-US", catalog=catalog, plain=True)
    assert "\\" not in out
    assert out == "Only the group owner or staff can change the group language."
    out2 = t(
        "language.current_user", "en-US", catalog=catalog, language="A_B", plain=True
    )
    assert out2 == "Your language: A_B."


def test_t_rejects_specs_and_positional() -> None:
    catalog = {"en-US": {"a": "Hi {x:03d}.", "b": "Hi {x!r}."}}
    with pytest.raises(I18nError):
        t("a", "en-US", catalog=catalog, x=1)
    with pytest.raises(I18nError):
        t("b", "en-US", catalog=catalog, x=1)
    with pytest.raises(I18nError):
        t("button.cancel", "en-US", _catalog(), "extra")


def test_missing_key_returns_marker() -> None:
    # * The marker is rendered as message text, so MarkdownV2 mode escapes
    # * the brackets and dots; plain mode (callback alerts) keeps them.
    assert t("no.such.key", "en-US", catalog=_catalog()) == "[no.such.key]"
    assert t("no.such.key", "en-US", catalog=_catalog(), plain=True) == "[no.such.key]"


def test_t_missing_placeholder_raises() -> None:
    with pytest.raises(I18nError):
        t("language.current_user", "en-US", catalog=_catalog())


def test_t_none_value_raises() -> None:
    with pytest.raises(I18nError):
        t("language.current_user", "en-US", catalog=_catalog(), language=None)


def test_placeholders_extraction() -> None:
    assert placeholders("Hi {user}, {count} left.") == {"user", "count"}
    assert placeholders("No placeholders.") == set()


def test_all_templates_render_v2_clean() -> None:
    catalog = _catalog()
    for locale, keys in catalog.items():
        for key, template in keys.items():
            # * language_name renders on plain buttons and always passes
            # * through placeholder escaping on message paths, so its raw
            # * parens are safe by construction, not by template escaping.
            if key.endswith(".language_name"):
                continue
            dummy: dict[str, Any] = dict.fromkeys(placeholders(template), "x")
            rendered = t(key, locale, catalog=catalog, **dummy)
            _assert_v2_render_clean(rendered, f"{locale}:{key}")


# * The Bot API rich HTML vocabulary the project's renderers can emit.
_ALLOWED_RICH_TAGS: frozenset[str] = frozenset(
    {
        "a",
        "aside",
        "audio",
        "b",
        "blockquote",
        "br",
        "caption",
        "cite",
        "code",
        "details",
        "figcaption",
        "figure",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "hr",
        "i",
        "img",
        "input",
        "li",
        "mark",
        "ol",
        "p",
        "pre",
        "s",
        "sub",
        "summary",
        "sup",
        "table",
        "td",
        "tg-button",
        "tg-button-row",
        "tg-collage",
        "tg-document",
        "tg-emoji",
        "tg-map",
        "tg-math",
        "tg-math-block",
        "tg-reference",
        "tg-slideshow",
        "tg-spoiler",
        "tg-time",
        "th",
        "tr",
        "u",
        "ul",
        "video",
    }
)


_VOID_RICH_TAGS: frozenset[str] = frozenset({"br", "hr", "img", "input"})


class _RichTagCheck(HTMLParser):
    """Validate nesting and raw-text escaping of one rendered fragment."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.problems: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _ALLOWED_RICH_TAGS:
            self.problems.append(f"unexpected <{tag}>")
            return
        if tag not in _VOID_RICH_TAGS:
            self.stack.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # * A self-closing tag opens and closes in one step: validate it
        # * without leaving it on the stack.
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag not in _ALLOWED_RICH_TAGS:
            self.problems.append(f"unexpected </{tag}>")
            return
        if tag in _VOID_RICH_TAGS:
            return
        if not self.stack or self.stack[-1] != tag:
            self.problems.append(f"misnested </{tag}>")
            return
        self.stack.pop()

    def handle_entityref(self, name: str) -> None:
        if f"{name};" not in html_entities.html5 and name not in html_entities.html5:
            self.problems.append(f"unknown entity &{name};")

    def handle_data(self, data: str) -> None:
        if "&" in data:
            self.problems.append("bare ampersand")
        if "<" in data:
            self.problems.append("bare less-than")


def _assert_v2_render_clean(rendered: str, where: str) -> None:
    """Assert engine output is well-formed rich HTML with no stray escapes.

    A tag-stack check, not a pair count: misnested tags, an unclosed tag, a
    tag outside the engine vocabulary, or a bare metacharacter all fail.
    """
    assert "\\" not in rendered, where
    checker = _RichTagCheck()
    checker.feed(rendered)
    checker.close()
    assert not checker.problems, f"{where}: {checker.problems}"
    assert not checker.stack, f"{where}: unclosed {checker.stack}"


def test_all_templates_render_in_plain_mode() -> None:
    """Every catalog entry must also survive the plain alert/reply path."""
    catalog = _catalog()
    for locale, keys in catalog.items():
        for key, template in keys.items():
            dummy: dict[str, Any] = dict.fromkeys(placeholders(template), "x")
            t(key, locale, catalog=catalog, plain=True, **dummy)


def test_templates_have_balanced_parentheses_and_no_legacy_glyphs() -> None:
    """Catch broken applied lines and retired drawn separators in wording."""
    catalog = _catalog()
    # * U+279B is the requested hierarchy separator, not a retired glyph.
    legacy = re.compile("[\u2014\u2501]")
    for locale, keys in catalog.items():
        for key, template in keys.items():
            dummy: dict[str, Any] = dict.fromkeys(placeholders(template), "x")
            rendered = t(key, locale, catalog=catalog, **dummy)
            where = f"{locale}:{key}"
            assert rendered.count("(") == rendered.count(")"), where
            assert not legacy.search(rendered), where


def test_non_default_locales_subset_default_keys() -> None:
    catalog = _catalog()
    default_keys = set(catalog[DEFAULT_LOCALE])
    for locale, keys in catalog.items():
        if locale == DEFAULT_LOCALE:
            continue
        assert set(keys) <= default_keys, locale


def test_non_default_locales_match_default_placeholders() -> None:
    """Every translated template must take exactly the default placeholders.

    A missing placeholder silently drops data; an extra one raises
    I18nError at send time. Both are translator errors CI must catch,
    since the engine falls back per key, not per placeholder.
    """
    catalog = _catalog()
    default = catalog[DEFAULT_LOCALE]
    for locale, keys in catalog.items():
        if locale == DEFAULT_LOCALE:
            continue
        for key, template in keys.items():
            assert placeholders(template) == placeholders(default[key]), (
                f"{locale}:{key}"
            )


# ─────────────────────── Locale resolution ──────────────────────── #


def test_resolve_private_prefers_user() -> None:
    assert (
        resolve_locale(chat_type="private", user_locale="en-US", group_locale=None)
        == "en-US"
    )
    assert (
        resolve_locale(chat_type="private", user_locale=None, group_locale="en-US")
        == "en-US"
    )


def test_resolve_group_prefers_group() -> None:
    assert (
        resolve_locale(chat_type="group", user_locale="en-US", group_locale="en-US")
        == "en-US"
    )
    assert (
        resolve_locale(chat_type="supergroup", user_locale="en-US", group_locale=None)
        == "en-US"
    )


def test_resolve_explicit_wins_everywhere() -> None:
    assert (
        resolve_locale(
            chat_type="group",
            user_locale="en-US",
            group_locale="en-US",
            explicit="en-US",
        )
        == "en-US"
    )


def test_resolve_unknown_falls_back() -> None:
    assert resolve_locale(chat_type="private", user_locale="xx-YY") == DEFAULT_LOCALE
    assert resolve_locale(chat_type="group", group_locale="xx-YY") == DEFAULT_LOCALE
    assert (
        resolve_locale(chat_type="group", group_locale="en-US", explicit="xx-YY")
        == "en-US"
    )


def test_resolve_uses_the_community_default_before_the_application_one() -> None:
    assert resolve_locale(chat_type="private", community_locale="id-ID") == "id-ID"
    assert (
        resolve_locale(
            chat_type="group",
            group_locale=None,
            community_locale="id-ID",
        )
        == "id-ID"
    )
    assert (
        resolve_locale(
            chat_type="private",
            user_locale="en-US",
            community_locale="id-ID",
        )
        == "en-US"
    )
    assert (
        resolve_locale(
            chat_type="private",
            user_locale=None,
            community_locale="xx-YY",
        )
        == DEFAULT_LOCALE
    )


def test_legacy_id_alias_resolves_to_indonesian() -> None:
    assert resolve_locale(chat_type="private", user_locale="id") == "id-ID"
    assert t("common.refuse.owner_only", "id", plain=True) == t(
        "common.refuse.owner_only", "id-ID", plain=True
    )


# ─────────────────── Persistence fakes and tests ─────────────────── #


@pytest.fixture
async def locale_db(postgres_db: str) -> AsyncIterator[str]:
    """Start from empty user-settings and group tables."""
    await reset_community()
    await seed_users(1, 2)
    singletons.user_locale_cache.clear()
    singletons.group_locale_cache.clear()
    singletons.community_locale_cache.clear()
    yield postgres_db
    await reset_community()
    singletons.user_locale_cache.clear()
    singletons.group_locale_cache.clear()
    singletons.community_locale_cache.clear()


def _count_reads(monkeypatch: pytest.MonkeyPatch, module: Any) -> list[int]:
    """Count the database reads one helper module performs."""
    reads: list[int] = []
    real_fetch_one = module.fetch_one

    async def _fetch_one(stmt: Any) -> Any:
        reads.append(1)
        return await real_fetch_one(stmt)

    monkeypatch.setattr(module, "fetch_one", _fetch_one)
    return reads


async def test_user_locale_roundtrip(locale_db: str) -> None:
    assert await settings_db.get_user_locale(1) is None
    await settings_db.set_user_locale(1, "en-US")
    assert await settings_db.get_user_locale(1) == "en-US"
    await settings_db.set_user_locale(1, None)
    assert await settings_db.get_user_locale(1) is None
    stored = await engine_module.fetch_one(
        user_settings.select().where(user_settings.c.user_id == 1)
    )
    # * Clearing a preference empties the value and keeps the row: the
    # * other preferences of the user live in the same row.
    assert stored is not None
    assert stored["locale"] is None


async def test_user_locales_isolated(locale_db: str) -> None:
    await settings_db.set_user_locale(1, "en-US")
    await settings_db.set_user_locale(2, "en-US")
    await settings_db.set_user_locale(1, None)
    assert await settings_db.get_user_locale(1) is None
    assert await settings_db.get_user_locale(2) == "en-US"


async def test_community_locale_roundtrip(locale_db: str) -> None:
    assert await settings_db.get_community_locale() is None
    await engine_module.run(
        community_settings.update()
        .where(community_settings.c.singleton_key == "global")
        .values(default_locale="id-ID")
    )
    singletons.community_locale_cache.invalidate(singletons._COMMUNITY_LOCALE_KEY)
    assert await settings_db.get_community_locale() == "id-ID"


async def test_group_locale_roundtrip(locale_db: str) -> None:
    await groups_db.add_group(10, "Group", 1)
    assert await groups_db.get_group_locale(10) is None
    assert await groups_db.set_group_locale(10, "en-US") is True
    assert await groups_db.get_group_locale(10) == "en-US"
    assert await groups_db.set_group_locale(10, None) is True
    assert await groups_db.get_group_locale(10) is None


async def test_group_locale_missing_group(locale_db: str) -> None:
    assert await groups_db.get_group_locale(999) is None
    assert await groups_db.set_group_locale(999, "en-US") is False


# ─────────────────── Module wiring and callbacks ────────────────── #


def _message(text: str) -> Any:
    return SimpleNamespace(
        text=text,
        client=SimpleNamespace(me=SimpleNamespace(username="Bot")),
        chat=SimpleNamespace(id=1),
    )


def _matches(filt: Any, msg: Any) -> bool:
    """Evaluate a Kurigram filter against one message."""
    result = filt(msg.client, msg)
    return asyncio.run(result) if inspect.isawaitable(result) else bool(result)


def test_command_aliases_match() -> None:

    for alias in ("language", "lang", "langs"):
        filt = _PrefixedCommandFilter(alias, ["/", "!", "."])
        assert _matches(filt, _message(f"/{alias}")) is True
    filt = _PrefixedCommandFilter("lang", ["/"])
    assert _matches(filt, _message("/language")) is False
    assert _matches(filt, _message("/languag")) is False


def test_module_handlers_registered() -> None:
    kinds = {type(h).__name__ for h in language.__handlers__}
    assert "MessageHandler" in kinds
    assert "CallbackQueryHandler" in kinds
    assert language.__module_name__ == "Language"
    assert language.__help__["name"] == "Language"


def test_callback_patterns() -> None:
    assert re.fullmatch(language._LIST_PATTERN, "lang:list:user") is not None
    assert re.fullmatch(language._LIST_PATTERN, "lang:list:group") is not None
    assert re.fullmatch(language._SET_PATTERN, "lang:set:user:en-US") is not None
    assert re.fullmatch(language._SET_PATTERN, "lang:set:group:en-US") is not None
    # * Shape-valid but unknown codes pass the regex; the handler rejects
    # * them via is_known_locale with the unavailable reply.
    assert re.fullmatch(language._SET_PATTERN, "lang:set:user:xx") is not None
    assert re.fullmatch(language._SET_PATTERN, "lang:set:admin:en-US") is None


def test_chat_scope() -> None:
    assert language._chat_scope("private") == "user"
    assert language._chat_scope("group") == "group"
    assert language._chat_scope("supergroup") == "group"
    assert language._chat_scope(None) == "group"


def test_start_menu_has_language_bottom_row() -> None:
    btn = buttons.main_menu_btn()
    rows = btn.inline_keyboard
    assert rows
    bottom = rows[-1]
    assert len(bottom) == 1
    assert bottom[0].text == "⌘ Language"
    assert bottom[0].callback_data == "language_menu"


def test_language_list_marks_selected_locale() -> None:
    btn = buttons.language_list_btn(
        "user",
        [("English (US)", "en-US"), ("Bahasa Indonesia", "id-ID")],
        selected="en-US",
    )
    texts = [row[0].text for row in btn.inline_keyboard]
    assert texts[0] == "✓ English (US)"
    assert texts[1] == "Bahasa Indonesia"
    assert btn.inline_keyboard[0][0].callback_data == "lang:set:user:en-US"


# ─────── Help rollout: connect/disconnecting ─────── #


def test_connecting_help_golden() -> None:
    assert connect.__help__["overview"] == t(
        "connecting.help.overview", community=cfg.community_name
    )
    sections = _module_sections(connect)
    assert sections["Commands & Aliases"] == t("connecting.help.commands.body")
    assert sections["What it does"] == t(
        "connecting.help.what.body", community=cfg.community_name
    )
    assert sections["Required permissions"] == t("connecting.help.permissions.body")
    assert sections["Notes"] == t("connecting.help.notes.body")
    assert sections["Examples"] == t("connecting.help.examples.body")


def test_disconnecting_help_golden() -> None:
    assert disconnecting.__help__["overview"] == t(
        "disconnecting.help.overview", community=cfg.community_name
    )
    sections = _module_sections(disconnecting)
    assert sections["Commands & Aliases"] == t("disconnecting.help.commands.body")
    assert sections["What it does"] == t(
        "disconnecting.help.what.body", community=cfg.community_name
    )
    assert sections["Examples"] == t("disconnecting.help.examples.body")


def test_netspeed_help_golden() -> None:
    assert netspeed.__help__["overview"] == t("netspeed.help.overview")
    sections = _module_sections(netspeed)
    assert sections["Commands & Aliases"] == t("netspeed.help.commands.body")
    assert sections["What it does"] == t("netspeed.help.what.body")
    assert sections["Examples"] == t("netspeed.help.examples.body")


# ─────── Help rollout: appeals/language/help index ─────── #


def test_appeals_help_golden() -> None:
    window = Safe(bold(f"{LOCK_HOURS}-hour priority window"))
    assert appeals.__help__["overview"] == t("appeals.help.overview", window=window)
    sections = _module_sections(appeals)
    assert sections["How to start"] == t("appeals.help.start.body")
    assert sections["Who can use"] == replies.who_section(t("appeals.help.who.body"))[1]
    assert sections["Where to start"] == t("appeals.help.where.body")
    assert sections["How it works"] == t("appeals.help.how.body")
    assert sections["Format example"] == pre(t("appeals.help.format.body", plain=True))
    assert sections["What happens next"] == t("appeals.help.next.body", window=window)


def test_language_help_golden() -> None:
    assert language.__help__["overview"] == t("language.help.overview")
    sections = _module_sections(language)
    assert sections["Commands & Aliases"] == t("language.help.commands.body")
    assert sections["Who can use"] == t("language.help.who.body")
    assert sections["What it does"] == t("language.help.what.body")
    assert sections["Examples"] == t("language.help.examples.body")


def test_help_index_golden() -> None:
    rendered = helpmod._help_index_text("TestBot")
    assert '<td align="center"><b>TestBot Help</b></td>' in rendered
    assert "<blockquote>" in rendered
    assert "Select a module" in rendered


async def test_user_locale_l1_serves_hits(
    locale_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = _count_reads(monkeypatch, settings_db)
    await settings_db.set_user_locale(9, "en-US")
    assert len(reads) == 0
    assert await settings_db.get_user_locale(9) == "en-US"
    assert len(reads) == 1
    assert await settings_db.get_user_locale(9) == "en-US"
    assert len(reads) == 1
    await settings_db.set_user_locale(9, None)
    assert await settings_db.get_user_locale(9) is None
    assert len(reads) == 2


async def test_group_locale_l1_serves_hits(
    locale_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await groups_db.add_group(-100, "Group", 1)
    await groups_db.set_group_locale(-100, "en-US")
    reads = _count_reads(monkeypatch, groups_db)
    assert await groups_db.get_group_locale(-100) == "en-US"
    assert len(reads) == 1
    assert await groups_db.get_group_locale(-100) == "en-US"
    assert len(reads) == 1
    await groups_db.set_group_locale(-100, None)
    assert await groups_db.get_group_locale(-100) is None
    assert len(reads) == 2


# ─────── Runtime locale resolution ─────── #


def _pm_update(user_id: int = 7) -> Any:
    return SimpleNamespace(
        effective_chat=SimpleNamespace(type="private", id=user_id),
        effective_user=SimpleNamespace(id=user_id),
    )


def _group_update(chat_id: int = -100, user_id: int = 7) -> Any:
    return SimpleNamespace(
        effective_chat=SimpleNamespace(type="supergroup", id=chat_id),
        effective_user=SimpleNamespace(id=user_id),
    )


def _stub_locales(
    monkeypatch: pytest.MonkeyPatch,
    *,
    user_locale: str | None = None,
    group_locale: str | None = None,
) -> None:
    async def fake_user_locale(_user_id: int) -> str | None:
        return user_locale

    async def fake_group_locale(_chat_id: int) -> str | None:
        return group_locale

    async def fake_community_locale() -> str | None:
        return None

    monkeypatch.setattr(settings_db, "get_user_locale", fake_user_locale)
    monkeypatch.setattr(groups_db, "get_group_locale", fake_group_locale)
    monkeypatch.setattr(settings_db, "get_community_locale", fake_community_locale)


def test_locale_for_update_pm_uses_user(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_locales(monkeypatch, user_locale="en-US", group_locale="en-US")

    async def run() -> None:
        assert await locale_for_update(_pm_update()) == "en-US"

    asyncio.run(run())


def test_locale_for_update_group_uses_group(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_locales(monkeypatch, user_locale="en-US", group_locale="en-US")

    async def run() -> None:
        assert await locale_for_update(_group_update()) == "en-US"

    asyncio.run(run())


def test_locale_for_update_missing_info_defaults() -> None:
    async def run() -> None:
        empty: Any = SimpleNamespace(effective_chat=None, effective_user=None)
        assert await locale_for_update(empty) == DEFAULT_LOCALE

    asyncio.run(run())


def test_locale_for_update_db_failure_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(_id: int) -> str | None:
        raise RuntimeError("db down")

    monkeypatch.setattr(settings_db, "get_user_locale", boom)
    monkeypatch.setattr(groups_db, "get_group_locale", boom)

    async def run() -> None:
        assert await locale_for_update(_pm_update()) == DEFAULT_LOCALE
        assert await locale_for_update(_group_update()) == DEFAULT_LOCALE

    asyncio.run(run())


# ─────── Runtime goldens: netspeed ─────── #


def test_netspeed_status_plain() -> None:
    assert t("netspeed.status.pinging", DEFAULT_LOCALE, plain=True) == "Pinging..."
    assert (
        t("netspeed.status.running", DEFAULT_LOCALE, plain=True)
        == "Running speed test, please wait..."
    )
    assert (
        t("netspeed.status.timeout", DEFAULT_LOCALE, plain=True)
        == "Speed test timed out. Please try again later."
    )
    assert (
        t("netspeed.status.failed", DEFAULT_LOCALE, plain=True)
        == "Speed test failed. Please try again later."
    )
    assert (
        t("netspeed.status.parse_failed", DEFAULT_LOCALE, plain=True)
        == "Speed test finished but the results could not be read. Please try again later."
    )


def test_netspeed_pong_and_fields_v2_clean() -> None:
    body = t(
        "netspeed.pong.body",
        DEFAULT_LOCALE,
        latency=Safe(code("12.3 ms")),
    )
    assert body == f"Pong! Round-trip: {code('12.3 ms')}"
    _assert_v2_render_clean(body, "netspeed.pong")
    for key in (
        "ping",
        "timestamp",
        "download",
        "upload",
        "sent",
        "received",
        "ip",
        "isp",
        "isp_rating",
        "country",
        "latitude",
        "longitude",
        "name",
        "sponsor",
        "latency",
    ):
        line = t(f"netspeed.result.field.{key}", DEFAULT_LOCALE, value=Safe(code("x")))
        _assert_v2_render_clean(line, f"netspeed.field.{key}")


# ─────── Shared replies goldens (default locale) ─────── #


def test_replies_errors_golden() -> None:
    pairs = [
        (
            replies.err_cannot_resolve(DEFAULT_LOCALE, plain=True),
            "Cannot resolve that target. Reply to their message, or pass a user ID or @username.",
        ),
        (
            replies.err_role_verify(DEFAULT_LOCALE, plain=True),
            "Could not verify your group role.",
        ),
        (
            replies.err_group_only(DEFAULT_LOCALE, plain=True),
            "Use this command in a group.",
        ),
        (
            replies.err_no_connected_groups(DEFAULT_LOCALE, plain=True),
            "No connected groups.",
        ),
        (
            replies.err_group_not_found(DEFAULT_LOCALE, plain=True),
            "Group not found or already removed.",
        ),
        (
            replies.err_perm_expired(DEFAULT_LOCALE, plain=True),
            "You no longer have permission to do this.",
        ),
        (
            replies.err_unknown_role(DEFAULT_LOCALE, plain=True),
            "Unknown role.",
        ),
        (
            replies.err_groups_load_failed(DEFAULT_LOCALE, plain=True),
            "Could not load the group list. Please try again.",
        ),
    ]
    for got, want in pairs:
        assert got == want
    assert (
        replies.err_group_only(DEFAULT_LOCALE, plain=False)
        == "Use this command in a group."
    )
    assert (
        replies.err_groups_load_failed(DEFAULT_LOCALE, plain=False)
        == "Could not load the group list. Please try again."
    )


def test_replies_tiers_golden() -> None:
    assert replies.perm_owner_only(DEFAULT_LOCALE, plain=False) == "Owner only."
    assert (
        replies.perm_staff_only(DEFAULT_LOCALE, plain=False)
        == "TC Staff (Admin and above)."
    )
    assert (
        replies.perm_dev_above(DEFAULT_LOCALE, plain=False)
        == "Developer and above (Owner / Admin / Developer)."
    )
    assert (
        replies.perm_moderator_above(DEFAULT_LOCALE, plain=False)
        == "Moderator and above (Owner / Admin / Developer / Moderator)."
    )
    assert (
        replies.rate_limit_text(7, DEFAULT_LOCALE, plain=True)
        == "Slow down - try again in 7s."
    )
    assert (
        replies.rate_limit_text(0.2, DEFAULT_LOCALE, plain=True)
        == "Slow down - try again in 1s."
    )
    assert replies.no_reason(DEFAULT_LOCALE, plain=True) == "No reason provided"


# ─────── Per-locale help rendering ─────── #


def test_get_help_matches_default_import() -> None:

    for mod_name in (
        "admins",
        "appeals",
        "bans",
        "check",
        "connect",
        "disconnecting",
        "kick",
        "language",
        "maintenance",
        "mute",
        "netspeed",
        "spy",
        "stats",
        "unban",
        "warns",
    ):
        mod = importlib.import_module(f"tcbot.modules.{mod_name}")
        assert dict(mod.get_help()) == dict(mod.__help__), mod_name
        assert dict(mod.get_help(DEFAULT_LOCALE)) == dict(mod.__help__), mod_name


def test_demote_auto_verb_is_localized() -> None:
    assert t("demote.dm.verb.ban", "id-ID", plain=True) == "di-ban"
    assert t("demote.dm.verb.mute", "id-ID", plain=True) == "di-mute"
    assert t("demote.dm.verb.kick", "id-ID", plain=True) == "dikeluarkan"
    assert t("demote.dm.verb.ban", "en-US", plain=True) == "banned"


def test_builder_help_is_deterministic() -> None:
    """The per-request help build returns the same content every time."""
    assert helpmod._builder_help(None) == helpmod._builder_help(None)
    assert set(helpmod._builder_help(DEFAULT_LOCALE)) == set(
        helpmod._builder_help(None)
    )


def test_panel_renders_v2_clean() -> None:
    for scope in ("user", "group"):
        text = language._panel_text(scope, "en-US")
        _assert_v2_render_clean(text, f"language panel {scope}")
        assert "en-US" not in text
    confirm = language._confirmation_text("user", "en-US")
    _assert_v2_render_clean(confirm, "language confirmation")


@pytest.mark.parametrize("locale", ["en-US", "id-ID"])
def test_start_cards_are_built_from_rich_blocks(locale: str) -> None:
    """The welcome cards must not collapse into one plain text blob."""
    private = start_mod._private_start_text("Test Bot", locale)
    assert private.startswith('<table><tr><td align="center"><b>')
    assert private.count("<hr/>") == 2
    assert "<blockquote>" in private
    assert "<ul><li>" in private
    assert "<mark>" in private
    assert "<i>" in private

    group = start_mod._group_start_text("Test Bot", locale)
    assert group.startswith('<table><tr><td align="center"><b>')
    assert group.count("<hr/>") == 1
    assert "<blockquote>" in group
    assert "<ul>" not in group


@pytest.mark.parametrize("scope", ["user", "group"])
def test_language_panel_is_built_from_rich_blocks(scope: str) -> None:
    """The panel must not collapse into one plain newline-separated line."""
    for locale in ("en-US", "id-ID"):
        text = language._panel_text(scope, locale)
        assert text.startswith('<table><tr><td align="center"><b>')
        assert text.count("<hr/>") == 2
        assert "<blockquote>" in text and "</blockquote>" in text


def test_esc_import_used_by_engine() -> None:
    assert esc("a_b") == "a_b"


# ─────────────────────── Mini-markup ──────────────────────── #


def test_markup_code_and_bold() -> None:
    catalog = {"en-US": {"m": "Run `/tcban` then tap *Done*."}}
    out = t("m", "en-US", catalog=catalog)
    assert out == "Run <code>/tcban</code> then tap <b>Done</b>."


def test_markup_code_span() -> None:
    catalog = {"en-US": {"m": "Tap `/tcb reason here`."}}
    assert t("m", "en-US", catalog=catalog) == "Tap <code>/tcb reason here</code>."


def test_markup_bold_span() -> None:
    catalog = {"en-US": {"m": "A *federation-wide ban* on the target."}}
    assert (
        t("m", "en-US", catalog=catalog)
        == "A <b>federation-wide ban</b> on the target."
    )


def test_markup_italic_span() -> None:
    catalog = {"en-US": {"m": "Run `/tcban` then ~wait for the proof~."}}
    assert t("m", "en-US", catalog=catalog) == (
        "Run <code>/tcban</code> then <i>wait for the proof</i>."
    )


def test_markup_plain_mode_strips_markers() -> None:
    catalog = {"en-US": {"m": "Tap *Done* or `/skip` now ~then wait~."}}
    assert t("m", "en-US", catalog=catalog, plain=True) == (
        "Tap Done or /skip now then wait."
    )


def test_markup_unbalanced_rejected() -> None:
    for bad in (
        "Tap `code now.",
        "Tap *bold now.",
        "Tap ~italic now.",
        "Tap code` now.",
        "Tap bold* now.",
        "Tap italic~ now.",
    ):
        with pytest.raises(I18nError):
            t("m", "en-US", catalog={"en-US": {"m": bad}})


def test_markup_empty_span_rejected() -> None:
    for bad in ("Tap `` now.", "Tap ** now.", "Tap ~~ now."):
        with pytest.raises(I18nError):
            t("m", "en-US", catalog={"en-US": {"m": bad}})


def test_markup_nesting_rejected() -> None:
    with pytest.raises(I18nError):
        t("m", "en-US", catalog={"en-US": {"m": "*a `b` c*"}}, b="x")
    with pytest.raises(I18nError):
        t("m", "en-US", catalog={"en-US": {"m": "`a {b}`"}}, b="x")
    with pytest.raises(I18nError):
        t("m", "en-US", catalog={"en-US": {"m": "~a *b* c~"}})
    with pytest.raises(I18nError):
        t("m", "en-US", catalog={"en-US": {"m": "`/x *bold* y`"}})
    with pytest.raises(I18nError):
        t("m", "en-US", catalog={"en-US": {"m": "`/x ~italic~ y`"}})


def test_markup_sequential_pairs_parse() -> None:
    # * First-close-wins pairing (standard Markdown interpretation):
    # * bold, literal, bold. Telegram parses the same shape.
    catalog = {"en-US": {"m": "*a *b* c*"}}
    assert t("m", "en-US", catalog=catalog) == "<b>a </b>b<b> c</b>"


def test_markup_brace_in_span_rejected() -> None:
    with pytest.raises(I18nError):
        t("m", "en-US", catalog={"en-US": {"m": "`/x {y}`"}}, y="z")


def test_markup_placeholder_beside_spans() -> None:
    catalog = {"en-US": {"m": "Banned {user} - see *details* in `/log`."}}
    out = t("m", "en-US", catalog=catalog, user="A_B")
    assert out == "Banned A_B - see <b>details</b> in <code>/log</code>."


def test_markup_stray_brace_rejected() -> None:
    with pytest.raises(I18nError):
        t("m", "en-US", catalog={"en-US": {"m": "Hi } there."}})
    with pytest.raises(I18nError):
        t("m", "en-US", catalog={"en-US": {"m": "Hi { there."}})


def test_markup_escaped_braces_literal() -> None:
    catalog = {"en-US": {"m": "Use {{x}} literally."}}
    assert t("m", "en-US", catalog=catalog) == "Use {x} literally."


# ─────────────────── Ban help pilot (Opsi B) ─────────────────── #


def test_ban_help_overview_golden() -> None:
    assert t("banning.help.overview") == (
        "Issues a <b>federation-wide ban</b> on a user, applied across every "
        "connected group at once. Demotes staff targets and stores "
        "proof with the ban record."
    )


def test_ban_help_commands_golden() -> None:
    assert t("banning.help.commands.body") == ("<code>/tcban</code> <code>/tcb</code>")


def test_ban_help_examples_golden() -> None:
    assert t("banning.help.examples.body") == (
        "<code>/tcban @username spamming in connected groups</code>\n"
        "<code>/tcban 123456789 scamming members</code>\n"
        "Or reply to a message and run <code>/tcb reason here</code>."
    )


def test_ban_help_fallback_unknown_locale() -> None:
    assert t("banning.help.overview", "xx-YY") == t("banning.help.overview", "en-US")


def test_ban_help_module_matches_catalog() -> None:
    assert bans.__help__["overview"] == t("banning.help.overview")
    by_label = dict(bans.__help__["sections"])
    assert by_label["Commands & Aliases"] == t("banning.help.commands.body")
    assert by_label["What it does"] == t("banning.help.what.body")
    assert by_label["Flow"] == t("banning.help.flow.body")
    assert by_label["Examples"] == t("banning.help.examples.body")


def test_ban_help_bodies_v2_clean() -> None:
    catalog = _catalog()
    for key in (
        "banning.help.overview",
        "banning.help.commands.body",
        "banning.help.what.body",
        "banning.help.flow.body",
        "banning.help.examples.body",
    ):
        _assert_v2_render_clean(t(key, catalog=catalog), key)


def test_markup_placeholder_inside_span_rejected() -> None:
    catalog = {"en-US": {"m": "Hi {user}, see *{thing}* and `/go`."}}
    with pytest.raises(I18nError):
        t("m", "en-US", catalog=catalog, user="Ann", thing="x")


# ──────────── Help rollout: moderation domains ──────────── #


def _module_sections(mod: Any) -> dict[str, str]:
    return dict(mod.__help__["sections"])


def test_kicking_help_golden() -> None:

    assert kick.__help__["overview"] == t("kicking.help.overview")
    assert t("kicking.help.overview") == (
        "Removes a user from the <b>current group only</b>. Demotes staff targets."
    )
    sections = _module_sections(kick)
    assert sections["Commands & Aliases"] == t("kicking.help.commands.body")
    assert sections["What it does"] == t("kicking.help.what.body")
    assert sections["Flow"] == t("kicking.help.flow.body")
    assert sections["Examples"] == t("kicking.help.examples.body")


def test_muting_help_golden() -> None:

    assert mute.__help__["overview"] == t("muting.help.overview")
    sections = _module_sections(mute)
    assert sections["Commands & Aliases"] == t("muting.help.commands.body")
    assert sections["What it does"] == t("muting.help.what.body")
    assert sections["Flow"] == t("muting.help.flow.body")
    assert sections["Time format"] == t("muting.help.time.body")
    assert sections["Examples"] == t("muting.help.examples.body")
    assert t("muting.help.time.body") == (
        "Place the duration before the reason. Omit a duration to apply "
        "a permanent mute.\n"
        "The shortest finite mute is 60 seconds; a smaller value is raised "
        "to 60 seconds. The longest is 366 days; a longer token is rejected."
        "\n\n"
        "- <code>s</code> Seconds: <code>60s</code> = 1 minute (minimum)\n"
        "- <code>m</code> Minutes: <code>15m</code> = 15 minutes\n"
        "- <code>h</code> Hours: <code>2h</code> = 2 hours\n"
        "- <code>d</code> Days: <code>7d</code> = 7 days\n"
        "- <code>w</code> Weeks: <code>2w</code> = 2 weeks\n"
        "- <code>mo</code> Months: <code>3mo</code> = 3 months\n"
        "- <code>ye</code> Years: <code>1ye</code> = 365 days"
    )


def test_unbanning_help_golden() -> None:

    assert unban.__help__["overview"] == t("unbanning.help.overview")
    sections = _module_sections(unban)
    assert sections["Commands & Aliases"] == t("unbanning.help.commands.body")
    assert sections["What it does"] == t("unbanning.help.what.body")
    assert sections["Examples"] == t("unbanning.help.examples.body")


def test_warnings_help_golden() -> None:
    limit = Safe(bold(f"{cfg.warn_limit} warnings"))
    assert warns.__help__["overview"] == t("warnings.help.overview", limit=limit)
    sections = _module_sections(warns)
    assert sections["Commands & Aliases"] == t("warnings.help.commands.body")
    assert sections["What it does"] == t("warnings.help.what.body", limit=limit)
    assert sections["Flow"] == t("warnings.help.flow.body")
    assert sections["Examples"] == t("warnings.help.examples.body")


# ─────── Help rollout: info and staff domains ─────── #


def test_checking_help_golden() -> None:
    assert check.__help__["overview"] == t("checking.help.overview")
    assert t("checking.help.overview") == (
        "Look up your own ban status with <code>/checkme</code>, or pull a full "
        "federation activity profile for any user with <code>/check</code>."
    )
    sections = _module_sections(check)
    assert sections["Commands & Aliases"] == t("checking.help.commands.body")
    assert sections["/checkme"] == t("checking.help.checkme.body")
    assert sections["/check"] == t("checking.help.check.body")
    assert sections["Examples"] == t("checking.help.examples.body")


def test_stats_help_golden() -> None:
    assert stats.__help__["overview"] == t("stats.help.overview")
    sections = _module_sections(stats)
    assert sections["Commands & Aliases"] == t("stats.help.commands.body")
    assert sections["What it does"] == t("stats.help.what.body")
    assert sections["Drill-downs"] == t("stats.help.drills.body")
    assert sections["Examples"] == t("stats.help.examples.body")


def test_maintenance_help_golden() -> None:
    assert maintenance.__help__["overview"] == t("maintenance.help.overview")
    sections = _module_sections(maintenance)
    assert sections["Commands & Aliases"] == t("maintenance.help.commands.body")
    assert sections["/leaveall"] == t("maintenance.help.leaveall.body")
    assert sections["/cleanup"] == t("maintenance.help.cleanup.body")
    assert sections["Examples"] == t("maintenance.help.examples.body")


def test_admins_help_golden() -> None:
    assert admins.__help__["overview"] == t("admins.help.overview")
    assert t("admins.help.overview") == (
        "Promote and demote staff and manage promotion requests across the federation."
    )
    sections = _module_sections(admins)
    assert sections["Commands & Aliases"] == t("admins.help.commands.body")
    assert sections["Role Hierarchy"] == t("admins.help.roles.body")
    assert sections["/tcpromote"] == t("admins.help.promote.body")
    assert sections["/tcdemote"] == t("admins.help.demote.body")
    assert sections["Examples"] == t("admins.help.examples.body")


# ─────────────── Handler flows with fakes ─────────────────── #


class _FakeMessage:
    def __init__(self, chat_type: str = "private") -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.chat_id = 10
        self.chat_type = chat_type

    async def reply_text(self, text: str, **kwargs: Any) -> None:
        self.sent.append((text, kwargs))


class _FakeQuery:
    def __init__(self, data: str | None) -> None:
        self.data = data
        self.answers: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.edits: list[tuple[str, dict[str, Any]]] = []
        self.message = SimpleNamespace(text="panel")

    async def answer(self, *args: Any, **kwargs: Any) -> None:
        self.answers.append((args, kwargs))

    async def edit_message_text(self, text: str, **kwargs: Any) -> None:
        self.edits.append((text, kwargs))


class _FakeBot:
    def __init__(self, status: str = "creator") -> None:
        self._status = status

    async def get_chat_member(self, chat_id: int, user_id: int) -> Any:
        _ = (chat_id, user_id)
        return SimpleNamespace(status=self._status)


def _update(
    *,
    chat_type: str = "private",
    user_id: int = 1,
    query: _FakeQuery | None = None,
    msg: _FakeMessage | None = None,
) -> tuple[Any, _FakeMessage]:
    message = msg if msg is not None else _FakeMessage(chat_type)
    update = SimpleNamespace(
        effective_message=message,
        effective_user=SimpleNamespace(id=user_id, first_name="Ann"),
        effective_chat=SimpleNamespace(id=10, type=chat_type),
        callback_query=query,
    )
    return update, message


def test_effective_locale_pm_and_group(monkeypatch: pytest.MonkeyPatch) -> None:

    async def fake_user(uid: int) -> str | None:
        return "en-US" if uid == 1 else None

    async def fake_group(cid: int) -> str | None:
        return "en-US" if cid == 10 else None

    monkeypatch.setattr(settings_db, "get_user_locale", fake_user)
    monkeypatch.setattr(groups_db, "get_group_locale", fake_group)

    async def run() -> None:
        assert await effective_locale("private", 1, 10) == "en-US"
        assert await effective_locale("private", 2, 10) == "en-US"
        assert await effective_locale("group", 1, 10) == "en-US"
        assert await effective_locale("group", 1, 99) == "en-US"

    asyncio.run(run())


def test_can_manage_group_matrix(monkeypatch: pytest.MonkeyPatch) -> None:

    async def _staff_true(uid: int, *, fresh: bool = False) -> bool:
        return True

    async def _staff_false(uid: int, *, fresh: bool = False) -> bool:
        return False

    async def run() -> None:
        monkeypatch.setattr(users_roles, "is_staff", _staff_true)
        assert await can_manage_group(_FakeBot("member"), 10, 7) is True
        monkeypatch.setattr(users_roles, "is_staff", _staff_false)
        assert await can_manage_group(_FakeBot("owner"), 10, 7) is True
        assert await can_manage_group(_FakeBot("member"), 10, 7) is False
        assert await can_manage_group(_FakeBot("left"), 10, 7) is False

    asyncio.run(run())


def test_cmd_language_pm_panel(monkeypatch: pytest.MonkeyPatch) -> None:

    async def _owner() -> int:
        return 999

    async def _no_user(uid: int) -> str | None:
        return None

    async def _no_group(cid: int) -> str | None:
        return None

    monkeypatch.setattr(users_roles, "get_owner_id", _owner)
    monkeypatch.setattr(settings_db, "get_user_locale", _no_user)
    monkeypatch.setattr(groups_db, "get_group_locale", _no_group)

    async def run() -> None:
        update, message = _update(chat_type="private")
        await language.cmd_language(update, SimpleNamespace(user_data={}))
        assert len(message.sent) == 1
        text, kwargs = message.sent[0]
        assert "parse_mode" not in kwargs
        _assert_v2_render_clean(text, "language command panel")
        assert "<tg-button" in text
        assert "lang:set:user:" in text

    asyncio.run(run())


def test_language_menu_back_label_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _owner() -> int:
        return 999

    async def _no_user(uid: int) -> str | None:
        return None

    async def _no_group(cid: int) -> str | None:
        return None

    monkeypatch.setattr(users_roles, "get_owner_id", _owner)
    monkeypatch.setattr(settings_db, "get_user_locale", _no_user)
    monkeypatch.setattr(groups_db, "get_group_locale", _no_group)

    async def run() -> None:
        query = _FakeQuery("language_menu")
        update, _ = _update(chat_type="private", query=query)
        await language.on_language_menu(update, SimpleNamespace())
        assert len(query.edits) == 1
        text, _ = query.edits[0]
        back_text = t("button.back", DEFAULT_LOCALE, plain=True)
        assert back_text in text
        assert "<tg-button" in text

    asyncio.run(run())


async def test_on_lang_set_user_saves(
    locale_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:

    async def _owner() -> int:
        return 999

    monkeypatch.setattr(users_roles, "get_owner_id", _owner)

    query = _FakeQuery("lang:set:user:en-US")
    update, _ = _update(chat_type="private", query=query)
    await language.on_lang_set(update, SimpleNamespace())
    assert query.answers
    assert len(query.edits) == 1
    text, kwargs = query.edits[0]
    assert "parse_mode" not in kwargs
    _assert_v2_render_clean(text, "language set confirmation")
    assert await settings_db.get_user_locale(1) == "en-US"


def test_on_lang_set_group_denied(monkeypatch: pytest.MonkeyPatch) -> None:

    async def _owner() -> int:
        return 999

    async def _staff_false(uid: int, *, fresh: bool = False) -> bool:
        return False

    monkeypatch.setattr(users_roles, "get_owner_id", _owner)

    async def run() -> None:
        monkeypatch.setattr(users_roles, "is_staff", _staff_false)
        query = _FakeQuery("lang:set:group:en-US")
        update, _ = _update(chat_type="group", query=query)
        await language.on_lang_set(update, SimpleNamespace(bot=_FakeBot("member")))
        assert query.answers
        assert query.edits == []

    asyncio.run(run())
