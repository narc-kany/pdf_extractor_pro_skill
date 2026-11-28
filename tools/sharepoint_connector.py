"""SharePoint Online / OneDrive connector (MCP client wrapper over Microsoft Graph tools).

URI form:  ``sharepoint://<host>/sites/<site>/<library>/<folder...>`` (a ``.pdf`` leaf addresses one file).

MCP tool contracts (server ``mcp-sharepoint-enterprise``; every call is dispatched through the router
so the breaker / limiter / token bucket always apply):

* ``sharepoint_list_SiteDrives``  args ``{site_url, library, folder_path, page_token?}``
  -> ``{drive_id, items:[{id, name, size, eTag, lastModifiedDateTime, webUrl, createdBy, sensitivityLabel, siteUrl, mimeType}],
        next_page_token | @odata.nextLink}``
* ``sharepoint_stream_binary``    args ``{drive_id, item_id, offset, length}`` -> ``{data_b64, eof}``
* ``sharepoint_push_artifacts``   args ``{operation: upload|delete, drive_id, folder_path, files|names}``

Descriptor ``external_id`` is ``"<drive_id>:<item_id>"``. OAuth2 (Entra ID) tokens come from
``EntraTokenProvider`` - delegated refresh-token flow when ``MS_REFRESH_TOKEN`` is set, otherwise
client credentials - refreshed single-flight shortly before expiry. Nothing secret is hardcoded.
"""
from __future__ import annotations

import asyncio
import base64
import os
import time
from typing import Any, AsyncIterator, Final
from urllib.parse import quote, unquote, urlsplit

import httpx

from scripts.integrity import epoch_seconds
from tools.mcp_router import MCPClientRouter, ToolInvocationError, env_required, fetch_binary
from tools.mcp_schemas import SinkResult, SourceDescriptor, SourceKind

__all__ = ["EntraTokenProvider", "SharePointConnector", "parse_sharepoint_uri"]

SCOPES: Final = "https://graph.microsoft.com/Sites.Read.All https://graph.microsoft.com/Files.ReadWrite.All offline_access"
REFRESH_SKEW_S: Final = 120.0


class EntraTokenProvider:
    """OAuth2 token source for Microsoft Graph with single-flight refresh (env-configured)."""

    def __init__(self, *, client: httpx.AsyncClient | None = None, clock: Any = time.time) -> None:
        self._client = client
        self._clock = clock
        self._lock = asyncio.Lock()
        self._token: str | None = None
        self._expires_at = 0.0
        self._refresh_token: str | None = os.environ.get("MS_REFRESH_TOKEN")

    async def get_token(self) -> str:
        if self._token and self._clock() < self._expires_at - REFRESH_SKEW_S:
            return self._token
        async with self._lock:
            if self._token and self._clock() < self._expires_at - REFRESH_SKEW_S:
                return self._token
            await self._refresh()
            assert self._token is not None
            return self._token

    async def _refresh(self) -> None:
        tenant, cid = env_required("MS_TENANT_ID"), env_required("MS_CLIENT_ID")
        authority = env_required("MS_AUTHORITY_HOST").rstrip("/")
        form: dict[str, str] = {"client_id": cid, "scope": SCOPES}
        secret = os.environ.get("MS_CLIENT_SECRET")
        if secret:
            form["client_secret"] = secret
        if self._refresh_token:
            form.update(grant_type="refresh_token", refresh_token=self._refresh_token)
        else:
            if not secret:
                raise ToolInvocationError("auth", "set MS_REFRESH_TOKEN (delegated) or MS_CLIENT_SECRET (client credentials)")
            form.update(grant_type="client_credentials", scope="https://graph.microsoft.com/.default")
        client = self._client or httpx.AsyncClient(timeout=30.0)
        try:
            resp = await client.post(f"{authority}/{tenant}/oauth2/v2.0/token", data=form)
        finally:
            if self._client is None:
                await client.aclose()
        if resp.status_code != 200:
            raise ToolInvocationError("auth", f"token endpoint returned HTTP {resp.status_code}")
        body = resp.json()
        self._token = body["access_token"]
        self._expires_at = self._clock() + float(body.get("expires_in", 3600))
        if body.get("refresh_token"):
            self._refresh_token = body["refresh_token"]


