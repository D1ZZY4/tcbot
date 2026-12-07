# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""A finished warn prompt must not keep live Done or Skip buttons."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from tcbot.modules.helper.pipelines import mod_action_steps as steps


class _Query:
    def __init__(self) -> None:
        self.answers = 0

    async def answer(self, *_args: Any, **_kwargs: Any) -> None:
        self.answers += 1


def _recorder(cleared: list[Any]) -> Any:
    async def _clear(q: Any, text: str, **kwargs: Any) -> bool:
        cleared.append((q, text, kwargs))
        return True

    return _clear


def _flow() -> tuple[Any, _Query, Any]:
    """Build a warn flow double; the prompt edit is patched at the module."""

    def _live(_ctx: Any) -> bool:
        return True

    async def _recheck(_ctx: Any) -> bool:
        return True

    async def _exec(_ctx: Any) -> None:
        return None

    q = _Query()
    ctx = SimpleNamespace(
        callback_query=q,
        effective_user=SimpleNamespace(id=1),
        effective_message=None,
        user_data={},
    )
    flow = object.__new__(steps._ModActionFlow)  # type: ignore[attr-defined]
    flow.action = "warn"
    flow.executor = _exec
    flow._exec_key = "warn_executing"
    flow._step_key = "warn_step"
    flow._proof_msgs_key = "warn_proof_msgs"
    flow._prompt_chat_key = "warn_prompt_chat"
    flow._prompt_id_key = "warn_prompt_id"
    flow._callback_is_live = _live  # type: ignore[method-assign]
    flow._recheck_tapper = _recheck  # type: ignore[method-assign]
    ctx.user_data["warn_proof_msgs"] = [object()]
    ctx.user_data["warn_step"] = "proof"
    return flow, q, ctx


@pytest.mark.parametrize("handler", ["_on_done_proof", "_on_skip_proof"])
def test_a_finished_warn_prompt_clears_its_keyboard(
    monkeypatch: pytest.MonkeyPatch, handler: str
) -> None:
    cleared: list[Any] = []
    monkeypatch.setattr(steps, "safe_edit_cb", _recorder(cleared))
    flow, q, ctx = _flow()

    asyncio.run(getattr(flow, handler)(ctx))

    # * Rich buttons live in the message content, so the prompt must be
    # * replaced (one edit of the tapped query), not just have its native
    # * keyboard cleared.
    assert [entry[0] for entry in cleared] == [q]
    assert cleared[0][1]
    assert cleared[0][2].get("clear_markup") is True
