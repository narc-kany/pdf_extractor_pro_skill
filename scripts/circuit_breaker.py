"""Three-state circuit breaker driven by an EWMA of failure rate and latency.

    f_hat <- alpha * x + (1 - alpha) * f_hat        x = 1 on failure, 0 on success
    l_hat <- alpha * latency + (1 - alpha) * l_hat

States: CLOSED -> OPEN when ``n >= min_samples`` and (``f_hat > failure_rate_threshold``
(0.05 per the skill SLA) or ``l_hat > ewma_trip_ms`` or ``consecutive_failures`` reached).
OPEN -> HALF_OPEN after a full-jitter exponential backoff
``U(0, min(max_backoff, base * 2**trips))``. HALF_OPEN admits at most
``half_open_probes`` concurrent probes; ``close_after`` consecutive probe successes close it,
a probe failure re-opens it with a larger backoff.
"""
from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass
from enum import Enum
from typing import Awaitable, Callable, Final, Protocol, TypeVar

from tools.mcp_schemas import FallbackEnvelope

T = TypeVar("T")

__all__ = [
    "BreakerState",
    "BreakerConfig",
    "BreakerSnapshot",
    "Admission",
    "CircuitBreaker",
    "BreakerRegistry",
    "CircuitOpenError",
]

DEFAULT_FAILURE_THRESHOLD: Final = 0.05


class CircuitOpenError(Exception):
    def __init__(self, name: str, retry_after_s: float) -> None:
        self.name, self.retry_after_s = name, retry_after_s
        super().__init__(f"circuit {name!r} is open; retry after {retry_after_s:.3f}s")


class SupportsUniform(Protocol):
    def uniform(self, a: float, b: float) -> float: ...


