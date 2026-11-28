"""Unit tests for the mathematical building blocks (pure functions, injected clocks)."""
from __future__ import annotations

import math
import random

import pytest

from features.layout_topology import dbscan_1d, iou, theil_sen_slope
from features.quality_metrics import (
    GateConfig, compute_quality, eta_ratio, evaluate_gates, js_divergence, kl_divergence, unigram_dist, token_graphemes, wilson_lower,
)
from features.text_normalizer import graphemes, latex_to_plain, md_escape_inline, md_unescape, normalize_text, strip_markdown
from scripts.circuit_breaker import BreakerConfig, BreakerState, CircuitBreaker
from scripts.concurrency_controller import (
    AdaptiveConcurrencyLimiter, LittlesLawGovernor, TokenBucket, decorrelated_jitter, erlang_c, parse_retry_after, size_workers,
)
from scripts.telemetry_logger import LatencyRingBuffer, P2Quantile, TelemetryHub, redact


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class _Hi:
    def uniform(self, a: float, b: float) -> float:
        return b


def test_normalizer_ligatures_hyphen_and_graphemes() -> None:
    assert normalize_text("\ufb01ne exam-\nple") == "fine example"
    assert graphemes("a\u0301 b") == ["\u00e1", "b"], "NFKC composes a + combining acute"
    assert graphemes("x\u0301\u0302 y") == ["x\u0301\u0302", "y"], "uncomposable marks stay in one grapheme cluster"


def test_markdown_escape_round_trip() -> None:
    for raw in ["# not a heading", "- item", "1. one", "| pipe", "$$", "<!-- c -->", "back\\slash", "plain"]:
        assert md_unescape(md_escape_inline(raw)) == raw


def test_strip_markdown_tables_headings_equations() -> None:
    md = "---\ndocument_id: \"x\"\n---\n<!-- page 1 -->\n\n# Title\n\n| a | b |\n| --- | --- |\n| 1 | 2 |\n\n$$\nx^{2} + \\alpha\n$$\n"
    assert strip_markdown(md).split() == ["Title", "a", "b", "1", "2", "x2", "+", "\u03b1"]
    assert latex_to_plain("E = mc^{2}") == "E = mc2"


def test_eta_identical_and_perturbed() -> None:
    g = graphemes("the quick brown fox")
    assert eta_ratio(g, g) == 1.0
    assert eta_ratio(g, g[:-3]) == pytest.approx(1 - 3 / len(g))
    assert eta_ratio([], []) == 1.0
    assert eta_ratio(list("abc"), list("cba"), ordered=False) == 1.0
    assert eta_ratio(list("abc"), list("cba"), ordered=True) < 1.0


def test_kl_js_properties() -> None:
    p = unigram_dist(token_graphemes("aaab bbba"))
    q = unigram_dist(token_graphemes("abcd"))
    assert kl_divergence(p, p) == pytest.approx(0.0, abs=1e-9)
    assert kl_divergence(p, q) > 0
    assert 0 <= js_divergence(p, q) <= math.log(2) + 1e-9
    assert js_divergence(p, q) == pytest.approx(js_divergence(q, p))


def test_wilson_interval_behaviour() -> None:
    assert wilson_lower(1.0, 10) < 0.8
    assert wilson_lower(1.0, 100_000) > 0.9999
    assert wilson_lower(0.5, 0) == 0.0


def test_gate_evaluation() -> None:
    q = compute_quality(["alpha beta gamma"], ["alpha beta gamma"])
    assert evaluate_gates(q, table_recall=1.0, silhouette=None, acyclic=True, cfg=GateConfig()) == []
    bad = compute_quality(["alpha beta gamma"], ["alpha beta"])
    fails = evaluate_gates(bad, table_recall=0.5, silhouette=None, acyclic=False, cfg=GateConfig())
    assert len(fails) >= 4


def test_iou_dbscan_theil_sen() -> None:
    assert iou((0, 0, 10, 10), (0, 0, 10, 10)) == 1.0
    assert iou((0, 0, 10, 10), (20, 20, 30, 30)) == 0.0
    assert dbscan_1d([1, 2, 3, 100, 101], eps=5) == [0, 0, 0, 1, 1]
    xs = list(range(20))
    ys = [0.5 * x for x in xs]
    ys[3] = 99.0
    assert theil_sen_slope(xs, ys) == pytest.approx(0.5, abs=0.01), "robust to outliers"


