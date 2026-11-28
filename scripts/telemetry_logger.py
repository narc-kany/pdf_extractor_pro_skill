"""Telemetry: latency ring buffers, streaming P2 quantiles, SLA tracking, JSONL events.

* ``LatencyRingBuffer``  - fixed-capacity buffer, exact percentiles over the window.
* ``P2Quantile``         - Jain-Chlamtac P^2 streaming estimator (O(1) memory) for p99.
* ``TelemetryHub``       - named buffers + counters + structured JSONL event export with
                           secret redaction; ``sla_report`` checks p99 per page <= budget.
* ``async_trace_span``   - async context manager / decorator measuring a span.
"""
from __future__ import annotations

import asyncio
import functools
import json
import re
import threading
import time
from array import array
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Final, TypeVar

T = TypeVar("T")

__all__ = [
    "LatencyRingBuffer",
    "P2Quantile",
    "TelemetryHub",
    "DEFAULT_HUB",
    "async_trace_span",
    "SLAReport",
    "redact",
]

_SECRET_KEY: Final = re.compile(r"(token|secret|password|passwd|authorization|api[_-]?key|credential|jwt|bearer)", re.I)
_BEARER: Final = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.I)


def redact(obj: Any) -> Any:
    """Recursively redact values whose key looks secret and bearer tokens in strings."""
    if isinstance(obj, dict):
        return {k: ("[REDACTED]" if _SECRET_KEY.search(str(k)) else redact(v)) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact(v) for v in obj]
    if isinstance(obj, str):
        return _BEARER.sub(r"\1[REDACTED]", obj)
    return obj


class LatencyRingBuffer:
    def __init__(self, capacity: int = 10_000) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self.capacity = capacity
        self._buf = array("d", [0.0] * capacity)
        self._n = 0
        self._i = 0

    def __len__(self) -> int:
        return min(self._n, self.capacity)

    def add(self, value_ms: float) -> None:
        self._buf[self._i] = value_ms
        self._i = (self._i + 1) % self.capacity
        self._n += 1

    def percentile(self, q: float) -> float:
        n = len(self)
        if n == 0:
            return 0.0
        data = sorted(self._buf[:n] if self._n < self.capacity else self._buf)
        pos = (q / 100.0) * (n - 1)
        lo = int(pos)
        hi = min(lo + 1, n - 1)
        return data[lo] + (data[hi] - data[lo]) * (pos - lo)

    def snapshot(self) -> dict[str, float]:
        n = len(self)
        return {"count": float(n), "p50": self.percentile(50), "p95": self.percentile(95), "p99": self.percentile(99),
                "max": self.percentile(100), "mean": (sum(self._buf[:n]) / n) if n else 0.0}


class P2Quantile:
    """P^2 algorithm (Jain & Chlamtac 1985) for a single quantile p in (0, 1)."""

    def __init__(self, p: float = 0.99) -> None:
        if not 0.0 < p < 1.0:
            raise ValueError("p must be in (0, 1)")
        self.p = p
        self._init: list[float] = []
        self._q: list[float] = []
        self._n: list[int] = []
        self._np: list[float] = []
        self._dn = [0.0, p / 2.0, p, (1.0 + p) / 2.0, 1.0]

    def add(self, x: float) -> None:
        if len(self._init) < 5 and not self._q:
            self._init.append(x)
            if len(self._init) == 5:
                self._q = sorted(self._init)
                self._n = [1, 2, 3, 4, 5]
                self._np = [1.0, 1.0 + 2 * self.p, 1.0 + 4 * self.p, 3.0 + 2 * self.p, 5.0]
            return
        q, n = self._q, self._n
        if x < q[0]:
            q[0] = x
            k = 0
        elif x >= q[4]:
            q[4] = x
            k = 3
        else:
            k = next(i for i in range(4) if q[i] <= x < q[i + 1])
        for i in range(k + 1, 5):
            n[i] += 1
        for i in range(5):
            self._np[i] += self._dn[i]
        for i in range(1, 4):
            d = self._np[i] - n[i]
            if (d >= 1 and n[i + 1] - n[i] > 1) or (d <= -1 and n[i - 1] - n[i] < -1):
                s = 1 if d > 0 else -1
                qp = q[i] + s / (n[i + 1] - n[i - 1]) * (
                    (n[i] - n[i - 1] + s) * (q[i + 1] - q[i]) / (n[i + 1] - n[i])
                    + (n[i + 1] - n[i] - s) * (q[i] - q[i - 1]) / (n[i] - n[i - 1])
                )
                if q[i - 1] < qp < q[i + 1]:
                    q[i] = qp
                else:
                    q[i] = q[i] + s * (q[i + s] - q[i]) / (n[i + s] - n[i])
                n[i] += s

    def value(self) -> float:
        if self._q:
            return self._q[2]
        if not self._init:
            return 0.0
        data = sorted(self._init)
        return data[min(len(data) - 1, int(self.p * len(data)))]