class BreakerState(str, Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


@dataclass(frozen=True)
class BreakerConfig:
    failure_rate_threshold: float = DEFAULT_FAILURE_THRESHOLD
    ewma_alpha: float = 0.05
    ewma_trip_ms: float = 10_000.0
    min_samples: int = 10
    consecutive_failures: int = 5
    base_backoff_s: float = 1.0
    max_backoff_s: float = 60.0
    half_open_probes: int = 1
    close_after: int = 2

    def __post_init__(self) -> None:
        if not 0.0 < self.ewma_alpha <= 1.0:
            raise ValueError("ewma_alpha must be in (0, 1]")
        if not 0.0 < self.failure_rate_threshold < 1.0:
            raise ValueError("failure_rate_threshold must be in (0, 1)")
        if self.min_samples < 1 or self.consecutive_failures < 1 or self.half_open_probes < 1 or self.close_after < 1:
            raise ValueError("count parameters must be >= 1")
        if self.base_backoff_s <= 0 or self.max_backoff_s < self.base_backoff_s:
            raise ValueError("invalid backoff bounds")


@dataclass(frozen=True)
class BreakerSnapshot:
    name: str
    state: BreakerState
    failure_rate_ewma: float
    latency_ewma_ms: float
    samples: int
    trips: int
    retry_after_s: float


@dataclass(frozen=True)
class Admission:
    allowed: bool
    probe: bool
    retry_after_s: float = 0.0


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        config: BreakerConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        rng: SupportsUniform | None = None,
    ) -> None:
        self.name = name
        self.config = config or BreakerConfig()
        self._clock = clock
        self._rng: SupportsUniform = rng or random.Random(0xC1C)
        self._lock = asyncio.Lock()
        self._state = BreakerState.CLOSED
        self._f = 0.0
        self._l = 0.0
        self._n = 0
        self._consec = 0
        self._trips = 0
        self._open_until = 0.0
        self._probes_inflight = 0
        self._probe_successes = 0

    @property
    def state(self) -> BreakerState:
        return self._state

    def snapshot(self) -> BreakerSnapshot:
        remaining = max(0.0, self._open_until - self._clock()) if self._state is BreakerState.OPEN else 0.0
        return BreakerSnapshot(self.name, self._state, self._f, self._l, self._n, self._trips, remaining)

    def _trip(self) -> None:
        self._trips += 1
        cap = min(self.config.max_backoff_s, self.config.base_backoff_s * (2 ** (self._trips - 1)))
        self._open_until = self._clock() + self._rng.uniform(0.0, cap) if cap > 0 else self._clock()
        self._state = BreakerState.OPEN
        self._probes_inflight = 0
        self._probe_successes = 0

    async def admit(self) -> Admission:
        async with self._lock:
            if self._state is BreakerState.CLOSED:
                return Admission(True, False)
            now = self._clock()
            if self._state is BreakerState.OPEN:
                if now < self._open_until:
                    return Admission(False, False, self._open_until - now)
                self._state = BreakerState.HALF_OPEN
                self._probes_inflight = 0
                self._probe_successes = 0
            if self._probes_inflight < self.config.half_open_probes:
                self._probes_inflight += 1
                return Admission(True, True)
            return Admission(False, False, self.config.base_backoff_s)

    def _update(self, failed: bool, latency_ms: float) -> None:
        a = self.config.ewma_alpha
        self._f = a * (1.0 if failed else 0.0) + (1 - a) * self._f
        self._l = latency_ms if self._n == 0 else a * latency_ms + (1 - a) * self._l
        self._n += 1
        self._consec = self._consec + 1 if failed else 0

    async def record_success(self, latency_ms: float, *, probe: bool = False) -> None:
        async with self._lock:
            self._update(False, latency_ms)
            if probe and self._state is BreakerState.HALF_OPEN:
                self._probes_inflight = max(0, self._probes_inflight - 1)
                self._probe_successes += 1
                if self._probe_successes >= self.config.close_after:
                    self._state = BreakerState.CLOSED
                    self._f = 0.0
                    self._consec = 0
                    self._trips = 0
                return
            if self._state is BreakerState.CLOSED and self._n >= self.config.min_samples and self._l > self.config.ewma_trip_ms:
                self._trip()

    async def record_failure(self, latency_ms: float = 0.0, *, probe: bool = False) -> None:
        async with self._lock:
            self._update(True, latency_ms)
            if probe and self._state is BreakerState.HALF_OPEN:
                self._trip()
                return
            if self._state is BreakerState.CLOSED:
                tripped = self._n >= self.config.min_samples and self._f > self.config.failure_rate_threshold
                if tripped or self._consec >= self.config.consecutive_failures:
                    self._trip()

    async def call(
        self,
        factory: Callable[[], Awaitable[T]],
        *,
        fallback_factory: Callable[[str], FallbackEnvelope] | None = None,
        is_failure: Callable[[BaseException], bool] = lambda e: True,
    ) -> T | FallbackEnvelope:
        adm = await self.admit()
        if not adm.allowed:
            if fallback_factory is None:
                raise CircuitOpenError(self.name, adm.retry_after_s)
            return fallback_factory(f"circuit {self.name} open")
        t0 = self._clock()
        try:
            result = await factory()
        except asyncio.CancelledError:
            if adm.probe:
                async with self._lock:
                    self._probes_inflight = max(0, self._probes_inflight - 1)
            raise
        except BaseException as exc:
            if is_failure(exc):
                await self.record_failure((self._clock() - t0) * 1000.0, probe=adm.probe)
            else:
                await self.record_success((self._clock() - t0) * 1000.0, probe=adm.probe)
            raise
        await self.record_success((self._clock() - t0) * 1000.0, probe=adm.probe)
        return result


class BreakerRegistry:
    def __init__(
        self,
        configs: dict[str, BreakerConfig] | None = None,
        *,
        default: BreakerConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
        rng: SupportsUniform | None = None,
    ) -> None:
        self._configs = dict(configs or {})
        self._default = default or BreakerConfig()
        self._clock = clock
        self._rng = rng
        self._breakers: dict[str, CircuitBreaker] = {}

    def get(self, name: str) -> CircuitBreaker:
        if name not in self._breakers:
            self._breakers[name] = CircuitBreaker(name, self._configs.get(name, self._default), clock=self._clock, rng=self._rng)
        return self._breakers[name]

    def snapshots(self) -> list[BreakerSnapshot]:
        return [b.snapshot() for b in self._breakers.values()]
