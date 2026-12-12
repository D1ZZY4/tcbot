# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Keep-alive server: Flask health check and metrics endpoint.

The bot receives updates through Kurigram's native long polling, so this
server only serves independent operational endpoints (uptime, health and
optional Prometheus metrics). It never accepts Telegram updates.
"""

from __future__ import annotations

import asyncio
import socket
import threading
from typing import TYPE_CHECKING

import msgspec
from flask import Flask

from tcbot import cfg
from tcbot.database import engine as db_engine
from tcbot.database import mtproto as db_mtproto
from tcbot.database import redis_client
from tcbot.database import scheduler as sched_mod
from tcbot.utils import circuit_breaker as _cb
from tcbot.utils.circuit_breaker import CircuitState
from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import monotonic, utc_now

if TYPE_CHECKING:
    from collections.abc import Callable

log = get_logger(__name__)


# ───────────────────────── Flask App Setup ──────────────────────── #
_app = Flask(__name__)

# * Set by the polling lifecycle around idle(). A keep-alive thread can keep
# * answering while the client has already stopped consuming updates, so the
# * health verdict needs a direct signal instead of inferring liveness from
# * the database and the circuit breakers.
_polling_active: bool = False


def set_polling_active(*, active: bool) -> None:
    """Record whether the Kurigram polling loop is currently running."""
    global _polling_active
    _polling_active = active


# * Last completed live-probe cycle. The Flask thread reads only this
# * snapshot; the async loop refreshes it off the request path, so a
# * health poll never queues on the database pool or Telegram. The
# * sticky is_connected flag alone false-greens during an idle partition:
# * no traffic means the breakers never trip.
_probe_lock = threading.Lock()
_probe_db_ok: bool = False
_probe_tg_ok: bool = False
_probe_at: float = float("-inf")
_PROBE_INTERVAL_S: float = 30.0
# * Three intervals: one missed cycle plus probe timeouts must not flap
# * the verdict, but a dead probe loop must not keep it green forever.
_PROBE_FRESH_S: float = 90.0


def _record_probe(*, db_ok: bool, tg_ok: bool) -> None:
    """Publish one completed probe cycle for the health route to read."""
    global _probe_at, _probe_db_ok, _probe_tg_ok
    with _probe_lock:
        _probe_db_ok = db_ok
        _probe_tg_ok = tg_ok
        _probe_at = monotonic()


async def _probe_database() -> bool:
    """Run one database ping; any failure is a soft False for the snapshot."""
    try:
        await db_engine.ping()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("Health database probe failed: %s", exc)
        return False
    return True


async def _probe_telegram() -> bool:
    """Run one authorized-session Telegram ping for the snapshot."""
    try:
        return await db_mtproto.ping()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("Health Telegram probe failed: %s", exc)
        return False


def _probe_snapshot() -> tuple[bool, bool, bool]:
    """Return ``(fresh, db_ok, tg_ok)`` for the last completed probe cycle.

    A snapshot older than ``_PROBE_FRESH_S`` is not fresh: the probe loop
    is dead or stalled, so the verdict falls back to the sticky flags and
    circuit states instead of trusting (or fearing) stale results.
    """
    with _probe_lock:
        fresh = monotonic() - _probe_at <= _PROBE_FRESH_S
        return fresh, _probe_db_ok, _probe_tg_ok


async def run_health_probe() -> None:
    """Refresh the live-probe snapshot until cancelled at shutdown.

    Both probes are independent (database statement, authorized-session
    RPC), so they gather instead of chaining; each converts its own
    failures to False while cancellation still propagates.
    """
    while True:
        db_ok, tg_ok = await asyncio.gather(_probe_database(), _probe_telegram())
        _record_probe(db_ok=db_ok, tg_ok=tg_ok)
        await asyncio.sleep(_PROBE_INTERVAL_S)


# ──────────────────── Optional Prometheus metrics ───────────────── #
# * prometheus-client is optional (the observability extra); the endpoint
# * registers only when the package is installed. Default process metrics
# * (CPU/RAM/fds) expose what Prometheus scrapes; bot health stays on
# * /health.
try:
    from prometheus_client import CONTENT_TYPE_LATEST, generate_latest  # type: ignore[reportMissingImports]

    _METRICS_RESPONSE: tuple[Callable[[], bytes], str] | None = (
        generate_latest,
        CONTENT_TYPE_LATEST,
    )
except Exception as exc:
    _METRICS_RESPONSE = None
    # * metrics.py warns loudly for the same absence when it is imported
    # * through the cache layer; keep this module's copy at debug so a
    # * standalone import still leaves a trace without double warnings.
    log.debug("Prometheus metrics unavailable; endpoint not registered: %s", exc)

if _METRICS_RESPONSE is not None:
    _generate_latest, _metrics_content_type = _METRICS_RESPONSE

    @_app.route("/metrics")
    def metrics() -> tuple[bytes, int, dict[str, str]]:
        """Expose Prometheus metrics (observability extra only)."""
        try:
            body = _generate_latest()
        except Exception as exc:
            log.debug("Metrics generation failed: %s", exc)
            return b"", 503, {"Content-Type": _metrics_content_type}
        return body, 200, {"Content-Type": _metrics_content_type}


@_app.route("/")
def index() -> str:
    """Keep-alive endpoint that returns OK for basic uptime monitoring."""
    return "OK"


class _HealthPayload(msgspec.Struct):
    """Typed /health body: fixed string fields in a stable key order."""

    status: str
    database: str
    redis: str
    scheduler: str
    circuit_telegram: str
    circuit_database: str
    polling: str
    mtproto: str
    ts: str


def _probe[T](name: str, probe: Callable[[], T], *, fallback: T) -> T:
    """Run one health probe; a raising probe counts as its fallback value.

    The endpoint contract is a JSON verdict plus a status code. One broken
    probe must not replace that with Flask's HTML 500 page, which an uptime
    monitor cannot distinguish from a routing failure.
    """
    try:
        return probe()
    except Exception as exc:
        log.debug("Health probe %s failed: %s", name, exc)
        return fallback


@_app.route("/health")
def health() -> tuple[str, int, dict[str, str]]:
    """Detailed health status as JSON: every core subsystem field plus timestamp.

    Returns HTTP 200 when all core subsystems are ready, 503 when degraded.
    Live database and Telegram pings run off the request path in
    ``run_health_probe``; this route only reads the latest snapshot (plus
    the sticky startup flags and circuit states) so a health poll never
    queues on the pool or the session.
    """
    database_ok = _probe("database", db_engine.is_connected, fallback=False)
    scheduler_ok = _probe("scheduler", sched_mod.is_ready, fallback=False)

    # * is_connected() is a sticky startup flag (never cleared on partition),
    # * so AND it with the live circuit state: after 5 consecutive DB failures
    # * the database breaker opens and the field must read error, matching the
    # * overall verdict below.
    db_state = _probe(
        "circuit_database", _cb.postgres.peek_state, fallback=CircuitState.OPEN
    )
    # * Circuit must be fully CLOSED for the DB to count healthy: HALF_OPEN
    # * (recovery probe pending or timed out) is a degraded state, and OPEN
    # * is a hard failure. peek_state() reads without transitioning, so an
    # * uptime poll cannot silently move OPEN -> HALF_OPEN.
    if db_state is not CircuitState.CLOSED:
        database_ok = False
    # * A fresh probe failure overrides the sticky connected flag: during an
    # * idle partition no traffic trips the breaker, so only the periodic
    # * ping can see a dead database. A stale snapshot is ignored (see
    # * _probe_snapshot) so a wedged probe loop cannot flap the verdict.
    probe_fresh, probe_db_ok, probe_tg_ok = _probe_snapshot()
    if probe_fresh and not probe_db_ok:
        database_ok = False

    if not cfg.redis_url:
        redis_status = "disabled"
    else:
        redis_liveness = _probe("redis", redis_client.liveness, fallback=None)
        redis_status = (
            "ok"
            if redis_liveness is True
            else "error"
            if redis_liveness is False
            else "unknown"
        )

    tg_state = _probe(
        "circuit_telegram", _cb.telegram.peek_state, fallback=CircuitState.OPEN
    )
    polling_ok = _polling_active
    mtproto_ok = _probe("mtproto", db_mtproto.is_available, fallback=False)
    if probe_fresh and not probe_tg_ok:
        mtproto_ok = False

    # * Both circuits must be fully CLOSED for their subsystem to count
    # * healthy: HALF_OPEN (recovery probe pending or timed out) is degraded
    # * on either side, and OPEN is a hard failure. Redis stays a hint-only
    # * field by design: the bot serves fully from the in-memory layer when
    # * Redis is down, so a Redis outage must not page the instance.
    overall = (
        "ok"
        if (
            database_ok
            and scheduler_ok
            and polling_ok
            and mtproto_ok
            and tg_state is CircuitState.CLOSED
            and db_state is CircuitState.CLOSED
        )
        else "degraded"
    )
    payload = _HealthPayload(
        status=overall,
        database="ok" if database_ok else "error",
        redis=redis_status,
        scheduler="ok" if scheduler_ok else "error",
        circuit_telegram=str(getattr(tg_state, "value", "open")),
        circuit_database=str(getattr(db_state, "value", "open")),
        polling="ok" if polling_ok else "error",
        mtproto="ok" if mtproto_ok else "error",
        ts=utc_now().isoformat(timespec="seconds"),
    )
    code = 200 if overall == "ok" else 503
    return (
        msgspec.json.encode(payload).decode("utf-8"),
        code,
        {"Content-Type": "application/json"},
    )


# ──────────────────────── Server Execution ──────────────────────── #
# * Blocking call: must run in a separate thread, never on the event loop.
_keepalive_started: bool = False


def _run() -> None:
    """Start the Flask server with production-safe settings."""
    _app.run(
        host=cfg.bind_host,
        port=cfg.port,
        debug=False,
        use_reloader=False,
        threaded=True,
    )


# ─────────────────────────── Public API ─────────────────────────── #
def start_keepalive() -> None:
    """Launch the Flask server in a daemon thread.

    Probes the port first: a bind failure inside the daemon thread would
    only surface as a thread traceback while the bot runs on headless
    (no health checks). Fail fast at startup instead.
    """
    global _keepalive_started
    if _keepalive_started:
        raise RuntimeError("Keep-alive server was already started.")
    # * Resolve the bind address first so the probe uses the same address
    # * family Werkzeug will: an AF_INET-only probe would refuse a valid
    # * IPv6 bind host before the server ever starts.
    try:
        infos = socket.getaddrinfo(cfg.bind_host, cfg.port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise RuntimeError(
            f"Keep-alive bind host {cfg.bind_host!r} does not resolve: {exc}"
        ) from exc
    if not infos:
        raise RuntimeError(f"Keep-alive bind host {cfg.bind_host!r} does not resolve.")
    family, _type, _proto, _canonname, sockaddr = infos[0]
    probe = socket.socket(family, socket.SOCK_STREAM)
    try:
        # * Werkzeug binds with SO_REUSEADDR. Without it the probe fails on a
        # * port left in TIME_WAIT by a restart even though the real bind
        # * would have succeeded, aborting bot startup for no real conflict.
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(sockaddr)
    except OSError as exc:
        raise RuntimeError(f"Keep-alive port {cfg.port} is unavailable: {exc}") from exc
    finally:
        probe.close()
    t = threading.Thread(
        target=_run,
        name="keepalive",
        daemon=True,
    )
    t.start()
    _keepalive_started = True
    log.info("Keep-alive server started on %s:%d", cfg.bind_host, cfg.port)
