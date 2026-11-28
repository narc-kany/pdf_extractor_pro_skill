"""Google Drive connector (MCP client wrapper; server ``mcp-google-drive`` over stdio).

URI forms: ``gdrive://folder/<folderId>`` (all PDFs in the folder) and ``gdrive://file/<fileId>``.

Tool contracts:
* ``gdrive_search_query``  args ``{query, page_size, page_token?}``
  -> ``{files:[{id, name, size, md5Checksum, modifiedTime, owners, permissions}], next_page_token?}``
* ``gdrive_export_stream`` args ``{file_id, offset, length}`` -> ``{data_b64, eof}``
* ``gdrive_upload_pair``   args ``{operation: upload|delete, folder_id, files|file_ids}`` -> ``{file_ids:[...]}``

Service-account authentication is performed by the Drive MCP server itself through the environment
variable named in ``skill.json`` (``GOOGLE_APPLICATION_CREDENTIALS``); no JWT or key material ever
passes through this package. Downloads are verified against Drive's ``md5Checksum``.
"""
from __future__ import annotations

import base64
import hashlib
from typing import Any, AsyncIterator

from scripts.integrity import epoch_seconds
from tools.mcp_router import MCPClientRouter, ToolInvocationError, fetch_binary
from tools.mcp_schemas import SinkResult, SourceDescriptor, SourceKind

__all__ = ["GDriveConnector", "parse_gdrive_uri"]


def parse_gdrive_uri(uri: str) -> tuple[str, str]:
    """-> (``folder`` | ``file``, id)."""
    if not uri.startswith("gdrive://"):
        raise ToolInvocationError("gdrive", f"not a gdrive URI: {uri}")
    kind, _, ident = uri[len("gdrive://"):].partition("/")
    if kind not in ("folder", "file") or not ident:
        raise ToolInvocationError("gdrive", "URI must be gdrive://folder/<id> or gdrive://file/<id>")
    return kind, ident.strip("/")


def _esc(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


class GDriveConnector:
    scheme = "gdrive"

    def __init__(self, router: MCPClientRouter) -> None:
        self.router = router

    async def list_sources(self, uri: str) -> AsyncIterator[SourceDescriptor]:
        kind, ident = parse_gdrive_uri(uri)
        query = (f"'{_esc(ident)}' in parents and mimeType='application/pdf' and trashed=false" if kind == "folder"
                 else f"name != '' and mimeType='application/pdf' and trashed=false and id='{_esc(ident)}'")
        token: str | None = None
        while True:
            args: dict[str, Any] = {"query": query, "page_size": 100}
            if token:
                args["page_token"] = token
            payload = await self.router.call_ok("gdrive_search_query", args)
            for f in payload.get("files", []):
                owners = f.get("owners") or []
                yield SourceDescriptor(
                    uri=f"gdrive://file/{f['id']}", kind=SourceKind.GDRIVE, name=str(f["name"]),
                    size=int(f["size"]) if f.get("size") is not None else None,
                    modified_epoch=epoch_seconds(f["modifiedTime"]) if f.get("modifiedTime") else 0,
                    external_id=str(f["id"]), md5=f.get("md5Checksum"),
                    author=(owners[0].get("displayName") if owners and isinstance(owners[0], dict) else None),
                    acl=[{k: str(v) for k, v in p.items() if k in ("type", "role", "emailAddress", "domain")}
                         for p in (f.get("permissions") or []) if isinstance(p, dict)])
            token = payload.get("next_page_token")
            if not token:
                return

    async def fetch(self, desc: SourceDescriptor) -> bytes:
        if not desc.external_id:
            raise ToolInvocationError("gdrive_export_stream", "descriptor has no file id")
        spool = await fetch_binary(self.router, "gdrive_export_stream", {"file_id": desc.external_id}, expected_size=desc.size)
        try:
            data = spool.read()
        finally:
            spool.close()
        if desc.md5 and hashlib.md5(data).hexdigest() != desc.md5.lower():  # noqa: S324 - integrity check, not security
            raise ToolInvocationError("gdrive_export_stream", f"md5Checksum mismatch for {desc.external_id}")
        return data

    async def push_pair(self, target_uri: str, doc_id: str, md: bytes, js: bytes) -> SinkResult:
        kind, folder_id = parse_gdrive_uri(target_uri)
        if kind != "folder":
            raise ToolInvocationError("gdrive_upload_pair", "sink must be gdrive://folder/<id>")
        created: list[str] = []
        for name, data, ctype in ((f"{doc_id}.json", js, "application/json"), (f"{doc_id}.md", md, "text/markdown")):
            res = await self.router.dispatch("gdrive_upload_pair", {
                "operation": "upload", "folder_id": folder_id,
                "files": [{"name": name, "content_b64": base64.b64encode(data).decode(), "content_type": ctype}]})
            if not res.ok:
                if created:
                    await self.router.dispatch("gdrive_upload_pair", {"operation": "delete", "folder_id": folder_id, "file_ids": created})
                return SinkResult(sink=target_uri, doc_id=doc_id, ok=False, detail=res.error or "upload failed", rolled_back=bool(created))
            created.extend(str(i) for i in res.payload.get("file_ids", []))
        return SinkResult(sink=target_uri, doc_id=doc_id, ok=True, detail="pair uploaded")
