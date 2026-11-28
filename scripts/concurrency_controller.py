"""Adaptive concurrency control: token bucket + Little's-Law governed AIMD pool.

Little's Law:  L = lambda * W
    lambda_hat : EWMA of the *offered* arrival rate (measured at acquire() time)
    W_hat      : EWMA of service latency
    L*         = ceil(lambda_hat * W_hat * (1 + headroom)), clamped to [c_min, c_max]
The pool limit is ``min(AIMD limit, L*)``; HTTP 429 / timeouts multiplicatively decrease
the AIMD limit (``beta``) and additively recover (+1 per ``recover_after`` clean releases).

Token bucket:  tokens <- min(C, tokens + r * dt); 429 responses can ``penalize`` it.
Backoff: decorrelated jitter  sleep = min(cap, U(base, 3 * prev)), honouring Retry-After.
M/M/c sizing: Erlang-C P(wait) for offered load a = lambda * W (``erlang_c``).
"""
from __future__ import annotations

import asyncio
import math
import random
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import AsyncIterator, Awaitable, Callable, Final, Generic, TypeVar

T = TypeVar("T")

__all__ = [
    "RateLimitExceeded",
    "TokenBucket",
    "LittlesLawGovernor",
    "AdaptiveConcurrencyLimiter",
    "SlotHandle",
    "HedgeOutcome",
    "execute_with_hedge",
    "decorrelated_jitter",
    "parse_retry_after",
    "erlang_c",
    "size_workers",
]

MAX_WORKERS: Final = 16


class RateLimitExceeded(Exception):
    def __init__(self, wait_s: float) -> None:
        self.wait_s = wait_s
        super().__init__(f"rate limit exceeded; next token in {wait_s:.3f}s")


