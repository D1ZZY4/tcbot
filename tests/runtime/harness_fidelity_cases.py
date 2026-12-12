# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""The legacy adapter must never rewrite a real application call."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from tcbot.modules.helper.context import Ctx
from tests.conftest import _adapt_legacy, _LegacyCtx


def test_a_real_ctx_keeps_its_second_domain_argument() -> None:
    """A migrated helper called with (ctx, target) must receive both."""
    seen: list[tuple[Any, ...]] = []

    def probe(ctx: Any, target: Any) -> Any:
        seen.append((ctx, target))
        return target

    adapted = _adapt_legacy(probe, 0)
    ctx = Ctx(client=SimpleNamespace(id=1))
    target = SimpleNamespace(id=9)
    assert adapted(ctx, target) is target
    assert seen == [(ctx, target)]


def test_a_real_ctx_is_never_wrapped_on_its_own() -> None:
    """A single real Ctx is passed through untouched."""
    seen: list[Any] = []

    def probe(ctx: Any) -> None:
        seen.append(ctx)

    adapted = _adapt_legacy(probe, 0)
    ctx = Ctx(client=SimpleNamespace(id=1))
    adapted(ctx)
    assert seen == [ctx]


def test_a_genuine_legacy_pair_still_collapses() -> None:
    """The compatibility path for old (update, ctx) calls remains intact."""
    seen: list[Any] = []

    def probe(ctx: Any) -> None:
        seen.append(ctx)

    adapted = _adapt_legacy(probe, 0)
    update = SimpleNamespace(effective_user=SimpleNamespace(id=7))
    legacy_ctx = SimpleNamespace(bot=SimpleNamespace(id=1), user_data={})
    adapted(update, legacy_ctx)
    assert len(seen) == 1
    assert isinstance(seen[0], _LegacyCtx)
    assert seen[0].effective_user.id == 7
