# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Profiling entry points for the hot paths.

``cpu`` runs yappi over every workload and prints the function stats.
``workload`` keeps the same workloads running for a bounded time so an
external profiler can attach:

- py-spy: ``uv run py-spy record -o /tmp/tcbot.svg -- uv run python -m benchmarks.profiles workload``
- memray: ``uv run memray run -o /tmp/tcbot.bin -m benchmarks.profiles workload``

``serve`` runs the health endpoint on a loopback port for the locust load
test in ``locustfile.py``.
"""

from __future__ import annotations

import argparse
import asyncio
import threading
import time

import yappi

from benchmarks.hot_paths import async_cases, sync_cases
from benchmarks.measure import AsyncCase, SyncCase

_SERVE_HOST = "127.0.0.1"
_SERVE_PORT = 5099


def _round(sync: list[SyncCase], asyncs: list[AsyncCase]) -> None:
    """Run one round of every workload."""
    for case in sync:
        for _ in range(50):
            case.op()

    async def _run_async() -> None:
        for case in asyncs:
            for _ in range(5):
                await case.op()

    asyncio.run(_run_async())


def _drive(seconds: float) -> None:
    """Run rounds until the deadline passes.

    Cases are built once: rebuilding them per round would put fragment
    rendering, table construction, and catalog loading inside the profile
    being sampled instead of the workloads themselves.
    """
    sync = sync_cases()
    asyncs = async_cases()
    deadline = time.monotonic() + max(seconds, 0.0)
    while time.monotonic() < deadline:
        _round(sync, asyncs)


def cpu(seconds: float) -> None:
    """Profile the workloads with yappi and print the function stats."""
    yappi.set_clock_type("cpu")
    yappi.start()
    try:
        _drive(seconds)
    finally:
        yappi.stop()
    yappi.get_func_stats().print_all()


def workload(seconds: float) -> None:
    """Keep the workloads running for an external profiler to sample."""
    _drive(seconds)


def serve(seconds: float) -> None:
    """Serve the health endpoint on loopback for the load test, then stop.

    The Werkzeug server owns its thread, so the command ends on its own and
    never touches the configured keep-alive port.
    """
    from werkzeug.serving import make_server  # noqa: PLC0415 (tooling-only import)

    # * The private Flask instance is the only handle the module exposes;
    # * this runs it locally for load measurement, never in a deployment.
    from tcbot.alive import _app  # noqa: PLC0415

    # * Threaded like the production keep-alive server: a single-threaded
    # * server resets queued locust connections once two users overlap.
    server = make_server(_SERVE_HOST, _SERVE_PORT, _app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, name="bench-health")
    thread.start()
    print(f"serving http://{_SERVE_HOST}:{_SERVE_PORT}/health for {seconds:.0f}s")
    try:
        time.sleep(max(seconds, 0.0))
    finally:
        server.shutdown()
        thread.join()


def main(argv: list[str] | None = None) -> int:
    """Dispatch one profiling entry point."""
    parser = argparse.ArgumentParser(prog="benchmarks.profiles", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, description in (
        ("cpu", "profile the workloads with yappi"),
        ("workload", "run the workloads for an external profiler"),
        ("serve", "serve the health endpoint for the load test"),
    ):
        command = commands.add_parser(name, help=description)
        command.add_argument(
            "--seconds", type=float, default=3.0, help="how long to run"
        )
    args = parser.parse_args(argv)
    if args.command == "cpu":
        cpu(args.seconds)
    elif args.command == "workload":
        workload(args.seconds)
    else:
        serve(args.seconds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
