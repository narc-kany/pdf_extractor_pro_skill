"""Router, connectors (against in-process MCP fakes), knowledge sink and the MCP server surface."""
from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path
from typing import Any

import pytest

import fixtures_factory as ff
from scripts.circuit_breaker import BreakerConfig
from scripts.concurrency_controller import execute_with_hedge
from scripts.telemetry_logger import TelemetryHub
from tools.gdrive_connector import GDriveConnector, parse_gdrive_uri
from tools.knowledge_sink import NEO4J_MERGE_CYPHER, KnowledgeSink, chunk_texts
from tools.mcp_router import HardAbortError, InProcessMCPTransport, MCPClientRouter, RouterConfig, ToolHttpError, ToolInvocationError, fetch_binary
from tools.mcp_schemas import FailurePolicy, FallbackEnvelope, SourceDescriptor, SourceKind
from tools.s3_connector import S3Connector, parse_s3_uri
from tools.sharepoint_connector import EntraTokenProvider, SharePointConnector, parse_sharepoint_uri


async def _nosleep(_: float) -> None:
    return None


def _router(t: InProcessMCPTransport, **kw: Any) -> MCPClientRouter:
    return MCPClientRouter(t, RouterConfig.default(), hub=TelemetryHub(), sleep=_nosleep, **kw)


def _chunker(data: bytes) -> Any:
    def h(a: dict[str, Any]) -> dict[str, Any]:
        off, ln = int(a["offset"]), int(a["length"])
        return {"data_b64": base64.b64encode(data[off: off + ln]).decode(), "eof": off + ln >= len(data)}

    return h


def test_uri_parsers() -> None:
    assert parse_s3_uri("s3://b/in/x.pdf") == ("b", "in/x.pdf")
    assert parse_gdrive_uri("gdrive://folder/abc") == ("folder", "abc")
    assert parse_sharepoint_uri("sharepoint://c.sharepoint.com/sites/Fin/Shared%20Documents/Reports/a.pdf") == (
        "https://c.sharepoint.com/sites/Fin", "Shared Documents", "Reports", "a.pdf")
    for bad in ("s3:///x", "http://x"):
        with pytest.raises(ToolInvocationError):
            parse_s3_uri(bad)
    with pytest.raises(ToolInvocationError):
        parse_gdrive_uri("gdrive://nope/1")


async def test_fetch_binary_is_chunked_and_complete() -> None:
    data = bytes(range(256)) * 100
    t = InProcessMCPTransport()
    t.set_handler("s3_get_object_stream", _chunker(data))
    spool = await fetch_binary(_router(t), "s3_get_object_stream", {"bucket": "b", "key": "k"}, chunk_bytes=1000)
    assert spool.read() == data and len([c for c in t.calls if c[1] == "s3_get_object_stream"]) == 26


async def test_router_rejects_undeclared_tool_and_hard_abort() -> None:
    t = InProcessMCPTransport()
    r = _router(t)
    with pytest.raises(ToolInvocationError):
        await r.dispatch("not_a_tool", {})
    cfg = RouterConfig.default()
    ts = cfg.tools["s3_list_objects"]
    hard = MCPClientRouter(t, cfg.with_tool("s3_list_objects", type(ts)(ts.server_id, 1000, True, FailurePolicy.HARD_ABORT, None, 2)),
                           hub=TelemetryHub(), sleep=_nosleep)
    t.set_failure("s3_list_objects", ToolHttpError(503), times=5)
    with pytest.raises(HardAbortError):
        await hard.dispatch("s3_list_objects", {"bucket": "b", "prefix": ""})


async def test_permanent_4xx_is_not_retried_or_counted_as_breaker_failure() -> None:
    t = InProcessMCPTransport()
    t.set_failure("s3_list_objects", ToolHttpError(404, "no such bucket"), times=3)
    r = _router(t)
    res = await r.dispatch("s3_list_objects", {"bucket": "b", "prefix": ""})
    assert not res.ok and res.attempts == 1 and len(t.calls) == 1
    assert r.breaker("mcp-s3-datalake").snapshot().failure_rate_ewma == pytest.approx(0.0)


async def test_hedge_wins_when_primary_is_slow() -> None:
    import asyncio

    calls = {"n": 0}

    async def fn() -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            await asyncio.sleep(0.5)
            return "slow"
        return "fast"

    out = await execute_with_hedge(fn, fn, idempotent=True, hedge_after_ms=20)
    assert out.value == "fast" and out.hedged and out.winner == "hedge"
    plain = await execute_with_hedge(fn, fn, idempotent=False, hedge_after_ms=1)
    assert not plain.hedged


