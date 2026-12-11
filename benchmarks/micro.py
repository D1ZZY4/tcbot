# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""pyperf microbenchmarks for the service-free hot paths.

Run with ``uv run python -m benchmarks.micro``; add ``--fast`` for a short
calibration while iterating. Workers are started with ``-m`` so the package
initializer keeps the hermetic environment in every process.
"""

from __future__ import annotations

import time

import pyperf

from tcbot.modules.helper.rich.block import blocks
from tcbot.utils.text import display_width

_ASCII = "the quick brown fox jumps over the lazy dog " * 5
_WIDE = "漢字かな交じり文🙂" * 40
_FRAGMENT = "Intro line\n\n- first\n- second\n\n1. one\n2. two"


def _display_ascii(loops: int) -> float:
    """Time ``loops`` ASCII width reads."""
    started = time.perf_counter()
    for _ in range(loops):
        display_width(_ASCII)
    return time.perf_counter() - started


def _display_wide(loops: int) -> float:
    """Time ``loops`` CJK+emoji width reads."""
    started = time.perf_counter()
    for _ in range(loops):
        display_width(_WIDE)
    return time.perf_counter() - started


def _blocks_fragment(loops: int) -> float:
    """Time ``loops`` conversions of a multiline fragment to rich blocks."""
    started = time.perf_counter()
    for _ in range(loops):
        blocks(_FRAGMENT)
    return time.perf_counter() - started


def main() -> None:
    """Register the microbenchmarks with pyperf and run them."""
    runner = pyperf.Runner(program_args=("-m", "benchmarks.micro"))
    runner.bench_time_func("text.display_width ascii", _display_ascii)
    runner.bench_time_func("text.display_width cjk+emoji", _display_wide)
    runner.bench_time_func("rich.blocks fragment", _blocks_fragment)
    # * Registration alone runs nothing: parse_args is the pyperf trigger
    # * that calibrates, spawns workers, and honors --fast.
    runner.parse_args()


if __name__ == "__main__":
    main()