class TokenBucket:
    def __init__(self, rate_per_s: float, capacity: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        if rate_per_s <= 0 or capacity <= 0:
            raise ValueError("rate_per_s and capacity must be positive")
        self.rate, self.capacity = float(rate_per_s), float(capacity)
        self._clock = clock
        self._tokens = float(capacity)
        self._t = clock()
        self._blocked_until = 0.0

    def _refill(self) -> None:
        now = self._clock()
        self._tokens = min(self.capacity, self._tokens + self.rate * max(0.0, now - self._t))
        self._t = now

    def try_acquire(self, tokens: float = 1.0) -> bool:
        self._refill()
        if self._clock() < self._blocked_until or self._tokens < tokens:
            return False
        self._tokens -= tokens
        return True

    def wait_time(self, tokens: float = 1.0) -> float:
        self._refill()
        block = max(0.0, self._blocked_until - self._clock())
        deficit = max(0.0, tokens - self._tokens)
        return max(block, deficit / self.rate)

    def penalize(self, retry_after_s: float) -> None:
        """Server said 429: drain the bucket and block admissions for ``retry_after_s``."""
        self._tokens = 0.0
        self._blocked_until = max(self._blocked_until, self._clock() + max(0.0, retry_after_s))

    async def acquire(self, tokens: float = 1.0, *, max_wait_s: float = 30.0) -> None:
        waited = 0.0
        while not self.try_acquire(tokens):
            w = self.wait_time(tokens)
            if waited + w > max_wait_s:
                raise RateLimitExceeded(w)
            await asyncio.sleep(max(w, 0.001))
            waited += w


class LittlesLawGovernor:
    """Demand-based target concurrency from L = lambda * W."""

    def __init__(self, c_min: int = 1, c_max: int = MAX_WORKERS, *, alpha: float = 0.2, headroom: float = 0.25,
                 c_init: int | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        if not 1 <= c_min <= c_max <= MAX_WORKERS:
            raise ValueError(f"require 1 <= c_min <= c_max <= {MAX_WORKERS}")
        self.c_min, self.c_max, self.alpha, self.headroom = c_min, c_max, alpha, headroom
        self.c_init = min(max(c_init if c_init is not None else c_min, c_min), c_max)
        self._clock = clock
        self._last_arrival: float | None = None
        self._interarrival: float | None = None
        self._w: float | None = None

    def observe_arrival(self) -> None:
        now = self._clock()
        if self._last_arrival is not None:
            dt = max(now - self._last_arrival, 1e-6)
            self._interarrival = dt if self._interarrival is None else self.alpha * dt + (1 - self.alpha) * self._interarrival
        self._last_arrival = now

    def observe_completion(self, latency_s: float) -> None:
        self._w = latency_s if self._w is None else self.alpha * latency_s + (1 - self.alpha) * self._w

    @property
    def arrival_rate(self) -> float | None:
        return None if not self._interarrival else 1.0 / self._interarrival

    @property
    def mean_latency_s(self) -> float | None:
        return self._w

    def target(self) -> int:
        lam, w = self.arrival_rate, self._w
        if lam is None or w is None:
            return self.c_init
        return min(self.c_max, max(self.c_min, math.ceil(lam * w * (1.0 + self.headroom))))


@dataclass
class SlotHandle:
    acquired_at: float
    throttled: bool = False
    timed_out: bool = False


class AdaptiveConcurrencyLimiter:
    """Async counting pool with a dynamic limit (AIMD x Little's Law)."""

    def __init__(self, name: str, *, c_min: int = 1, c_max: int = MAX_WORKERS, c_init: int | None = None,
                 beta: float = 0.7, recover_after: int = 8, governor: LittlesLawGovernor | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if not 1 <= c_min <= c_max <= MAX_WORKERS:
            raise ValueError(f"require 1 <= c_min <= c_max <= {MAX_WORKERS}")
        if not 0.0 < beta < 1.0:
            raise ValueError("beta must be in (0, 1)")
        self.name, self.c_min, self.c_max, self.beta = name, c_min, c_max, beta
        self._aimd = float(min(max(c_init if c_init is not None else c_max, c_min), c_max))
        self._recover_after = recover_after
        self._clean = 0
        self._in_flight = 0
        self._clock = clock
        self._cond = asyncio.Condition()
        self.governor = governor

    @property
    def limit(self) -> int:
        lim = int(self._aimd)
        if self.governor is not None:
            lim = min(lim, self.governor.target())
        return max(self.c_min, min(self.c_max, lim))

    @property
    def in_flight(self) -> int:
        return self._in_flight

    async def acquire(self) -> SlotHandle:
        if self.governor is not None:
            self.governor.observe_arrival()
        async with self._cond:
            while self._in_flight >= self.limit:
                await self._cond.wait()
            self._in_flight += 1
        return SlotHandle(self._clock())

    async def release(self, handle: SlotHandle) -> None:
        latency = self._clock() - handle.acquired_at
        async with self._cond:
            self._in_flight -= 1
            if handle.throttled or handle.timed_out:
                self._aimd = max(float(self.c_min), math.floor(self._aimd * self.beta))
                self._clean = 0
            else:
                self._clean += 1
                if self._clean >= self._recover_after and self._aimd < self.c_max:
                    self._aimd = min(float(self.c_max), self._aimd + 1.0)
                    self._clean = 0
            if self.governor is not None and not handle.timed_out:
                self.governor.observe_completion(latency)
            self._cond.notify_all()

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[SlotHandle]:
        h = await self.acquire()
        try:
            yield h
        except asyncio.TimeoutError:
            h.timed_out = True
            raise
        finally:
            await self.release(h)


def decorrelated_jitter(base: float, cap: float, prev: float, rng: random.Random | None = None) -> float:
    r = rng or random
    return min(cap, r.uniform(base, max(base, 3.0 * prev)))


def parse_retry_after(value: str | float | int | None, *, now: Callable[[], float] = time.time) -> float | None:
    """Parse an HTTP Retry-After header (delta-seconds or HTTP-date)."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    s = value.strip()
    try:
        return max(0.0, float(s))
    except ValueError:
        pass
    try:
        return max(0.0, parsedate_to_datetime(s).timestamp() - now())
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class HedgeOutcome(Generic[T]):
    value: T
    winner: str
    hedged: bool


async def execute_with_hedge(
    primary: Callable[[], Awaitable[T]],
    hedge: Callable[[], Awaitable[T]] | None,
    *,
    idempotent: bool,
    hedge_after_ms: float | None,
) -> HedgeOutcome[T]:
    """Run ``primary``; if still pending after ``hedge_after_ms`` also start ``hedge``.

    Hedging only happens for idempotent calls. The first successful result wins; the loser
    is cancelled. If both fail the primary's exception is raised.
    """
    if not idempotent or hedge is None or hedge_after_ms is None:
        return HedgeOutcome(await primary(), "primary", False)
    p: asyncio.Future[T] = asyncio.ensure_future(primary())
    done, _ = await asyncio.wait({p}, timeout=hedge_after_ms / 1000.0)
    if done:
        return HedgeOutcome(p.result(), "primary", False)
    h: asyncio.Future[T] = asyncio.ensure_future(hedge())
    pending: set[asyncio.Future[T]] = {p, h}
    first_exc: BaseException | None = None
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for fut in done:
                exc = fut.exception()
                if exc is None:
                    for other in pending:
                        other.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    return HedgeOutcome(fut.result(), "primary" if fut is p else "hedge", True)
                if first_exc is None or fut is p:
                    first_exc = exc
        assert first_exc is not None
        raise first_exc
    finally:
        for fut in (p, h):
            if not fut.done():
                fut.cancel()
        await asyncio.gather(p, h, return_exceptions=True)


def erlang_c(servers: int, offered_load: float) -> float:
    """P(wait) in an M/M/c queue; offered_load a = lambda * W (Erlangs)."""
    if servers < 1:
        raise ValueError("servers must be >= 1")
    a = offered_load
    if a <= 0:
        return 0.0
    if a >= servers:
        return 1.0
    term, s = 1.0, 1.0
    for k in range(1, servers):
        term *= a / k
        s += term
    last = term * a / servers * (servers / (servers - a))
    return last / (s + last)


def size_workers(arrival_rate: float, mean_service_s: float, *, max_wait_prob: float = 0.2, c_max: int = MAX_WORKERS) -> int:
    """Smallest c in [1, c_max] with Erlang-C P(wait) <= max_wait_prob (else c_max)."""
    a = arrival_rate * mean_service_s
    for c in range(max(1, math.ceil(a)), c_max + 1):
        if erlang_c(c, a) <= max_wait_prob:
            return c
    return c_max