async def test_sharepoint_pagination_metadata_and_fetch() -> None:
    pdf = ff.simple_prose(1, seed=1).pdf
    t = InProcessMCPTransport()

    def lister(a: dict[str, Any]) -> dict[str, Any]:
        item = lambda i: {"id": f"i{i}", "name": f"d{i}.pdf", "size": len(pdf), "eTag": f"e{i}", "lastModifiedDateTime": "2026-01-01T00:00:00Z",
                          "createdBy": {"user": {"displayName": "SYNTH_Author"}}, "sensitivityLabel": "Confidential", "siteUrl": "https://c.sharepoint.com/sites/Fin"}
        if a.get("page_token") == "p2":
            return {"drive_id": "D", "items": [item(2), {"id": "x", "name": "notes.txt", "size": 1}]}
        return {"drive_id": "D", "items": [item(1)], "@odata.nextLink": "p2"}

    t.set_handler("sharepoint_list_SiteDrives", lister)
    t.set_handler("sharepoint_stream_binary", _chunker(pdf))
    conn = SharePointConnector(_router(t))
    found = [d async for d in conn.list_sources("sharepoint://c.sharepoint.com/sites/Fin/Shared%20Documents/Reports")]
    assert [d.name for d in found] == ["d1.pdf", "d2.pdf"]
    assert found[0].author == "SYNTH_Author" and found[0].sensitivity_label == "Confidential" and found[0].etag == "e1"
    assert found[0].external_id == "D:i1" and found[0].kind is SourceKind.SHAREPOINT
    assert await conn.fetch(found[0]) == pdf


async def test_gdrive_md5_verification_and_acl() -> None:
    pdf = ff.simple_prose(1, seed=2).pdf
    t = InProcessMCPTransport()
    good = hashlib.md5(pdf).hexdigest()
    t.set_handler("gdrive_search_query", lambda a: {"files": [{"id": "f1", "name": "a.pdf", "size": len(pdf), "md5Checksum": good,
                                                                "modifiedTime": "2026-01-01T00:00:00Z", "owners": [{"displayName": "SYNTH_Owner"}],
                                                                "permissions": [{"type": "user", "role": "writer", "emailAddress": "synth@example.invalid", "id": "zz"}]}]})
    t.set_handler("gdrive_export_stream", _chunker(pdf))
    conn = GDriveConnector(_router(t))
    [d] = [x async for x in conn.list_sources("gdrive://folder/F")]
    assert d.md5 == good and d.acl == [{"type": "user", "role": "writer", "emailAddress": "synth@example.invalid"}]
    assert "'F' in parents and mimeType='application/pdf'" in t.calls[0][2]["query"]
    assert await conn.fetch(d) == pdf
    bad = SourceDescriptor(uri=d.uri, kind=d.kind, name=d.name, size=d.size, external_id="f1", md5="0" * 32)
    with pytest.raises(ToolInvocationError):
        await conn.fetch(bad)


async def test_s3_listing_filters_pdfs_and_verifies_etag() -> None:
    pdf = ff.simple_prose(1, seed=3).pdf
    t = InProcessMCPTransport()
    t.set_handler("s3_list_objects", lambda a: {"objects": [{"key": "in/a.pdf", "size": len(pdf), "etag": f"\"{hashlib.md5(pdf).hexdigest()}\"", "last_modified": "2026-01-01T00:00:00Z"},
                                                           {"key": "in/readme.txt", "size": 3, "etag": "x"}]})
    t.set_handler("s3_get_object_stream", _chunker(pdf))
    conn = S3Connector(_router(t))
    [d] = [x async for x in conn.list_sources("s3://b/in/")]
    assert d.name == "a.pdf" and d.md5 and await conn.fetch(d) == pdf
    t.set_handler("s3_get_object_stream", _chunker(pdf + b"corrupt"))
    with pytest.raises(ToolInvocationError):
        await conn.fetch(d)