def test_token_bucket_refill_and_penalty() -> None:
    c = FakeClock()
    b = TokenBucket(rate_per_s=1.0, capacity=2.0, clock=c)
    assert b.try_acquire() and b.try_acquire() and not b.try_acquire()
    c.t += 1.0
    assert b.try_acquire()
    b.penalize(5.0)
    c.t += 4.0
    assert not b.try_acquire()
    c.t += 2.0
    assert b.try_acquire()


def test_littles_law_governor_target() -> None:
    c = FakeClock()
    g = LittlesLawGovernor(1, 16, c_init=2, clock=c)
    assert g.target() == 2
    for _ in range(30):
        g.observe_arrival()
        c.t += 0.1
        g.observe_completion(0.5)
    assert 6 <= g.target() <= 8, "lambda=10/s, W=0.5s -> L ~ 5 * (1 + headroom)"
    with pytest.raises(ValueError):
        LittlesLawGovernor(1, 32)


async def test_adaptive_limiter_aimd() -> None:
    lim = AdaptiveConcurrencyLimiter("t", c_min=1, c_max=8, c_init=8, beta=0.5, recover_after=2)
    async with lim.slot() as h:
        h.throttled = True
    assert lim.limit == 4
    for _ in range(2):
        async with lim.slot():
            pass
    assert lim.limit == 5


def test_erlang_c_and_worker_sizing() -> None:
    assert erlang_c(1, 0.5) == pytest.approx(0.5)
    assert erlang_c(2, 1.0) == pytest.approx(1 / 3)
    assert erlang_c(2, 3.0) == 1.0
    assert size_workers(10.0, 0.5) >= 6
    assert size_workers(1000.0, 1.0) == 16


def test_retry_after_and_jitter() -> None:
    assert parse_retry_after("3") == 3.0
    assert parse_retry_after(None) is None
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT", now=lambda: 1445412450.0) == pytest.approx(30.0)
    r = random.Random(1)
    prev = 0.05
    for _ in range(50):
        prev = decorrelated_jitter(0.05, 5.0, prev, r)
        assert 0.05 <= prev <= 5.0


async def test_breaker_state_machine_and_ewma_threshold() -> None:
    clock = FakeClock()
    cfg = BreakerConfig(ewma_alpha=0.3, min_samples=3, consecutive_failures=99, base_backoff_s=1.0, max_backoff_s=1.0, close_after=2)
    b = CircuitBreaker("x", cfg, clock=clock, rng=_Hi())
    for _ in range(3):
        await b.record_failure(1.0)
    assert b.state is BreakerState.OPEN and not (await b.admit()).allowed
    clock.t += 1.1
    adm = await b.admit()
    assert adm.allowed and adm.probe and b.state is BreakerState.HALF_OPEN
    await b.record_success(1.0, probe=True)
    adm2 = await b.admit()
    assert adm2.allowed and adm2.probe
    await b.record_success(1.0, probe=True)
    assert b.state is BreakerState.CLOSED
    # production default: alpha 0.05 -> one failure stays below 0.05 threshold only if not strictly greater
    prod = CircuitBreaker("p", BreakerConfig(min_samples=1, consecutive_failures=99), clock=clock)
    await prod.record_failure(1.0)
    assert prod.state is BreakerState.CLOSED
    await prod.record_failure(1.0)
    assert prod.state is BreakerState.OPEN


def test_ring_buffer_p2_and_redaction() -> None:
    rb = LatencyRingBuffer(100)
    for i in range(1, 201):
        rb.add(float(i))
    assert len(rb) == 100 and rb.percentile(100) == 200.0 and rb.percentile(0) == 101.0
    p2 = P2Quantile(0.99)
    rng = random.Random(7)
    for _ in range(20000):
        p2.add(rng.uniform(0, 1000))
    assert abs(p2.value() - 990) < 15
    assert redact({"password": "x", "a": "Bearer abc.def"}) == {"password": "[REDACTED]", "a": "Bearer [REDACTED]"}
    hub = TelemetryHub()
    hub.record("page", 10.0)
    assert hub.sla_report("page", 420.0).ok
