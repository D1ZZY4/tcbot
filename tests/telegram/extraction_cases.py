# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Target resolution priority matrix, exercised with fakes (no I/O)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

from tcbot import database as db
from tcbot.modules.helper import extraction as ex
from tcbot.modules.helper.context import Ctx


def _user(uid: int, first_name: str = "Name") -> Any:
    """Duck-typed stand-in for ``telegram.User``."""
    return SimpleNamespace(id=uid, first_name=first_name)


def _msg(**kwargs: Any) -> Any:
    """Duck-typed stand-in for ``telegram.Message`` with safe defaults."""
    base: dict[str, Any] = {
        "reply_to_message": None,
        "entities": [],
        "text": "/tcb",
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


def _ctx(msg: Any) -> Ctx:
    """Real Ctx carrying one fake message (the production signature)."""
    return Ctx(client=cast("Any", SimpleNamespace()), message=cast("Any", msg))


def _run(coro: Any) -> Any:
    """Drive one coroutine to completion without a pytest async plugin."""
    return asyncio.run(coro)


class _FakeBot:
    """Counts live lookups; resolves only explicitly registered names/IDs."""

    def __init__(self) -> None:
        self.calls: list[str | int] = []
        self.chats: dict[str | int, Any] = {}

    async def get_chat(self, ident: str | int) -> Any:
        self.calls.append(ident)
        if ident in self.chats:
            return self.chats[ident]
        raise ValueError(f"unknown {ident}")


def _alive_user(uid: int, name: str, username: str | None = None) -> Any:
    """Duck-typed ``get_chat`` hit shaped like a private user chat."""
    return SimpleNamespace(id=uid, first_name=name, username=username, type="private")


def _stub_cache(
    monkeypatch, first: str = "", found: list | None = None, names: dict | None = None
) -> None:  # type: ignore[no-untyped-def]
    """Stub member-cache reads so no MongoDB round trip can happen."""

    async def _first_name(uid: int, fallback: str = "") -> str:
        if names is not None:
            return names.get(uid, fallback)
        return first or fallback

    async def _search(needle: str, limit: int = 5) -> list:
        items = found if found is not None else []
        return [
            m for m in items if needle.lower() in str(m.get("first_name", "")).lower()
        ]

    async def _by_username(username: str):
        return None

    monkeypatch.setattr(db.users_cache, "get_first_name", _first_name)
    monkeypatch.setattr(db.users_cache, "search_by_name", _search)
    monkeypatch.setattr(db.users_cache, "get_by_username", _by_username)


def _reply_from(uid: int, name: str = "Reply") -> Any:
    """Message quoting a user message (reply target ``uid``)."""
    reply = _msg()
    reply.reply_to_message = SimpleNamespace(
        from_user=_user(uid, name), sender_chat=None
    )
    return reply


def test_a_restated_reply_target_is_recognised() -> None:
    """Both supported restatements name the same quoted account."""
    assert ex.restates_reply_target("123456789", 123456789, "alice") is True
    assert ex.restates_reply_target("@Alice", 123456789, "alice") is True
    assert ex.restates_reply_target("alice", 123456789, "alice") is False
    assert ex.restates_reply_target("@bob", 123456789, "alice") is False
    assert ex.restates_reply_target("@alice", 123456789, None) is False


def test_reply_user_wins_without_io(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_cache(monkeypatch)
    bot = _FakeBot()
    reply = _msg()
    reply.reply_to_message = SimpleNamespace(
        from_user=_user(11, "Reply"), sender_chat=None
    )
    assert _run(ex.extract_target(_ctx(reply), [], cast("Any", bot))) == (
        11,
        "Reply",
    )
    assert bot.calls == []


def test_anonymous_reply_falls_through_to_args(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_cache(monkeypatch)
    bot = _FakeBot()
    bot.chats[22] = _alive_user(22, "Live")
    reply = _msg()
    reply.reply_to_message = SimpleNamespace(
        from_user=_user(1087968824, "Group"), sender_chat=None
    )
    assert _run(ex.extract_target(_ctx(reply), ["22"], cast("Any", bot))) == (
        22,
        "Live",
    )


def test_telegram_account_reply_falls_through(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_cache(monkeypatch)
    reply = _msg()
    reply.reply_to_message = SimpleNamespace(
        from_user=_user(777000, "Telegram"), sender_chat=None
    )
    assert _run(ex.extract_target(_ctx(reply), [], None)) == (None, None)


def test_numeric_id_uses_cache_without_live_lookup(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_cache(monkeypatch, first="Cached")
    bot = _FakeBot()
    assert _run(ex.extract_target(_ctx(_msg()), ["42"], cast("Any", bot))) == (
        42,
        "Cached",
    )
    assert bot.calls == []


def test_numeric_id_falls_back_to_live_lookup(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_cache(monkeypatch)
    bot = _FakeBot()
    bot.chats[42] = _alive_user(42, "Live")
    assert _run(ex.extract_target(_ctx(_msg()), ["42"], cast("Any", bot))) == (
        42,
        "Live",
    )
    assert bot.calls == [42]


def test_username_resolves_live(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_cache(monkeypatch)
    bot = _FakeBot()
    bot.chats["@someone"] = _alive_user(77, "Some", username="someone")
    assert _run(ex.extract_target(_ctx(_msg()), ["@someone"], cast("Any", bot))) == (
        77,
        "Some",
    )


def test_partial_name_needs_prefer_explicit(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Fuzzy matching is read-only only: moderation paths never guess."""
    _stub_cache(monkeypatch, found=[{"user_id": 55, "first_name": "Daniel"}])
    assert _run(ex.extract_target(_ctx(_msg()), ["dan"], None)) == (None, None)
    assert _run(
        ex.extract_target(_ctx(_msg()), ["dan"], None, prefer_explicit=True)
    ) == (55, "Daniel")


def test_text_mention_entity_wins(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_cache(monkeypatch)
    ent = SimpleNamespace(type="text_mention", user=_user(66, "Mentioned"))
    msg = _msg(entities=[ent])
    assert _run(ex.extract_target(_ctx(msg), [], None)) == (66, "Mentioned")


def test_at_mention_entity_resolves_live(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_cache(monkeypatch)
    bot = _FakeBot()
    bot.chats["@dude"] = _alive_user(99, "Dude", username="dude")
    ent = SimpleNamespace(type="mention", offset=0, length=5)
    msg = _msg(text="@dude hi", entities=[ent])
    assert _run(ex.extract_target(_ctx(msg), [], cast("Any", bot))) == (99, "Dude")


def test_no_match_returns_nothing(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_cache(monkeypatch)
    assert _run(ex.extract_target(_ctx(_msg()), [], None)) == (None, None)
    assert _run(ex.extract_target(_ctx(None), [], None)) == (None, None)


def test_reply_plus_verified_numeric_overrides(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """A typed ID naming a live-verified user beats the quoted sender."""
    _stub_cache(monkeypatch, names={22: "Twentytwo"})
    bot = _FakeBot()
    bot.chats[22] = _alive_user(22, "Twentytwo")
    assert _run(ex.extract_target(_ctx(_reply_from(11)), ["22"], cast("Any", bot))) == (
        22,
        "Twentytwo",
    )
    assert bot.calls == [22]


def test_reply_plus_stale_cache_numeric_keeps_reply(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """A cached ID that no longer resolves live never overrides the quote."""
    _stub_cache(monkeypatch, names={22: "Twentytwo"})
    bot = _FakeBot()
    assert _run(ex.extract_target(_ctx(_reply_from(11)), ["22"], cast("Any", bot))) == (
        11,
        "Reply",
    )
    assert bot.calls == [22]


def test_reply_plus_unverified_numeric_keeps_reply(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """An unknown ID (reason text starting with a number) keeps the reply."""
    _stub_cache(monkeypatch)
    bot = _FakeBot()
    assert _run(ex.extract_target(_ctx(_reply_from(11)), ["22"], cast("Any", bot))) == (
        11,
        "Reply",
    )
    assert bot.calls == [22]


def test_reply_plus_restated_id_keeps_reply(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Restating the quoted user's ID changes nothing."""
    _stub_cache(monkeypatch, names={11: "Eleven"})
    bot = _FakeBot()
    assert _run(ex.extract_target(_ctx(_reply_from(11)), ["11"], cast("Any", bot))) == (
        11,
        "Reply",
    )


def test_reply_plus_verified_username_overrides(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_cache(monkeypatch)
    bot = _FakeBot()
    bot.chats["@dude"] = _alive_user(99, "Dude", username="dude")
    assert _run(
        ex.extract_target(_ctx(_reply_from(11)), ["@dude"], cast("Any", bot))
    ) == (99, "Dude")


def test_reply_plus_stale_cached_username_keeps_reply(
    monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    """A cached username is not a live verification, so it cannot override a quote."""
    _stub_cache(monkeypatch)
    bot = _FakeBot()

    async def _no_hit(username: str):
        return None

    async def _stale(username: str):
        return (42, "Ghost")

    monkeypatch.setattr(db.mtproto, "resolve_username", _no_hit)
    monkeypatch.setattr(db.mtproto, "is_available", lambda: False)
    monkeypatch.setattr(db.users_cache, "get_by_username", _stale)
    assert _run(
        ex.extract_target(_ctx(_reply_from(11)), ["@ghost"], cast("Any", bot))
    ) == (11, "Reply")


def test_reply_plus_group_chat_never_overrides(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """A numeric ID resolving to a group (title, no first_name) keeps reply."""
    _stub_cache(monkeypatch)
    bot = _FakeBot()
    bot.chats[22] = SimpleNamespace(id=22, first_name=None, username=None, type="group")
    assert _run(ex.extract_target(_ctx(_reply_from(11)), ["22"], cast("Any", bot))) == (
        11,
        "Reply",
    )


def test_reply_plus_partial_name_keeps_reply_by_default(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Fuzzy names never override a quote on moderation paths."""
    _stub_cache(monkeypatch, found=[{"user_id": 55, "first_name": "Daniel"}])
    assert _run(ex.extract_target(_ctx(_reply_from(11)), ["dan"], None)) == (
        11,
        "Reply",
    )


def test_prefer_explicit_wins_for_read_only_views(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """/check shows who was typed, even fuzzy; falls back to reply on miss."""
    _stub_cache(monkeypatch, found=[{"user_id": 55, "first_name": "Daniel"}])
    assert _run(
        ex.extract_target(_ctx(_reply_from(11)), ["dan"], None, prefer_explicit=True)
    ) == (55, "Daniel")
    assert _run(
        ex.extract_target(_ctx(_reply_from(11)), ["nobody"], None, prefer_explicit=True)
    ) == (11, "Reply")


def test_mod_target_consumed_matrix(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """extract_mod_target reports whether args[0] named the target."""
    _stub_cache(monkeypatch, names={22: "Twentytwo", 42: "Cached"})
    bot = _FakeBot()
    bot.chats[22] = _alive_user(22, "Twentytwo")
    assert _run(ex.extract_mod_target(_ctx(_msg()), ["42"], cast("Any", bot))) == (
        (42, "Cached"),
        True,
    )
    assert _run(
        ex.extract_mod_target(_ctx(_reply_from(11)), ["22"], cast("Any", bot))
    ) == ((22, "Twentytwo"), True)
    assert _run(
        ex.extract_mod_target(_ctx(_reply_from(11)), ["11"], cast("Any", bot))
    ) == ((11, "Reply"), False)
    assert _run(ex.extract_mod_target(_ctx(_reply_from(11)), [], None)) == (
        (11, "Reply"),
        False,
    )
    assert _run(ex.extract_mod_target(_ctx(None), [], None)) == (
        (None, None),
        False,
    )


def test_username_falls_back_to_mtproto(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Bot API misses some live usernames; exact MTProto resolve is next."""
    _stub_cache(monkeypatch)
    bot = _FakeBot()

    async def _hit(username: str):
        assert username == "ghost"
        return (42, "Ghost", "ghost")

    monkeypatch.setattr(db.mtproto, "resolve_username", _hit)
    assert _run(ex.extract_target(_ctx(_msg()), ["@ghost"], cast("Any", bot))) == (
        42,
        "Ghost",
    )


def test_moderation_never_uses_a_cached_username_when_mtproto_is_down(
    monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    """A stale holder must never be actioned just because both resolvers miss."""
    _stub_cache(monkeypatch)
    bot = _FakeBot()

    async def _no_hit(username: str):
        return None

    async def _cached(username: str):
        raise AssertionError("moderation must not consult a cached username")

    monkeypatch.setattr(db.mtproto, "resolve_username", _no_hit)
    monkeypatch.setattr(db.mtproto, "is_available", lambda: False)
    monkeypatch.setattr(db.users_cache, "get_by_username", _cached)
    assert _run(ex.extract_target(_ctx(_msg()), ["@ghost"], cast("Any", bot))) == (
        None,
        None,
    )


def test_read_only_view_still_uses_a_cached_username_during_an_outage(
    monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    """/check may show an observed username even when MTProto is unavailable."""
    _stub_cache(monkeypatch)
    bot = _FakeBot()

    async def _no_hit(username: str):
        return None

    async def _cached(username: str):
        return (42, "Ghost")

    monkeypatch.setattr(db.mtproto, "resolve_username", _no_hit)
    monkeypatch.setattr(db.mtproto, "is_available", lambda: False)
    monkeypatch.setattr(db.users_cache, "get_by_username", _cached)
    assert _run(
        ex.extract_target(
            _ctx(_msg()), ["@ghost"], cast("Any", bot), prefer_explicit=True
        )
    ) == (42, "Ghost")


def test_cached_username_is_ignored_while_mtproto_is_live(
    monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    """A live resolver that misses must not fall back to a stale cache entry."""
    _stub_cache(monkeypatch)
    bot = _FakeBot()

    async def _no_hit(username: str):
        return None

    async def _must_not_run(username: str):
        raise AssertionError("cache must not override a live miss")

    monkeypatch.setattr(db.mtproto, "resolve_username", _no_hit)
    monkeypatch.setattr(db.mtproto, "is_available", lambda: True)
    monkeypatch.setattr(db.users_cache, "get_by_username", _must_not_run)
    assert _run(ex.extract_target(_ctx(_msg()), ["@ghost"], cast("Any", bot))) == (
        None,
        None,
    )


def test_username_bot_hit_skips_mtproto(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _stub_cache(monkeypatch)
    bot = _FakeBot()
    bot.chats["@someone"] = _alive_user(77, "Some", username="Someone")

    async def _boom(username: str):
        raise AssertionError("must not run")

    monkeypatch.setattr(db.mtproto, "resolve_username", _boom)
    assert _run(ex.extract_target(_ctx(_msg()), ["@someone"], cast("Any", bot))) == (
        77,
        "Some",
    )


def test_a_reassigned_username_cache_hit_falls_through_to_live_resolve(
    monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    """A peer-storage hit for the previous holder must never be targeted.

    Telegram reassigns released usernames. Kurigram can answer
    get_chat("@name") from peer storage with the previous holder, whose
    current username no longer equals the typed token; only the live
    exact resolve may decide who holds the name now.
    """
    _stub_cache(monkeypatch)
    bot = _FakeBot()
    bot.chats["@newname"] = _alive_user(111, "Old", username="oldname")

    async def _hit(username: str):
        assert username == "newname"
        return (222, "New", "newname")

    monkeypatch.setattr(db.mtproto, "resolve_username", _hit)
    assert _run(ex.extract_target(_ctx(_msg()), ["@newname"], cast("Any", bot))) == (
        222,
        "New",
    )


def test_a_username_hit_that_dropped_the_name_is_a_miss(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """A cached holder who no longer carries the name is not a live hit."""
    _stub_cache(monkeypatch)
    bot = _FakeBot()
    bot.chats["@gone"] = _alive_user(111, "Old", username=None)

    async def _no_hit(username: str):
        return None

    monkeypatch.setattr(db.mtproto, "resolve_username", _no_hit)
    monkeypatch.setattr(db.mtproto, "is_available", lambda: True)
    assert _run(ex.extract_target(_ctx(_msg()), ["@gone"], cast("Any", bot))) == (
        None,
        None,
    )


def test_a_stale_username_hit_never_overrides_the_reply(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The verified-override path requires the live holder, not a stale hit."""
    _stub_cache(monkeypatch)
    bot = _FakeBot()
    bot.chats["@newname"] = _alive_user(111, "Old", username="oldname")

    async def _no_hit(username: str):
        return None

    monkeypatch.setattr(db.mtproto, "resolve_username", _no_hit)
    assert _run(
        ex.extract_target(_ctx(_reply_from(11)), ["@newname"], cast("Any", bot))
    ) == (11, "Reply")


def test_parse_user_id_token_rejects_chats_and_malformed_tokens() -> None:
    """Only a positive decimal token names a Telegram user."""
    assert ex.parse_user_id_token("42") == 42
    assert ex.parse_user_id_token("-1001234567890") is None
    assert ex.parse_user_id_token("--100") is None
    assert ex.parse_user_id_token("4x2") is None
    assert ex.parse_user_id_token("0") is None
    # * Python rejects an integer conversion beyond a few thousand digits;
    # * a pasted giant token is invalid input, not a handler crash.
    assert ex.parse_user_id_token("1" * 5000) is None


def test_first_arg_looks_like_target_is_shape_only() -> None:
    """Target-shaped first tokens refuse instead of falling back to the reply.

    The shape check never parses the number: a negative chat id, zero,
    and an overlong digit token are still target-shaped, so the refusal
    gate fires for them exactly like a real user id.
    """
    assert ex.first_arg_looks_like_target([]) is False
    assert ex.first_arg_looks_like_target(["@"]) is False
    assert ex.first_arg_looks_like_target(["alice"]) is False
    assert ex.first_arg_looks_like_target(["reason", "@alice"]) is False
    assert ex.first_arg_looks_like_target(["42"]) is True
    assert ex.first_arg_looks_like_target(["-1001234567890"]) is True
    assert ex.first_arg_looks_like_target(["0"]) is True
    assert ex.first_arg_looks_like_target(["1" * 5000]) is True
    assert ex.first_arg_looks_like_target(["@alice"]) is True


def test_a_negative_chat_id_is_not_a_moderation_target(monkeypatch) -> None:
    """A group or channel ID can never be the target of a moderation action."""
    _stub_cache(monkeypatch)
    bot = _FakeBot()

    assert _run(
        ex.extract_target(_ctx(_msg()), ["-1001234567890"], cast("Any", bot))
    ) == (None, None)
    assert bot.calls == []


def test_a_malformed_signed_token_does_not_raise(monkeypatch) -> None:
    """The old shape check let ``--100`` reach ``int()`` and raise."""
    _stub_cache(monkeypatch)
    assert _run(ex.extract_target(_ctx(_msg()), ["--100"], None)) == (None, None)


def test_a_username_resolving_to_a_group_is_not_a_user(monkeypatch) -> None:
    """A public group or channel username must not become a moderation target."""
    _stub_cache(monkeypatch)
    bot = _FakeBot()
    bot.chats["@somegroup"] = SimpleNamespace(
        id=-1001234567890,
        first_name=None,
        username="somegroup",
        type="supergroup",
    )

    assert _run(ex.extract_target(_ctx(_msg()), ["@somegroup"], cast("Any", bot))) == (
        None,
        None,
    )


def test_a_group_sender_chat_is_not_a_reply_target(monkeypatch) -> None:
    """A quoted group message names no user, so the reply path yields nobody."""
    _stub_cache(monkeypatch)
    reply = _msg()
    reply.reply_to_message = SimpleNamespace(
        from_user=None,
        sender_chat=SimpleNamespace(id=-1001234567890, type="supergroup"),
    )

    assert _run(ex.extract_target(_ctx(reply), [], None)) == (None, None)


def test_the_telegram_service_account_reply_is_not_a_target(monkeypatch) -> None:
    """The service account falls through even when the message names a chat."""
    _stub_cache(monkeypatch)
    reply = _msg()
    reply.reply_to_message = SimpleNamespace(
        from_user=_user(777000, "Telegram"),
        sender_chat=SimpleNamespace(id=-1001234567890, type="supergroup"),
    )

    assert _run(ex.extract_target(_ctx(reply), [], None)) == (None, None)
