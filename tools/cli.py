"""``pdfx`` command line: extract | resume | verify | schema | serve.

    python tools/cli.py extract <path|glob|s3://|sharepoint://|gdrive://> --out DIR [--sink URI]... [--workers N]
                                [--ocr none|tesseract|claude|auto] [--redact-pii] [--strict] [--no-resume]
    python tools/cli.py resume  --out DIR  [same source args as the original run]
    python tools/cli.py verify  DIR
    python tools/cli.py schema  > document-artifact.schema.json
    python tools/cli.py serve   --transport stdio|http

Exit codes: 0 ok, 1 functional failure (failed / quarantined documents, verification errors), 2 usage.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.integrity import merkle_root, verify_pair  # noqa: E402
from tools.mcp_schemas import DocumentArtifact, JobStatus, json_schema  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pdfx", description="Lossless PDF -> Markdown + analytical JSON")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("extract", "resume"):
        s = sub.add_parser(name)
        s.add_argument("sources", nargs="+" if name == "extract" else "*")
        s.add_argument("--out", required=True)
        s.add_argument("--sink", action="append", default=[])
        s.add_argument("--workers", type=int, default=4)
        s.add_argument("--ocr", choices=["none", "tesseract", "claude", "auto"], default="auto")
        s.add_argument("--redact-pii", action="store_true")
        s.add_argument("--strict", action="store_true")
        s.add_argument("--no-resume", action="store_true")
        s.add_argument("--threads", action="store_true", help="use threads instead of processes")
        s.add_argument("--eta-min", type=float, default=0.998)
        s.add_argument("--kl-max", type=float, default=1e-4)
        s.add_argument("--knowledge-collection", default="pdfx_chunks")
    v = sub.add_parser("verify")
    v.add_argument("dir")
    sub.add_parser("schema")
    sv = sub.add_parser("serve")
    sv.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    sv.add_argument("--out", default=None, help="default output directory (default: $PDFX_OUT_DIR or ~/pdfx_out)")
    return p


def _needs_router(sources: list[str], sinks: list[str]) -> bool:
    return any(u.split("://", 1)[0].lower() in ("sharepoint", "gdrive", "s3", "knowledge", "qdrant", "neo4j") for u in [*sources, *sinks])


def cmd_verify(directory: str) -> int:
    d = Path(directory)
    bad = 0
    entries: list[tuple[str, str, str]] = []
    from scripts.integrity import json_companion_sha256, markdown_body_sha256

    for js in sorted(d.glob("*.json")):
        if js.name == "batch_manifest.json":
            continue
        obj = json.loads(js.read_text(encoding="utf-8"))
        md = d / f"{js.stem}.md"
        if not md.is_file():
            print(f"FAIL {js.name}: companion {md.name} missing")
            bad += 1
            continue
        errs = verify_pair(md.read_text(encoding="utf-8"), obj, md_filename=md.name)
        try:
            DocumentArtifact.model_validate(obj)
        except Exception as exc:  # noqa: BLE001
            errs.append(f"schema: {exc}")
        if errs:
            bad += 1
            print(f"FAIL {js.stem}: " + "; ".join(errs))
        else:
            entries.append((js.stem, markdown_body_sha256(md.read_text(encoding="utf-8")), json_companion_sha256(obj)))
    root = merkle_root(entries)
    man = d / "batch_manifest.json"
    if man.is_file():
        stored = json.loads(man.read_text(encoding="utf-8"))
        mine = {(l["doc_id"], l["markdown_sha256"], l["json_sha256"]) for l in stored.get("leaves", [])}
        if mine != set(entries):
            print("WARN batch_manifest.json leaves differ from artifacts on disk (partial / newer run?)")
    print(f"verified {len(entries)} pair(s), {bad} failure(s); merkle_root={root}")
    return 1 if bad else 0


async def _run_extract(args: argparse.Namespace) -> int:
    from tools.mcp_router import McpSdkTransport, MCPClientRouter, RouterConfig
    from tools.parallel_executor import BulkExtractionExecutor, ExecutorConfig

    cfg = ExecutorConfig(out_dir=Path(args.out), workers=args.workers, use_processes=not args.threads, ocr_mode=args.ocr,
                         redact_pii=args.redact_pii, strict=args.strict, resume=not args.no_resume, eta_min=args.eta_min,
                         kl_max=args.kl_max, sinks=args.sink, knowledge_collection=args.knowledge_collection)
    router = None
    transport = None
    if _needs_router(args.sources, args.sink):
        rc = RouterConfig.default()
        transport = McpSdkTransport(rc.servers)
        router = MCPClientRouter(transport, rc)
    executor = BulkExtractionExecutor(cfg, router=router)
    try:
        result = await executor.run(args.sources)
    finally:
        executor.close()
        if transport is not None:
            await transport.close()
    for o in result.outcomes:
        tag = "SKIP" if o.skipped_resume else o.status.value
        print(f"{tag:11s} {o.doc_id or '-'}  {o.source_uri}" + (f"  [{'; '.join(o.gate_failures)}]" if o.gate_failures else "")
              + (f"  ERROR {o.error}" if o.error else ""))
    m = result.manifest
    print(f"total={m.total} complete={m.complete} quarantined={m.quarantined} failed={m.failed} merkle_root={m.merkle_root}")
    return 0 if all(o.status in (JobStatus.COMPLETE, JobStatus.QUARANTINED) for o in result.outcomes) else 1


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.cmd in ("extract", "resume"):
        if args.cmd == "resume" and not args.sources:
            print("resume requires the same sources as the interrupted run", file=sys.stderr)
            return 2
        return asyncio.run(_run_extract(args))
    if args.cmd == "verify":
        return cmd_verify(args.dir)
    if args.cmd == "schema":
        sys.stdout.write(json.dumps(json_schema(), indent=2, sort_keys=True) + "\n")
        return 0
    if args.cmd == "serve":
        from tools.mcp_server import default_out_dir, serve

        serve(args.transport, default_out_dir(args.out))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
