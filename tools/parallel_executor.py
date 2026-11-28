"""Bulk extraction executor: job DAG, adaptive worker pool, checkpointed idempotent processing.

Per-document job DAG (compiled by ``scripts.dag_compiler.compile_dag``; Kahn order drives execution):

    resolve -> fetch -> hash -> claim -> extract -> verify -> emit -> sink

* concurrency   : ``AdaptiveConcurrencyLimiter`` (max 16) governed by Little's Law (L = lambda * W)
* CPU-bound work: ``ProcessPoolExecutor`` so PDF parsing is not serialised by the GIL
* resume        : ``CheckpointLedger`` - a finished document is skipped *before* download when its
                  on-disk pair still verifies (zero duplicate work)
* integrity     : atomic writes (temp file + ``os.replace``) and a Merkle batch root
"""
from __future__ import annotations

import asyncio
import glob
import json
import mmap
import os
import tempfile
from concurrent.futures import Executor, ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Final
from urllib.parse import unquote

from features.document_extractor import ExtractionConfig, ExtractionError, ExtractionOutput, extract_document
from scripts.concurrency_controller import AdaptiveConcurrencyLimiter, LittlesLawGovernor, MAX_WORKERS
from scripts.dag_compiler import DagNode, compile_dag
from scripts.integrity import compute_doc_id, merkle_root, sha256_bytes
from scripts.state_manager import CheckpointLedger, source_key
from scripts.telemetry_logger import DEFAULT_HUB, TelemetryHub
from tools.knowledge_sink import KnowledgeSink
from tools.mcp_router import MCPClientRouter, SourceConnector
from tools.mcp_schemas import BatchManifest, DocumentOutcome, JobStatus, SourceDescriptor, SourceKind

__all__ = ["ExecutorConfig", "BatchResult", "LocalConnector", "BulkExtractionExecutor", "JOB_DAG", "main"]

JOB_DAG: Final = compile_dag([
    DagNode("resolve"), DagNode("fetch", ("resolve",), 200.0), DagNode("hash", ("fetch",), 20.0), DagNode("claim", ("hash",), 1.0),
    DagNode("extract", ("claim",), 400.0), DagNode("verify", ("extract",), 20.0), DagNode("emit", ("verify",), 5.0),
    DagNode("sink", ("emit",), 100.0),
])


@dataclass
class ExecutorConfig:
    out_dir: Path
    workers: int = 4
    use_processes: bool = True
    ocr_mode: str = "auto"
    redact_pii: bool = False
    strict: bool = False
    resume: bool = True
    eta_min: float = 0.998
    kl_max: float = 1e-4
    sinks: list[str] = field(default_factory=list)
    knowledge_collection: str = "pdfx_chunks"
    ledger_path: Path | None = None
    ingested_at: str | None = None
    ocr_backend: Any = None

    def __post_init__(self) -> None:
        self.out_dir = Path(self.out_dir)
        if not 1 <= self.workers <= MAX_WORKERS:
            raise ValueError(f"workers must be in [1, {MAX_WORKERS}]")


@dataclass
class BatchResult:
    outcomes: list[DocumentOutcome]
    manifest: BatchManifest

    @property
    def ok(self) -> bool:
        return all(o.status in (JobStatus.COMPLETE, JobStatus.QUARANTINED) for o in self.outcomes)


def _extract_worker(pdf: bytes, desc: SourceDescriptor, doc_id: str, sha: str, ecfg: ExtractionConfig) -> ExtractionOutput:
    return extract_document(pdf, desc, doc_id, sha, ecfg)


