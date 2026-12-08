# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Pytest benchmark suite over the service-free hot paths.

Run with ``uv run pytest benchmarks -q``. The cases are the same workloads
the standalone harness measures, timed by the pytest-benchmark fixture.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from benchmarks.hot_paths import sync_cases

if TYPE_CHECKING:
    from benchmarks.measure import SyncCase


@pytest.mark.parametrize("case", sync_cases(), ids=lambda case: case.name)
def test_hot_path(benchmark: Any, case: SyncCase) -> None:
    """Time one workload and keep its result observable."""
    result = benchmark(case.op)

    assert result is not None or case.name.startswith(("cache:", "text:"))
