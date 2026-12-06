# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Join enforcement shares one global concurrency bound instead of one per update."""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace
from typing import Any

from tcbot import cfg
from tcbot.modules import greeting as greeting_mod


def _update(member_count: int) -> SimpleNamespace:
    members = [
        SimpleNamespace(id=i, first_name=f"M{i}", username=None)
        for i in range(member_count)
    ]
    return SimpleNamespace(
        effective_message=SimpleNamespace(new_chat_members=members),
        effective_chat=SimpleNamespace(id=-100),
        effective_user=SimpleNamespace(id=1),
    )


def test_join_gate_is_one_per_loop_singleton(monkeypatch: Any) -> None:
    made: list[object] = []
    real_sem = asyncio.Semaphore

    class _CountingSemaphore(real_sem):  # type: ignore[misc, valid-type]
        def __init__(self, value: int = 1, *args: Any, **kwargs: Any) -> None:
            made.append(self)
            super().__init__(value, *args, **kwargs)

    async def _noop(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(asyncio, "Semaphore", _CountingSemaphore)
    monkeypatch.setattr(greeting_mod, "_handle_member", _noop)
    monkeypatch.setattr(greeting_mod, "cfg", dataclasses.replace(cfg, main_group=-100))

    async def _run() -> asyncio.Semaphore:
        await greeting_mod.on_new_member(
            _update(2),  # type: ignore[arg-type]
            SimpleNamespace(bot=object()),
        )
        return greeting_mod._join_gate()

    gate = asyncio.run(_run())

    assert not hasattr(greeting_mod, "_join_sem")
    # * One gate per running loop, shared by every member of the batch.
    # * Other subsystems (the database admission gate) also construct
    # * semaphores on this loop, so count only the join gate itself.
    assert made.count(gate) == 1
    assert isinstance(gate, real_sem)


def test_join_batch_still_bounded(monkeypatch: Any) -> None:
    state: dict[str, int] = {"inflight": 0, "peak": 0}

    async def _slow(*args: Any, **kwargs: Any) -> None:
        state["inflight"] += 1
        state["peak"] = max(state["peak"], state["inflight"])
        try:
            await asyncio.sleep(0.01)
        finally:
            state["inflight"] -= 1

    monkeypatch.setattr(greeting_mod, "_handle_member", _slow)
    monkeypatch.setattr(greeting_mod, "cfg", dataclasses.replace(cfg, main_group=-100))

    asyncio.run(
        greeting_mod.on_new_member(
            _update(12),  # type: ignore[arg-type]
            SimpleNamespace(bot=object()),
        )
    )

    assert state["peak"] <= 10
    assert state["peak"] >= 2
