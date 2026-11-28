"""Throughput / latency benchmark: validates the p99-per-page SLA and Little's Law on the real pipeline.

    python evals/benchmark.py [--docs 24] [--pages 3] [--workers 1,2,4,8] [--processes]

For each worker count it extracts the same synthetic corpus and reports
  * throughput  lambda = N / T      (documents per second)
  * mean latency W  per document
  * Little's Law  L = lambda W      (mean documents in flight; must be <= workers)
  * p99 latency per page (exact) vs the 420 ms SLA
  * Erlang-C P(wait) predicted by ``size_workers`` for the measured load.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT, ROOT / "evals"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import fixtures_factory as ff  # noqa: E402
from scripts.concurrency_controller import erlang_c, size_workers  # noqa: E402
from scripts.telemetry_logger import TelemetryHub  # noqa: E402
from tools.parallel_executor import BulkExtractionExecutor, ExecutorConfig  # noqa: E402

SLA_MS = 420.0


async def _run(workdir: Path, workers: int, processes: bool) -> dict[str, float]:
    hub = TelemetryHub()
    cfg = ExecutorConfig(out_dir=workdir / f"out_{workers}", workers=workers, use_processes=processes, ocr_mode="none", resume=False)
    ex = BulkExtractionExecutor(cfg, hub=hub)
    t0 = time.perf_counter()
    try:
        res = await ex.run([str(workdir / "in")])
    finally:
        ex.close()
    wall = time.perf_counter() - t0
    n = len(res.outcomes)
    per_doc = [hub.percentile("page_latency_ms", q) for q in (50, 99)]
    lam = n / wall
    w = wall * workers / n if n else 0.0
    return {"workers": float(workers), "docs": float(n), "wall_s": wall, "throughput_docs_s": lam, "mean_service_s": w,
            "littles_L": lam * w, "p50_page_ms": per_doc[0], "p99_page_ms": per_doc[1],
            "erlang_c": erlang_c(workers, min(lam * w, workers - 1e-9)) if workers > 1 else 0.0,
            "suggested_workers": float(size_workers(lam, w))}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--docs", type=int, default=24)
    ap.add_argument("--pages", type=int, default=3)
    ap.add_argument("--workers", default="1,2,4")
    ap.add_argument("--processes", action="store_true")
    args = ap.parse_args(argv)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        work = Path(td)
        (work / "in").mkdir()
        for i in range(args.docs):
            (work / "in" / f"doc_{i:03d}.pdf").write_bytes(ff.simple_prose(args.pages, seed=1000 + i).pdf)
        print(f"{'workers':>7} {'docs/s':>8} {'W(s)':>7} {'L=lW':>6} {'p50 ms':>7} {'p99 ms':>7} {'ErlangC':>8} {'suggest':>7}")
        ok = True
        for w in (int(x) for x in args.workers.split(",")):
            r = asyncio.run(_run(work, w, args.processes))
            print(f"{w:>7} {r['throughput_docs_s']:>8.2f} {r['mean_service_s']:>7.3f} {r['littles_L']:>6.2f} {r['p50_page_ms']:>7.1f} "
                  f"{r['p99_page_ms']:>7.1f} {r['erlang_c']:>8.3f} {r['suggested_workers']:>7.0f}")
            ok &= r["p99_page_ms"] <= SLA_MS and r["littles_L"] <= w + 1e-6
        print("SLA p99/page <= 420 ms and L <= workers:", "PASS" if ok else "FAIL")
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
