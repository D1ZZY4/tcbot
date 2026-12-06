# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Async circuit breaker for external service calls (Telegram API, PostgreSQL)."""

from __future__ import annotations

import itertools
from enum import Enum
from typing import TYPE_CHECKING

from tcbot.utils.logger import get_logger
from tcbot.utils.time_and_date import monotonic

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

log = get_logger(__name__)

_DEFAULT_FAILURE_THRESHOLD: int = 5
_DEFAULT_RECOVERY_TIMEOUT: float = 60.0

# * The attribute that marks an exception as already counted. The marker
# * lives on the exception rather than on the breaker, because a
# * concurrent success on the same breaker would otherwise clear it and
# * the same failure would be counted twice. Built-in exception types do
# * not accept weak references, so a marker object would not work here.
_COUNTED_MARK: str = "_tcbot_counted_failures"

# * Stable per-breaker ids, so the marker on an exception can name the
# * breakers that already counted it.
_BREAKER_MARKER_IDS = itertools.count(1)


class CircuitState(Enum):
    """Operational state of a circuit breaker."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitOpenError(RuntimeError):
    """Raised when a call is attempted while the circuit is OPEN or HALF_OPEN full."""


class CircuitBreaker:
    """Lightweight async circuit breaker with automatic OPEN/HALF_OPEN/CLOSED transitions.

    Args:
        name: Human-readable service name used in log messages.
        failure_threshold: Transient failures before the circuit opens.
            Successes in CLOSED do not reset the count immediately, so a
            partial outage with interleaved successes can still trip the
            breaker. A long run of consecutive successes (twice the
            threshold) decays the lifetime count so spread-out failures
            over months cannot trip on one new blip.
        recovery_timeout: Seconds to wait in OPEN before allowing a probe.

    """

    __slots__ = (
        "_failure_count",
        "_failure_threshold",
        "_half_open_probe_in_flight",
        "_half_open_probe_token",
        "_marker_id",
        "_name",
        "_next_probe_token",
        "_opened_at",
        "_recovery_timeout",
        "_state",
        "_success_streak",
    )

    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = _DEFAULT_FAILURE_THRESHOLD,
        recovery_timeout: float = _DEFAULT_RECOVERY_TIMEOUT,
    ) -> None:
        """Initialise a new circuit breaker for the named service."""
        self._name = name
        self._failure_threshold = failure_threshold
        self._recovery_timeout = recovery_timeout
        self._state: CircuitState = CircuitState.CLOSED
        self._failure_count: int = 0
        self._half_open_probe_in_flight: bool = False
        # * Token of the in-flight HALF_OPEN probe (0 = none). Settlement
        # * must name the token it acquired: a boolean cannot tell a stale
        # * owner's late release from the current probe owner's.
        self._half_open_probe_token: int = 0
        self._next_probe_token: int = 0
        self._opened_at: float = 0.0
        self._success_streak: int = 0
        self._marker_id: int = next(_BREAKER_MARKER_IDS)

    # ── public API ── #

    @property
    def name(self) -> str:
        """Service name for this circuit."""
        return self._name

    @property
    def state(self) -> CircuitState:
        """Current state; auto-transitions OPEN to HALF_OPEN after timeout."""
        if (
            self._state is CircuitState.OPEN
            and monotonic() - self._opened_at >= self._recovery_timeout
        ):
            self._state = CircuitState.HALF_OPEN
            log.info(
                "Circuit [%s]: OPEN -> HALF_OPEN (recovery probe allowed).",
                self._name,
            )
        return self._state

    def peek_state(self) -> CircuitState:
        """Return the effective state WITHOUT mutating the stored one.

        That transition is a side effect of reading ``state``; health and
        monitoring reads must use this so an uptime poll can never flip a
        circuit out of OPEN or consume its single probe. An OPEN circuit
        past its recovery timeout reports HALF_OPEN here, so an idle
        process does not freeze the health verdict at OPEN forever just
        because no traffic arrived to trigger the stored transition.
        """
        if (
            self._state is CircuitState.OPEN
            and monotonic() - self._opened_at >= self._recovery_timeout
        ):
            return CircuitState.HALF_OPEN
        return self._state

    @property
    def admission_headroom(self) -> int:
        """Calls a CLOSED circuit can admit before it trips.

        A worker that claims more targets than this number can deliver leaves
        the surplus slots to be skipped by ``try_acquire`` after the breaker
        opens mid-batch. Those slots consume their retry budget without ever
        reaching Telegram, so batch sizes must respect this window.
        """
        if self._state is not CircuitState.CLOSED:
            return 0
        return max(0, self._failure_threshold - self._failure_count)

    async def call[T](
        self,
        coro: Awaitable[T],
        *,
        count_failure: Callable[[Exception], bool] | None = None,
    ) -> T:
        """Execute *coro* through the circuit breaker.

        Raises:
            CircuitOpenError: Circuit is OPEN; the call was rejected without
                touching the downstream service.
            Any exception the coroutine itself raises (also recorded as a
                failure; the exception propagates to the caller unchanged).

        When *count_failure* is provided it decides whether the exception
        counts toward opening the circuit. An exception the predicate
        rejects releases the half-open probe without recording a failure,
        matching the Telegram fan-out treatment of API refusals: the
        downstream already answered, so the failure counter keeps its
        transient-failure meaning. When omitted, every exception counts,
        which preserves the historical behaviour for other callers.

        The same exception object is counted once. A helper that already
        runs through this breaker must not be wrapped in a second one: the
        exception travels through both levels unchanged, and counting it
        twice would trip the circuit after fewer real failures than the
        threshold promises.

        """
        admitted, probe_token = self.try_acquire_owned()
        if not admitted:
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            raise CircuitOpenError(f"Circuit [{self._name}] is OPEN; call rejected.")
        # * Ownership comes from the acquisition itself, never from a state
        # * read taken beside it: the recovery deadline can cross between two
        # * reads, and a tokenless boolean would then strand the probe flag
        # * this call just set. A cancelled CLOSED call owns no probe and
        # * must not clear a recovery probe held by another caller.
        try:
            result: T = await coro
        except Exception as exc:
            if count_failure is not None and not count_failure(exc):
                self._record_reached_service(probe_token)
            else:
                self._record_failure(exc, probe_token)
            raise exc from None
        except BaseException:
            self._release_probe(probe_token)
            raise

        self._record_success(probe_token)
        return result

    def try_acquire_owned(self) -> tuple[bool, int]:
        """Admit one call and return its probe token (0 when it owns none).

        The token is minted inside the same state read that admits the
        call, so ownership can never disagree with the admission the way a
        separate ``state`` read beside ``try_acquire()`` could when the
        recovery deadline crossed between the two.
        """
        state = self.state
        if state is CircuitState.OPEN:
            return False, 0
        if state is CircuitState.HALF_OPEN:
            if self._half_open_probe_in_flight:
                return False, 0
            return True, self._mint_probe_token()
        return True, 0

    def _mint_probe_token(self) -> int:
        """Mark the single HALF_OPEN probe in flight and return its token."""
        self._next_probe_token += 1
        self._half_open_probe_token = self._next_probe_token
        self._half_open_probe_in_flight = True
        return self._half_open_probe_token

    def try_acquire(self) -> bool:
        """Reserve permission for one call, allowing only one HALF_OPEN probe."""
        admitted, _token = self.try_acquire_owned()
        return admitted

    def _owns_probe(self, probe_token: int) -> bool:
        """Return True when *probe_token* is the in-flight HALF_OPEN probe."""
        return (
            probe_token != 0
            and self._state is CircuitState.HALF_OPEN
            and probe_token == self._half_open_probe_token
        )

    def release_probe(
        self,
        *,
        reached_service: bool = False,
        probe_token: int | None = None,
        owns_probe: bool = True,
    ) -> None:
        """Release a HALF_OPEN probe this caller owns.

        With ``reached_service=True`` the downstream answered (a refusal or
        an application error, not a transport failure), so the transport is
        healthy. A HALF_OPEN probe that ends that way closes the circuit:
        leaving it HALF_OPEN would admit one caller at a time and reject
        every concurrent one as if the service were still down.

        ! CRITICAL: pass the token returned by ``try_acquire_owned()``.
        Only the matching token may settle or clear the probe, so a stale
        owner finishing late cannot clear a successor's probe. The
        ``owns_probe`` boolean remains only for legacy callers that never
        acquired a token; production callers pass tokens.
        """
        if probe_token is not None:
            if not self._owns_probe(probe_token):
                return
            if reached_service:
                self._record_reached_service(probe_token)
            else:
                self._release_probe(probe_token)
            return
        if not owns_probe:
            return
        # * Legacy settlement without an acquired token: settle the active
        # * probe, or claim a simulated one when HALF_OPEN has no owner yet
        # * (tests and the empty fan-out delegation path).
        token = self._half_open_probe_token
        if token == 0 and self._state is CircuitState.HALF_OPEN:
            token = self._mint_probe_token()
        if reached_service:
            self._record_reached_service(token)
        else:
            self._release_probe(token)

    def record_success(self, *, probe_token: int = 0, owns_probe: bool = False) -> None:
        """Record a successful outcome (use when not wrapping via call()).

        Intended for callers that manage their own try/except and need to
        inform the circuit without delegating the entire coroutine to it.
        Only the HALF_OPEN owner may close the circuit and free the probe.
        """
        self._record_success(probe_token if probe_token else 0, legacy=owns_probe)

    def record_failure(
        self,
        exc: BaseException | None = None,
        *,
        probe_token: int = 0,
        owns_probe: bool = False,
    ) -> None:
        """Record a failed outcome (use when not wrapping via call()).

        Increments the transient-failure counter and may trip the circuit
        to OPEN.  Intended for callers that manage their own try/except.
        Only the HALF_OPEN owner may reopen the circuit and free the probe.
        The exception, when given, joins the once-only dedup marker.
        """
        self._record_failure(exc, probe_token if probe_token else 0, legacy=owns_probe)

    def reset(self) -> None:
        """Force-close the circuit (useful after operator confirms service recovery)."""
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._success_streak = 0
        self._half_open_probe_token = 0
        self._half_open_probe_in_flight = False
        log.info("Circuit [%s]: manually reset to CLOSED.", self._name)

    # ── private helpers ── #

    def _already_counted(self, exc: BaseException) -> bool:
        """Return True when this breaker already counted *exc*.

        The marker rides on the exception, so a concurrent success on
        this breaker cannot clear it before the same failure is counted
        a second time on the way out.
        """
        marks = getattr(exc, _COUNTED_MARK, None)
        if marks is None:
            marks = set()
            try:
                setattr(exc, _COUNTED_MARK, marks)
            except AttributeError:
                # * An exception that cannot carry attributes cannot carry
                # * the marker either, so it is counted on every level.
                return False
        if self._marker_id in marks:
            return True
        marks.add(self._marker_id)
        return False

    def _effective_token(self, probe_token: int, *, legacy: bool = False) -> int:
        """Resolve a settlement token, honoring the legacy boolean path."""
        if probe_token:
            return probe_token
        return self._half_open_probe_token if legacy else 0

    def _record_success(self, probe_token: int = 0, *, legacy: bool = False) -> None:
        # ! CRITICAL: only the caller that acquired the single HALF_OPEN probe
        # ! may close the circuit and free it. A call admitted while CLOSED
        # ! that completes after another caller acquired the probe must not
        # ! settle that caller's probe or declare its health.
        token = self._effective_token(probe_token, legacy=legacy)
        if self._owns_probe(token):
            log.info("Circuit [%s]: HALF_OPEN -> CLOSED (probe succeeded).", self._name)
            self._state = CircuitState.CLOSED
            self._failure_count = 0
            self._success_streak = 0
            self._release_probe(token)
            return
        # * Ordinary successes in CLOSED must not reset the counter
        # * immediately. fan_out runs up to 10 slots concurrently: one
        # * success interleaved between concurrent failures would erase
        # * the failure count and the breaker could never trip under a
        # * partial outage. Only a successful HALF_OPEN probe closes and
        # * resets; CLOSED successes accumulate a consecutive streak and
        # * decay the lifetime count only after a sustained healthy run
        # * (twice the threshold), so failures spread over months do not
        # * combine into a spurious trip.
        if self._failure_count > 0:
            self._success_streak += 1
            if self._success_streak >= 2 * self._failure_threshold:
                self._failure_count = 0
                self._success_streak = 0

    def _record_reached_service(self, probe_token: int = 0) -> None:
        # ! CRITICAL: same ownership rule as success. A non-transient outcome
        # ! from a CLOSED admission says nothing about a recovery probe held
        # ! by another caller.
        if self._owns_probe(probe_token):
            # * The downstream answered, so the transport is healthy even
            # * though the call did not succeed. Leaving the circuit
            # * HALF_OPEN would admit one caller at a time and reject every
            # * concurrent one, serialising the database layer.
            log.info(
                "Circuit [%s]: HALF_OPEN -> CLOSED (probe reached the service).",
                self._name,
            )
            self._state = CircuitState.CLOSED
            self._failure_count = 0
            self._success_streak = 0
            self._release_probe(probe_token)

    def _record_failure(
        self,
        exc: BaseException | None = None,
        probe_token: int = 0,
        *,
        legacy: bool = False,
    ) -> None:
        token = self._effective_token(probe_token, legacy=legacy)
        if exc is not None and self._already_counted(exc):
            # * The same exception object travelled through a nested
            # * breaker, so it is one failure and not two. Counting it
            # * twice would trip the circuit after fewer real failures
            # * than the threshold promises.
            if token:
                self._release_probe(token)
            return
        self._failure_count += 1
        self._success_streak = 0
        if self._owns_probe(token):
            log.warning(
                "Circuit [%s]: HALF_OPEN -> OPEN (probe failed; retry in %.0fs).",
                self._name,
                self._recovery_timeout,
            )
            self._state = CircuitState.OPEN
            self._opened_at = monotonic()
            self._release_probe(token)
        elif self._state is CircuitState.CLOSED and (
            self._failure_count >= self._failure_threshold
        ):
            log.warning(
                "Circuit [%s]: CLOSED -> OPEN (%d transient failures; retry in %.0fs).",
                self._name,
                self._failure_count,
                self._recovery_timeout,
            )
            self._state = CircuitState.OPEN
            self._opened_at = monotonic()

    def _release_probe(self, probe_token: int = 0) -> None:
        # * Only the owning token clears the probe. Zero owns nothing, so
        # * a cancelled CLOSED admission releases nothing at all.
        if not probe_token or probe_token != self._half_open_probe_token:
            return
        self._half_open_probe_token = 0
        self._half_open_probe_in_flight = False


# ── module-level singletons ── #

#: Circuit breaker for outbound Telegram Bot API calls (fan-out, send, etc.).
#: Trips after 5 transient timeout/network failures; recovers after 60s.
telegram: CircuitBreaker = CircuitBreaker(
    "telegram",
    failure_threshold=_DEFAULT_FAILURE_THRESHOLD,
    recovery_timeout=_DEFAULT_RECOVERY_TIMEOUT,
)

#: Circuit breaker for PostgreSQL operations.
#: Trips after 5 transient failures; recovers after 60s.
postgres: CircuitBreaker = CircuitBreaker(
    "postgres",
    failure_threshold=_DEFAULT_FAILURE_THRESHOLD,
    recovery_timeout=_DEFAULT_RECOVERY_TIMEOUT,
)
