# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Probe ownership: a stale CLOSED call must not settle another caller's probe."""

from __future__ import annotations

import asyncio

import pytest

from tcbot.utils.circuit_breaker import CircuitBreaker, CircuitState


async def _hold_until_resume(
    started: asyncio.Event, resume: asyncio.Event, exc: Exception | None = None
) -> str:
    """Admit through CLOSED, then wait until the test resumes the call."""
    started.set()
    await resume.wait()
    if exc is not None:
        raise exc
    return "ok"


async def _scenario(
    exc: Exception | None = None, *, transitive: bool = True
) -> tuple[CircuitBreaker, bool]:
    """Finish a stale CLOSED call while another caller holds the HALF_OPEN probe."""
    cb = CircuitBreaker("x", failure_threshold=5, recovery_timeout=60.0)
    started = asyncio.Event()
    resume = asyncio.Event()
    call = cb.call(
        _hold_until_resume(started, resume, exc),
        count_failure=(lambda _e: True) if transitive else (lambda _e: False),
    )
    task = asyncio.create_task(call)
    await started.wait()

    cb._state = CircuitState.HALF_OPEN
    acquired = cb.try_acquire()
    resume.set()
    if exc is not None:
        with pytest.raises(type(exc)):
            await task
    else:
        assert await task == "ok"
    return cb, acquired


def test_stale_closed_success_keeps_another_callers_probe() -> None:
    cb, acquired = asyncio.run(_scenario())
    assert acquired is True
    assert cb._half_open_probe_in_flight is True
    assert cb.peek_state() is CircuitState.HALF_OPEN


def test_stale_closed_timeout_does_not_reopen_the_circuit() -> None:
    cb, acquired = asyncio.run(_scenario(TimeoutError("down")))
    assert acquired is True
    assert cb._half_open_probe_in_flight is True
    assert cb.peek_state() is CircuitState.HALF_OPEN
    assert cb._failure_count == 1


def test_stale_closed_refusal_does_not_close_another_callers_probe() -> None:
    cb, acquired = asyncio.run(_scenario(ValueError("refused"), transitive=False))
    assert acquired is True
    assert cb._half_open_probe_in_flight is True
    assert cb.peek_state() is CircuitState.HALF_OPEN


def test_release_probe_ignores_a_non_owner() -> None:
    cb = CircuitBreaker("x", failure_threshold=1, recovery_timeout=60.0)
    cb._state = CircuitState.HALF_OPEN
    assert cb.try_acquire() is True

    cb.release_probe(reached_service=True, owns_probe=False)

    assert cb._half_open_probe_in_flight is True
    assert cb.peek_state() is CircuitState.HALF_OPEN


def test_owner_success_still_closes_the_circuit() -> None:
    cb = CircuitBreaker("x", failure_threshold=1, recovery_timeout=60.0)
    cb._state = CircuitState.HALF_OPEN
    assert cb.try_acquire() is True

    cb.record_success(owns_probe=True)

    assert cb._half_open_probe_in_flight is False
    assert cb.peek_state() is CircuitState.CLOSED