async def test_knowledge_sink_idempotent_ids_and_parameterised_cypher() -> None:
    from features.document_extractor import ExtractionConfig, extract_document
    from scripts.integrity import compute_doc_id, sha256_bytes

    fx = ff.entities_doc()
    sha = sha256_bytes(fx.pdf)
    src = SourceDescriptor(uri="file:///s/e.pdf", kind=SourceKind.LOCAL, name="e.pdf", modified_epoch=1)
    out = extract_document(fx.pdf, src, compute_doc_id(sha, src.uri, 1), sha, ExtractionConfig(ingested_at="2026-01-01T00:00:00Z"))
    t = InProcessMCPTransport()
    t.set_handler("qdrant_upsert_chunks", lambda a: {})
    t.set_handler("neo4j_merge_document_graph", lambda a: {})
    results = await KnowledgeSink(_router(t), collection="c").upsert(out.md_text, out.artifact)
    assert all(r.ok for r in results)
    q = next(c for c in t.calls if c[1] == "qdrant_upsert_chunks")[2]
    assert [p["id"] for p in q["points"]] == [c.chunk_id for c in out.artifact.knowledge_graph_payload.chunk_manifest]
    n = next(c for c in t.calls if c[1] == "neo4j_merge_document_graph")[2]
    assert n["cypher"] == NEO4J_MERGE_CYPHER and "$entities" in n["cypher"] and "acme" not in n["cypher"].lower()
    assert chunk_texts(out.md_text, out.artifact)[0]["text"].strip()


async def test_mcp_server_registers_tools_and_resources() -> None:
    from tools.mcp_server import build_server

    srv = build_server(Path("."))
    names = {t.name for t in await srv.list_tools()}
    assert {"pdf_extract", "pdf_extract_bulk", "pdf_verify_pair", "pdf_get_schema", "job_status"} <= names
    uris = {str(r.uri) for r in await srv.list_resources()}
    assert "pdfx://schema/document-artifact" in uris


async def test_entra_token_provider_single_flight_and_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    monkeypatch.setenv("MS_TENANT_ID", "tenant")
    monkeypatch.setenv("MS_CLIENT_ID", "client")
    monkeypatch.setenv("MS_AUTHORITY_HOST", "https://login.invalid")
    monkeypatch.setenv("MS_REFRESH_TOKEN", "r0")
    seen: list[dict[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        form = dict(x.split("=", 1) for x in req.content.decode().split("&"))
        seen.append(form)
        return httpx.Response(200, json={"access_token": f"tok{len(seen)}", "expires_in": 3600, "refresh_token": f"r{len(seen)}"})

    now = [0.0]
    prov = EntraTokenProvider(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), clock=lambda: now[0])
    import asyncio

    toks = await asyncio.gather(*(prov.get_token() for _ in range(10)))
    assert set(toks) == {"tok1"} and len(seen) == 1, "single-flight refresh"
    now[0] = 3500.0
    assert await prov.get_token() == "tok2" and seen[1]["refresh_token"] == "r1", "refresh token rotates"
    monkeypatch.delenv("MS_TENANT_ID")
    prov2 = EntraTokenProvider()
    with pytest.raises(ToolInvocationError):
        await prov2.get_token()


def test_fallback_envelope_is_frozen_and_typed() -> None:
    fe = FallbackEnvelope(tool="t", reason="open", breaker_state="OPEN")
    assert fe.is_fallback and fe.degraded
    with pytest.raises(Exception):
        fe.reason = "x"  # type: ignore[misc]
    assert BreakerConfig().failure_rate_threshold == 0.05


def test_no_hardcoded_secrets() -> None:
    root = Path(__file__).resolve().parent.parent
    pat = re.compile(r"(AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_\-]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)")
    for f in list((root / "tools").glob("*.py")) + list((root / "scripts").glob("*.py")) + list((root / "features").glob("*.py")) + [root / "skill.json"]:
        assert not pat.search(f.read_text(encoding="utf-8")), f


async def test_real_mcp_sdk_transport_against_own_stdio_server(tmp_path: Path) -> None:
    """End to end over a real MCP stdio session: McpSdkTransport -> `cli.py serve` -> tool call."""
    import sys

    from tools.mcp_router import McpSdkTransport, ServerSettings

    root = Path(__file__).resolve().parent.parent
    servers = {"self": ServerSettings(server_id="self", transport="stdio", command=sys.executable,
                                      args=(str(root / "tools" / "cli.py"), "serve", "--transport", "stdio", "--out", str(tmp_path)))}
    transport = McpSdkTransport(servers)
    try:
        schema = await transport.call("self", "pdf_get_schema", {}, timeout_s=60.0)
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        pdf = tmp_path / "doc.pdf"
        pdf.write_bytes(ff.simple_prose(1, seed=77).pdf)
        res = await transport.call("self", "pdf_extract", {"source": str(pdf), "out_dir": str(tmp_path / "out"), "ocr": "none"}, timeout_s=120.0)
        assert res["total"] == 1 and res["outcomes"][0]["status"] == "COMPLETE"
        md = next((tmp_path / "out").glob("*.md"))
        ver = await transport.call("self", "pdf_verify_pair", {"md_path": str(md), "json_path": str(md.with_suffix(".json"))}, timeout_s=60.0)
        assert ver["ok"] is True, ver
    finally:
        await transport.close()
