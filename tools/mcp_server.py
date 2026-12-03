"""Expose this skill itself as an MCP server (stdio or streamable HTTP) so other agents can call it.

Tools:   pdf_extract, pdf_extract_bulk, pdf_verify_pair, pdf_get_schema, job_status
Resources: ``pdfx://schema/document-artifact`` and ``pdfx://reference/<name>`` (read-only guideline docs).

Launch:  ``pdfx-mcp`` (installed entry point) or ``uvx --from git+https://github.com/narc-kany/pdf_extractor_pro_skill pdfx-mcp``.
Output directory: ``--out`` > ``$PDFX_OUT_DIR`` > ``~/pdfx_out``. The server handles local files only; cloud sources
(S3 / SharePoint / Drive) and knowledge sinks are available through the ``pdfx`` CLI.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from scripts.integrity import verify_pair
from scripts.state_manager import CheckpointLedger
from tools.mcp_schemas import DocumentArtifact, json_schema
from tools.parallel_executor import BulkExtractionExecutor, ExecutorConfig

__all__ = ["build_server", "serve", "default_out_dir", "main"]

REFERENCE_DIR = Path(__file__).resolve().parent.parent / "reference"

OcrMode = Literal["auto", "none", "tesseract", "claude"]
SourceArg = Annotated[str, Field(description="Absolute path to a local PDF file, a directory (searched recursively) or a glob pattern.")]
OutDirArg = Annotated[str | None, Field(description="Absolute output directory for the .md/.json pairs. Defaults to the server's "
                                                    "configured output directory ($PDFX_OUT_DIR or ~/pdfx_out).")]
OcrArg = Annotated[OcrMode, Field(description="OCR fallback for scanned pages: 'auto' (use what is available), 'none', "
                                              "'tesseract' (needs the tesseract binary) or 'claude' (needs ANTHROPIC_API_KEY; sends page "
                                              "images to the Anthropic API).")]
RedactArg = Annotated[bool, Field(description="Redact PII (emails, phone numbers, card numbers, SSN, PAN, Aadhaar) in the output.")]


def default_out_dir(explicit: str | os.PathLike[str] | None = None) -> Path:
    """Resolve the output directory: explicit value, then ``$PDFX_OUT_DIR``, then ``~/pdfx_out`` (never the process cwd)."""
    raw = explicit or os.environ.get("PDFX_OUT_DIR") or (Path.home() / "pdfx_out")
    return Path(raw).expanduser().resolve()


def build_server(default_out: Path) -> FastMCP:
    mcp = FastMCP("pdf-extractor-pro")

    async def _run(sources: list[str], out_dir: str | None, ocr: str, redact_pii: bool, workers: int) -> dict[str, Any]:
        out = Path(out_dir).expanduser().resolve() if out_dir else default_out
        cfg = ExecutorConfig(out_dir=out, workers=workers, use_processes=False, ocr_mode=ocr, redact_pii=redact_pii)
        res = await BulkExtractionExecutor(cfg).run(sources)
        return {"out_dir": str(out), "merkle_root": res.manifest.merkle_root, "total": res.manifest.total,
                "outcomes": [o.model_dump(mode="json") for o in res.outcomes]}

    @mcp.tool()
    async def pdf_extract(source: SourceArg, out_dir: OutDirArg = None, ocr: OcrArg = "auto",
                          redact_pii: RedactArg = False) -> dict[str, Any]:
        """Convert a local PDF (or every PDF in a directory/glob) into a verified {doc_id}.md + {doc_id}.json pair.

        Returns out_dir, the batch Merkle root, the document count and one outcome per document
        (doc_id, status COMPLETE / QUARANTINED / FAILED, md_path / json_path, SHA-256 hashes, gate_failures, error).
        """
        return await _run([source], out_dir, ocr, redact_pii, 1)

    @mcp.tool()
    async def pdf_extract_bulk(
        sources: Annotated[list[str], Field(min_length=1, description="Absolute paths, directories or glob patterns of local PDFs.")],
        out_dir: OutDirArg = None,
        ocr: OcrArg = "auto",
        redact_pii: RedactArg = False,
        workers: Annotated[int, Field(ge=1, le=16, description="Parallel workers (1-16).")] = 4,
    ) -> dict[str, Any]:
        """Bulk-convert many local PDFs with checkpointed, resumable processing (already finished documents are skipped).

        Returns the same envelope as pdf_extract with one outcome per document.
        """
        return await _run(sources, out_dir, ocr, redact_pii, max(1, min(workers, 16)))

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def pdf_verify_pair(
        md_path: Annotated[str, Field(description="Absolute path to the {doc_id}.md file.")],
        json_path: Annotated[str, Field(description="Absolute path to the companion {doc_id}.json file.")],
    ) -> dict[str, Any]:
        """Verify one artifact pair: filename bijection, SHA-256 cross-hashes and JSON Schema validity.

        Returns {"ok": bool, "errors": [str]}.
        """
        md, js = Path(md_path).expanduser(), Path(json_path).expanduser()
        missing = [str(p) for p in (md, js) if not p.is_file()]
        if missing:
            return {"ok": False, "errors": [f"file not found: {m}" for m in missing]}
        try:
            obj = json.loads(js.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return {"ok": False, "errors": [f"invalid JSON: {exc}"]}
        errs = verify_pair(md.read_text(encoding="utf-8"), obj, md_filename=md.name)
        try:
            DocumentArtifact.model_validate(obj)
        except Exception as exc:  # noqa: BLE001
            errs.append(f"schema: {exc}")
        return {"ok": not errs, "errors": errs}

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def pdf_get_schema() -> dict[str, Any]:
        """Return the JSON Schema (Draft 2020-12) that every {doc_id}.json artifact satisfies."""
        return json_schema()

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def job_status(
        ledger_path: Annotated[str | None, Field(description="Absolute path to a pdfx_state.db ledger. Defaults to "
                                                             "<server output dir>/pdfx_state.db.")] = None,
    ) -> dict[str, Any]:
        """Report per-status document counts and pending doc_ids from a bulk run's checkpoint ledger."""
        path = Path(ledger_path).expanduser() if ledger_path else default_out / "pdfx_state.db"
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


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="pdfx-mcp", description="PDF Extractor Pro MCP server (lossless PDF -> Markdown + JSON).")
    p.add_argument("--transport", choices=["stdio", "http"], default="stdio", help="MCP transport (default: stdio)")
    p.add_argument("--out", default=None, help="default output directory (default: $PDFX_OUT_DIR or ~/pdfx_out)")
    args = p.parse_args(argv)
    serve(args.transport, default_out_dir(args.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
