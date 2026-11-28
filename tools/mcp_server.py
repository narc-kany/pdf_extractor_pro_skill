"""Expose this skill itself as an MCP server (stdio or streamable HTTP) so other agents can call it.

Tools:   pdf_extract, pdf_extract_bulk, pdf_verify_pair, pdf_get_schema, job_status
Resources: ``pdfx://schema/document-artifact`` and ``pdfx://reference/<name>`` (read-only guideline docs).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from scripts.integrity import verify_pair
from scripts.state_manager import CheckpointLedger
from tools.mcp_schemas import DocumentArtifact, json_schema
from tools.parallel_executor import BulkExtractionExecutor, ExecutorConfig

__all__ = ["build_server", "serve"]

REFERENCE_DIR = Path(__file__).resolve().parent.parent / "reference"


def build_server(default_out: Path) -> FastMCP:
    mcp = FastMCP("pdf-extractor-pro")

    async def _run(sources: list[str], out_dir: str | None, ocr: str, redact_pii: bool, workers: int) -> dict[str, Any]:
        cfg = ExecutorConfig(out_dir=Path(out_dir) if out_dir else default_out, workers=workers, use_processes=False, ocr_mode=ocr,
                             redact_pii=redact_pii)
        res = await BulkExtractionExecutor(cfg).run(sources)
        return {"merkle_root": res.manifest.merkle_root, "total": res.manifest.total,
                "outcomes": [o.model_dump(mode="json") for o in res.outcomes]}

    @mcp.tool()
    async def pdf_extract(source: str, out_dir: str | None = None, ocr: str = "auto", redact_pii: bool = False) -> dict[str, Any]:
        """Convert one local PDF (or directory/glob) to a verified {doc_id}.md + {doc_id}.json pair."""
        return await _run([source], out_dir, ocr, redact_pii, 1)

    @mcp.tool()
    async def pdf_extract_bulk(sources: list[str], out_dir: str | None = None, ocr: str = "auto", redact_pii: bool = False,
                               workers: int = 4) -> dict[str, Any]:
        """Bulk-convert many local sources with checkpointed, resumable processing."""
        return await _run(sources, out_dir, ocr, redact_pii, max(1, min(workers, 16)))

    @mcp.tool()
    def pdf_verify_pair(md_path: str, json_path: str) -> dict[str, Any]:
        """Verify the bijection, cross-hashes and schema of one artifact pair."""
        md = Path(md_path)
        obj = json.loads(Path(json_path).read_text(encoding="utf-8"))
        errs = verify_pair(md.read_text(encoding="utf-8"), obj, md_filename=md.name)
        try:
            DocumentArtifact.model_validate(obj)
        except Exception as exc:  # noqa: BLE001
            errs.append(f"schema: {exc}")
        return {"ok": not errs, "errors": errs}

    @mcp.tool()
    def pdf_get_schema() -> dict[str, Any]:
        """Return the Draft 2020-12 JSON Schema of {doc_id}.json."""
        return json_schema()

    @mcp.tool()
    def job_status(ledger_path: str | None = None) -> dict[str, Any]:
        """Counts per status from the checkpoint ledger."""
        path = Path(ledger_path) if ledger_path else default_out / "pdfx_state.db"
        if not path.is_file():
            return {"error": f"no ledger at {path}"}
        with CheckpointLedger(path) as led:
            return {"counts": led.counts(), "pending": [r.doc_id for r in led.pending()]}

    @mcp.resource("pdfx://schema/document-artifact")
    def schema_resource() -> str:
        return json.dumps(json_schema(), indent=2, sort_keys=True)

    @mcp.resource("pdfx://reference/{name}")
    def reference_resource(name: str) -> str:
        safe = Path(name).name
        for cand in (REFERENCE_DIR / safe, REFERENCE_DIR / f"{safe}.md", REFERENCE_DIR / "prompts" / safe, REFERENCE_DIR / "prompts" / f"{safe}.md"):
            if cand.is_file():
                return cand.read_text(encoding="utf-8")
        return f"unknown reference document: {safe}"

    return mcp


def serve(transport: str, default_out: Path) -> None:
    server = build_server(default_out)
    server.run(transport="stdio" if transport == "stdio" else "streamable-http")
