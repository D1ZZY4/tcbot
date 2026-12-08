# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Measurement primitives: statistics, runners, and the report table.

Every case is a callable measured in batches with ``perf_counter_ns``. A
batch duration is divided by its iteration count before statistics are
taken, so each reported value is a per-operation latency in milliseconds.
"""

from __future__ import annotations

import asyncio
import os
import statistics
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

# * Warm-up calls discarded before the measured samples. They let the
# * catalog load, the caches allocate their first entries, and the event loop
# * create its process-wide semaphores.
_WARMUP: int = 20


@dataclass(frozen=True)
class SyncCase:
    """One synchronous workload measured without an event loop."""

    name: str
    op: Callable[[], object]


@dataclass(frozen=True)
class AsyncCase:
    """One asynchronous workload measured inside a single event loop."""

    name: str
    op: Callable[[], Awaitable[object]]


def iterations_for(name: str, default: int) -> int:
    """Return the per-sample iteration count of one case.

    Cheap operations need many repetitions to rise above timer noise;
    fan-out and database admission do real scheduling work and stay close
    to the default so a run stays short.
    """
    if name.startswith(("text:", "cache:", "i18n:")):
        return default * 10
    if name.startswith("rich:"):
        return default
    return max(1, default // 10)


def _percentile(ordered: list[float], fraction: float) -> float:
    """Return the nearest-rank percentile of an already ordered sample.

    Nearest rank is deliberate: with thirty samples an interpolated value
    would suggest precision the sample does not carry.
    """
    index = max(0, min(len(ordered) - 1, round(fraction * (len(ordered) - 1))))
    return ordered[index]


def summarize(name: str, samples_ns: list[int], iterations: int) -> dict[str, Any]:
    """Reduce measured batch durations to per-operation statistics."""
    per_op_ms = sorted(sample / iterations / 1_000_000 for sample in samples_ns)
    median = statistics.median(per_op_ms)
    return {
        "name": name,
        "samples": len(per_op_ms),
        "iterations": iterations,
        "min_ms": per_op_ms[0],
        "max_ms": per_op_ms[-1],
        "mean_ms": statistics.mean(per_op_ms),
        "median_ms": median,
        "p50_ms": _percentile(per_op_ms, 0.50),
        "p75_ms": _percentile(per_op_ms, 0.75),
        "p90_ms": _percentile(per_op_ms, 0.90),
        "p95_ms": _percentile(per_op_ms, 0.95),
        "p99_ms": _percentile(per_op_ms, 0.99),
        "ops_per_s": 1000.0 / median if median else float("inf"),
    }


def measure_sync(case: SyncCase, *, samples: int, iterations: int) -> dict[str, Any]:
    """Run one synchronous case and return its summary."""
    for _ in range(_WARMUP):
        case.op()
    measured: list[int] = []
    for _ in range(samples):
        started = time.perf_counter_ns()
        for _ in range(iterations):
            case.op()
        measured.append(time.perf_counter_ns() - started)
    return summarize(case.name, measured, iterations)


def measure_async(case: AsyncCase, *, samples: int, iterations: int) -> dict[str, Any]:
    """Run one asynchronous case inside one loop and return its summary."""

    async def _run() -> list[int]:
        for _ in range(_WARMUP):
            await case.op()
        measured: list[int] = []
        for _ in range(samples):
            started = time.perf_counter_ns()
            for _ in range(iterations):
                await case.op()
            measured.append(time.perf_counter_ns() - started)
        return measured

    return summarize(case.name, asyncio.run(_run()), iterations)


def run_all(
    sync_cases: list[SyncCase],
    async_cases: list[AsyncCase],
    *,
    samples: int,
    iterations: int,
) -> list[dict[str, Any]]:
    """Measure every case and return one summary per case, in input order."""
    results = [
        measure_sync(
            case, samples=samples, iterations=iterations_for(case.name, iterations)
        )
        for case in sync_cases
    ]
    results.extend(
        measure_async(
            case, samples=samples, iterations=iterations_for(case.name, iterations)
        )
        for case in async_cases
    )
    return results


def load_average() -> tuple[float, float, float] | None:
    """Return the host load averages, or None when the platform has none.

    A run beside other work measures contention, not the code: the recorded
    load is what lets a reader tell a baseline from a busy-host sample.
    """
    try:
        return os.getloadavg()
    except AttributeError, OSError:
        return None


def print_table(results: list[dict[str, Any]]) -> None:
    """Print the summaries as one aligned text table."""
    heading = (
        "case",
        "n",
        "it",
        "min ms",
        "p50 ms",
        "mean ms",
        "p75 ms",
        "p90 ms",
        "p95 ms",
        "p99 ms",
        "max ms",
        "ops/s",
    )
    rows = [
        (
            str(result["name"]),
            str(result["samples"]),
            str(result["iterations"]),
            f"{result['min_ms']:.4f}",
            f"{result['p50_ms']:.4f}",
            f"{result['mean_ms']:.4f}",
            f"{result['p75_ms']:.4f}",
            f"{result['p90_ms']:.4f}",
            f"{result['p95_ms']:.4f}",
            f"{result['p99_ms']:.4f}",
            f"{result['max_ms']:.4f}",
            f"{result['ops_per_s']:.0f}",
        )
        for result in results
    ]
    widths = [max(len(row[index]) for row in (heading, *rows)) for index in range(12)]
    for row in (heading, *rows):
        print("  ".join(cell.ljust(widths[index]) for index, cell in enumerate(row)))