def _atomic_write(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


class LocalConnector:
    """Local files / directories / glob patterns with streaming memory-mapped hashing."""

    scheme = "file"

    async def list_sources(self, uri: str) -> AsyncIterator[SourceDescriptor]:
        raw = uri[len("file:///"):] if uri.startswith("file:///") else uri
        p = Path(raw)
        if any(ch in raw for ch in "*?["):
            paths = [Path(x) for x in glob.glob(raw, recursive=True)]
        elif p.is_dir():
            paths = [x for x in p.rglob("*") if x.suffix.lower() == ".pdf"]
        else:
            paths = [p]
        for path in sorted(x for x in paths if x.is_file() and x.suffix.lower() == ".pdf"):
            st = path.stat()
            yield SourceDescriptor(uri=path.resolve().as_uri(), kind=SourceKind.LOCAL, name=path.name, size=st.st_size,
                                   modified_epoch=int(st.st_mtime))

    async def fetch(self, desc: SourceDescriptor) -> bytes:
        raw = desc.uri[len("file:///"):] if desc.uri.startswith("file:///") else desc.uri
        path = Path(unquote(raw) if desc.uri.startswith("file:///") else raw)  # as_uri() percent-encodes spaces etc.
        with path.open("rb") as fh:
            if path.stat().st_size == 0:
                return b""
            with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                return mm[:]

    async def push_pair(self, target_uri: str, doc_id: str, md: bytes, js: bytes) -> Any:
        from tools.mcp_schemas import SinkResult

        d = Path(target_uri[len("file:///"):] if target_uri.startswith("file:///") else target_uri)
        d.mkdir(parents=True, exist_ok=True)
        _atomic_write(d / f"{doc_id}.json", js)
        _atomic_write(d / f"{doc_id}.md", md)
        return SinkResult(sink=target_uri, doc_id=doc_id, ok=True, detail="pair copied")


class BulkExtractionExecutor:
    def __init__(self, cfg: ExecutorConfig, *, router: MCPClientRouter | None = None, hub: TelemetryHub = DEFAULT_HUB,
                 ledger: CheckpointLedger | None = None) -> None:
        self.cfg = cfg
        self.router = router
        self.hub = hub
        cfg.out_dir.mkdir(parents=True, exist_ok=True)
        self.ledger = ledger or CheckpointLedger(cfg.ledger_path or cfg.out_dir / "pdfx_state.db", jsonl_mirror=cfg.out_dir / "pdfx_ledger.jsonl")
        self._connectors: dict[str, SourceConnector] = {"file": LocalConnector()}  # type: ignore[dict-item]
        if router is not None:
            from tools.gdrive_connector import GDriveConnector
            from tools.s3_connector import S3Connector
            from tools.sharepoint_connector import SharePointConnector

            for c in (SharePointConnector(router), GDriveConnector(router), S3Connector(router)):
                self._connectors[c.scheme] = c  # type: ignore[assignment]
        self.limiter = AdaptiveConcurrencyLimiter("bulk", c_min=1, c_max=cfg.workers, c_init=cfg.workers,
                                                  governor=LittlesLawGovernor(1, cfg.workers, c_init=cfg.workers))
        self._ecfg = ExtractionConfig(eta_min=cfg.eta_min, kl_max=cfg.kl_max, ocr_mode=cfg.ocr_mode, ocr_backend=cfg.ocr_backend,
                                      redact_pii=cfg.redact_pii, ingested_at=cfg.ingested_at)

    def close(self) -> None:
        self.ledger.close()

    def connector_for(self, uri: str) -> SourceConnector:
        scheme = uri.split("://", 1)[0].lower() if "://" in uri else "file"
        if len(scheme) == 1:
            scheme = "file"
        conn = self._connectors.get(scheme)
        if conn is None:
            raise ValueError(f"no connector for scheme {scheme!r} (remote schemes need an MCP router)")
        return conn

    async def discover(self, inputs: list[str]) -> list[tuple[SourceConnector, SourceDescriptor]]:
        found: list[tuple[SourceConnector, SourceDescriptor]] = []
        seen: set[str] = set()
        for uri in inputs:
            conn = self.connector_for(uri)
            async for desc in conn.list_sources(uri):
                if desc.uri not in seen:
                    seen.add(desc.uri)
                    found.append((conn, desc))
        return found

    def _executor(self) -> Executor:
        if self.cfg.use_processes and self.cfg.ocr_backend is None:
            return ProcessPoolExecutor(max_workers=self.cfg.workers)
        return ThreadPoolExecutor(max_workers=self.cfg.workers)

    async def _process(self, conn: SourceConnector, desc: SourceDescriptor, pool: Executor) -> DocumentOutcome:
        cfg = self.cfg
        loop = asyncio.get_running_loop()
        skey = source_key(desc.uri, desc.version_token)
        if cfg.resume:
            known = self.ledger.lookup_source(skey)
            if known and self.ledger.is_complete_verified(known, cfg.out_dir):
                row = self.ledger.get(known)
                self.hub.incr("docs.skipped_resume")
                return DocumentOutcome(doc_id=known, source_uri=desc.uri, status=row.status if row else JobStatus.COMPLETE,
                                       md_path=str(cfg.out_dir / f"{known}.md"), json_path=str(cfg.out_dir / f"{known}.json"),
                                       md_sha256=row.md_sha256 if row else None, json_sha256=row.json_sha256 if row else None,
                                       skipped_resume=True)
        doc_id: str | None = None
        try:
            async with self.limiter.slot():
                pdf = await conn.fetch(desc)
                sha = sha256_bytes(pdf)
                doc_id = compute_doc_id(sha, desc.uri, desc.modified_epoch)
                healthy = cfg.resume and self.ledger.is_complete_verified(doc_id, cfg.out_dir)
                claim = self.ledger.claim(doc_id, desc.uri, force=not healthy)
                self.ledger.register_source(skey, doc_id)
                if not claim.acquired:
                    row = self.ledger.get(doc_id)
                    return DocumentOutcome(doc_id=doc_id, source_uri=desc.uri, status=claim.status,
                                           md_sha256=row.md_sha256 if row else None, json_sha256=row.json_sha256 if row else None,
                                           skipped_resume=True)
                self.ledger.advance(doc_id, "fetched")
                out: ExtractionOutput = await loop.run_in_executor(pool, _extract_worker, pdf, desc, doc_id, sha, self._ecfg)
                for ms in out.page_latency_ms:
                    self.hub.record("page_latency_ms", ms)
                self.ledger.advance(doc_id, "extracted")
                if out.gate_failures and cfg.strict:
                    self.ledger.fail(doc_id, "strict gate failure: " + "; ".join(out.gate_failures))
                    return DocumentOutcome(doc_id=doc_id, source_uri=desc.uri, status=JobStatus.FAILED, gate_failures=out.gate_failures,
                                           error="strict mode: acceptance gate failed")
                self.ledger.advance(doc_id, "verified")
                md_b = out.md_text.encode("utf-8")
                js_b = json.dumps(out.json_obj, indent=2, sort_keys=True, ensure_ascii=False).encode("utf-8")
                md_p, js_p = cfg.out_dir / f"{doc_id}.md", cfg.out_dir / f"{doc_id}.json"
                await asyncio.to_thread(_atomic_write, js_p, js_b)
                await asyncio.to_thread(_atomic_write, md_p, md_b)
                self.ledger.advance(doc_id, "emitted")
                sink_errors = await self._sink(doc_id, md_b, js_b, out)
                status = JobStatus.QUARANTINED if out.gate_failures else JobStatus.COMPLETE
                self.ledger.complete(doc_id, status=status, md_sha256=out.md_sha256, json_sha256=out.json_sha256,
                                     md_path=str(md_p), json_path=str(js_p), gate_failures=out.gate_failures)
                self.hub.incr(f"docs.{status.value.lower()}")
                return DocumentOutcome(doc_id=doc_id, source_uri=desc.uri, status=status, md_path=str(md_p), json_path=str(js_p),
                                       md_sha256=out.md_sha256, json_sha256=out.json_sha256, gate_failures=out.gate_failures,
                                       error=("; ".join(sink_errors) or None))
        except ExtractionError as exc:
            if doc_id:
                self.ledger.fail(doc_id, str(exc))
            self.hub.incr("docs.failed")
            return DocumentOutcome(doc_id=doc_id, source_uri=desc.uri, status=JobStatus.FAILED, error=f"extraction: {exc}")
        except Exception as exc:  # noqa: BLE001 - one bad document must never abort the batch
            if doc_id:
                self.ledger.fail(doc_id, repr(exc))
            self.hub.incr("docs.failed")
            return DocumentOutcome(doc_id=doc_id, source_uri=desc.uri, status=JobStatus.FAILED, error=f"{type(exc).__name__}: {exc}")

    async def _sink(self, doc_id: str, md_b: bytes, js_b: bytes, out: ExtractionOutput) -> list[str]:
        errors: list[str] = []
        for sink in self.cfg.sinks:
            try:
                if sink in ("knowledge", "qdrant", "neo4j"):
                    if self.router is None:
                        raise ValueError("knowledge sink needs an MCP router")
                    for r in await KnowledgeSink(self.router, collection=self.cfg.knowledge_collection).upsert(out.md_text, out.artifact):
                        if not r.ok:
                            errors.append(f"{r.sink}: {r.detail}")
                else:
                    r = await self.connector_for(sink).push_pair(sink, doc_id, md_b, js_b)
                    if not r.ok:
                        errors.append(f"{sink}: {r.detail}")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{sink}: {type(exc).__name__}: {exc}")
        return errors

    async def run(self, inputs: list[str]) -> BatchResult:
        if self.cfg.resume:
            self.ledger.reset_stale_running()
        targets = await self.discover(inputs)
        queue: asyncio.Queue[tuple[SourceConnector, SourceDescriptor]] = asyncio.Queue()
        for t in targets:
            queue.put_nowait(t)
        outcomes: list[DocumentOutcome] = []
        pool = self._executor()

        async def worker() -> None:
            while True:
                try:
                    conn, desc = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                outcomes.append(await self._process(conn, desc, pool))

        try:
            await asyncio.gather(*(worker() for _ in range(min(self.cfg.workers, max(1, len(targets))))))
        finally:
            pool.shutdown(wait=True, cancel_futures=False)
        return BatchResult(outcomes, self._write_manifest())

    def _write_manifest(self) -> BatchManifest:
        entries = self.ledger.terminal_entries()
        counts = self.ledger.counts()
        manifest = BatchManifest(
            created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), total=sum(counts.values()),
            complete=counts.get(JobStatus.COMPLETE.value, 0), quarantined=counts.get(JobStatus.QUARANTINED.value, 0),
            failed=counts.get(JobStatus.FAILED.value, 0), merkle_root=merkle_root(entries),
            leaves=[{"doc_id": d, "markdown_sha256": m, "json_sha256": j} for d, m, j in entries])
        _atomic_write(self.cfg.out_dir / "batch_manifest.json",
                      json.dumps(manifest.model_dump(mode="json"), indent=2, sort_keys=True).encode("utf-8"))
        return manifest


def main(argv: list[str] | None = None) -> int:
    from tools.cli import main as cli_main

    return cli_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