@dataclass(frozen=True)
class SLAReport:
    metric: str
    budget_ms: float
    p99_ms: float
    samples: int
    ok: bool


@dataclass
class TelemetryHub:
    capacity: int = 10_000
    buffers: dict[str, LatencyRingBuffer] = field(default_factory=dict)
    quantiles: dict[str, P2Quantile] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=dict)
    event_path: Path | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record(self, name: str, value_ms: float) -> None:
        with self._lock:
            self.buffers.setdefault(name, LatencyRingBuffer(self.capacity)).add(value_ms)
            self.quantiles.setdefault(name, P2Quantile(0.99)).add(value_ms)

    def incr(self, name: str, by: int = 1) -> None:
        with self._lock:
            self.counters[name] = self.counters.get(name, 0) + by

    def event(self, kind: str, **fields: Any) -> dict[str, Any]:
        rec = redact({"ts": time.time(), "kind": kind, **fields})
        if self.event_path is not None:
            with self._lock, self.event_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, sort_keys=True, default=str) + "\n")
        return rec

    def percentile(self, name: str, q: float) -> float:
        buf = self.buffers.get(name)
        return buf.percentile(q) if buf else 0.0

    def snapshot(self) -> dict[str, Any]:
        return {"latency": {k: v.snapshot() for k, v in self.buffers.items()}, "counters": dict(self.counters)}

    def sla_report(self, metric: str, budget_ms: float) -> SLAReport:
        buf = self.buffers.get(metric)
        n = len(buf) if buf else 0
        p99 = buf.percentile(99) if buf else 0.0
        return SLAReport(metric, budget_ms, p99, n, ok=(n == 0 or p99 <= budget_ms))


DEFAULT_HUB: Final = TelemetryHub()


class async_trace_span:
    """``async with async_trace_span("name", hub=hub, budget_ms=...)`` or ``@async_trace_span(...)``."""

    def __init__(self, name: str, *, hub: TelemetryHub = DEFAULT_HUB, budget_ms: float | None = None) -> None:
        self.name, self.hub, self.budget_ms = name, hub, budget_ms
        self._t0 = 0.0
        self.elapsed_ms = 0.0

    @property
    def slack_ms(self) -> float | None:
        return None if self.budget_ms is None else self.budget_ms - self.elapsed_ms

    async def __aenter__(self) -> "async_trace_span":
        self._t0 = time.perf_counter()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.elapsed_ms = (time.perf_counter() - self._t0) * 1000.0
        self.hub.record(self.name, self.elapsed_ms)
        if exc_type is not None:
            self.hub.incr(f"{self.name}.errors")
        if self.budget_ms is not None and self.elapsed_ms > self.budget_ms:
            self.hub.incr(f"{self.name}.budget_exceeded")

    def __call__(self, fn: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
        @functools.wraps(fn)
        async def wrapper(*a: Any, **kw: Any) -> T:
            async with async_trace_span(self.name, hub=self.hub, budget_ms=self.budget_ms):
                return await fn(*a, **kw)

        return wrapper
