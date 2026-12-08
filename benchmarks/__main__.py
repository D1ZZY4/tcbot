# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Run the benchmark suite: ``uv run python -m benchmarks``."""

from __future__ import annotations

import argparse
import json

from benchmarks.hot_paths import async_cases, sync_cases
from benchmarks.measure import load_average, print_table, run_all


def main(argv: list[str] | None = None) -> int:
    """Run every case and report the measured distribution."""
    parser = argparse.ArgumentParser(prog="benchmarks", description=__doc__)
    parser.add_argument("--samples", type=int, default=30, help="measured batches")
    parser.add_argument(
        "--iterations", type=int, default=100, help="operations per batch"
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)
    samples = max(5, args.samples)
    iterations = max(1, args.iterations)

    results = run_all(
        sync_cases(), async_cases(), samples=samples, iterations=iterations
    )
    load = load_average()
    if args.json:
        print(
            json.dumps(
                {"load_average": load, "results": results}, indent=2, sort_keys=True
            )
        )
        return 0
    if load is not None:
        print("load average (1m 5m 15m): " + " ".join(f"{value:.2f}" for value in load))
    print_table(results)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