def parse_sharepoint_uri(uri: str) -> tuple[str, str, str, str]:
    """-> (site_url, library, folder_path, leaf_pdf_name or '')."""
    parts = urlsplit(uri)
    segs = [unquote(s) for s in parts.path.split("/") if s]
    if len(segs) < 2 or segs[0].lower() != "sites":
        raise ToolInvocationError("sharepoint", f"URI must look like sharepoint://host/sites/<site>/<library>/...: {uri}")
    site_url = f"https://{parts.netloc}/sites/{segs[1]}"
    library = segs[2] if len(segs) > 2 else ""
    rest = segs[3:]
    leaf = rest[-1] if rest and rest[-1].lower().endswith(".pdf") else ""
    folder = "/".join(rest[:-1] if leaf else rest)
    return site_url, library, folder, leaf


class SharePointConnector:
    scheme = "sharepoint"

    def __init__(self, router: MCPClientRouter) -> None:
        self.router = router

    def _uri(self, host_site: str, library: str, folder: str, name: str) -> str:
        p = urlsplit(host_site)
        path = "/".join(quote(s) for s in [*p.path.split("/")[1:], library, *([folder] if folder else []), name] if s)
        return f"sharepoint://{p.netloc}/{path}"

    async def list_sources(self, uri: str) -> AsyncIterator[SourceDescriptor]:
        site_url, library, folder, leaf = parse_sharepoint_uri(uri)
        token: str | None = None
        while True:
            args: dict[str, Any] = {"site_url": site_url, "library": library, "folder_path": folder, "mime_type": "application/pdf"}
            if token:
                args["page_token"] = token
            payload = await self.router.call_ok("sharepoint_list_SiteDrives", args)
            drive_id = str(payload.get("drive_id", ""))
            for it in payload.get("items", []):
                name = str(it["name"])
                if not name.lower().endswith(".pdf") or (leaf and name != leaf):
                    continue
                created = (it.get("createdBy") or {}).get("user", {}) if isinstance(it.get("createdBy"), dict) else {}
                yield SourceDescriptor(
                    uri=self._uri(site_url, library, folder, name), kind=SourceKind.SHAREPOINT, name=name, size=it.get("size"),
                    modified_epoch=epoch_seconds(it["lastModifiedDateTime"]) if it.get("lastModifiedDateTime") else 0,
                    external_id=f"{drive_id}:{it['id']}", etag=it.get("eTag"), author=created.get("displayName"),
                    sensitivity_label=it.get("sensitivityLabel"), site_url=it.get("siteUrl") or site_url)
            token = payload.get("next_page_token") or payload.get("@odata.nextLink")
            if not token:
                return

    async def fetch(self, desc: SourceDescriptor) -> bytes:
        if not desc.external_id or ":" not in desc.external_id:
            raise ToolInvocationError("sharepoint_stream_binary", "descriptor has no drive:item id")
        drive_id, item_id = desc.external_id.split(":", 1)
        spool = await fetch_binary(self.router, "sharepoint_stream_binary", {"drive_id": drive_id, "item_id": item_id}, expected_size=desc.size)
        try:
            return spool.read()
        finally:
            spool.close()

    async def push_pair(self, target_uri: str, doc_id: str, md: bytes, js: bytes) -> SinkResult:
        site_url, library, folder, _ = parse_sharepoint_uri(target_uri)
        drives = await self.router.call_ok("sharepoint_list_SiteDrives", {"site_url": site_url, "library": library, "folder_path": folder, "list_only": True})
        drive_id = str(drives.get("drive_id", ""))
        base = {"drive_id": drive_id, "folder_path": folder}
        files = [(f"{doc_id}.json", js, "application/json"), (f"{doc_id}.md", md, "text/markdown")]
        uploaded: list[str] = []
        for name, data, ctype in files:
            res = await self.router.dispatch("sharepoint_push_artifacts", {
                **base, "operation": "upload", "files": [{"name": name, "content_b64": base64.b64encode(data).decode(), "content_type": ctype}]})
            if not res.ok:
                if uploaded:
                    await self.router.dispatch("sharepoint_push_artifacts", {**base, "operation": "delete", "names": uploaded})
                return SinkResult(sink=target_uri, doc_id=doc_id, ok=False, detail=res.error or "upload failed", rolled_back=bool(uploaded))
            uploaded.append(name)
        return SinkResult(sink=target_uri, doc_id=doc_id, ok=True, detail="pair uploaded")

