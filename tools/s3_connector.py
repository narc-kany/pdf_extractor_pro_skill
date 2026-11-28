"""AWS S3 data-lake connector (MCP client wrapper; server ``mcp-s3-datalake`` over stdio).

URI form: ``s3://<bucket>/<prefix-or-key.pdf>``.

Tool contracts:
* ``s3_list_objects``       args ``{bucket, prefix, continuation_token?}`` -> ``{objects:[{key,size,etag,last_modified}], next_token?}``
  (an extension of the manifest's ``tools_consumed`` - prefix globbing needs a listing tool)
* ``s3_get_object_stream``  args ``{bucket, key, offset, length}`` -> ``{data_b64, eof}``
* ``s3_put_matched_pair``   args ``{operation: put|delete, bucket, files|keys}``

AWS credentials are resolved by the S3 MCP server from the standard environment variables listed
in ``skill.json`` (``AWS_PROFILE`` / ``AWS_ACCESS_KEY_ID`` ...); nothing is read or stored here.
Single-part S3 ETags are MD5 digests and are verified after download.
"""
from __future__ import annotations

import base64
import hashlib
from typing import Any, AsyncIterator

from scripts.integrity import epoch_seconds
from tools.mcp_router import MCPClientRouter, ToolInvocationError, fetch_binary
from tools.mcp_schemas import SinkResult, SourceDescriptor, SourceKind

__all__ = ["S3Connector", "parse_s3_uri"]


def parse_s3_uri(uri: str) -> tuple[str, str]:
    if not uri.startswith("s3://"):
        raise ToolInvocationError("s3", f"not an s3 URI: {uri}")
    bucket, _, key = uri[len("s3://"):].partition("/")
    if not bucket:
        raise ToolInvocationError("s3", "URI must be s3://<bucket>/<prefix>")
    return bucket, key


class S3Connector:
    scheme = "s3"

    def __init__(self, router: MCPClientRouter) -> None:
        self.router = router

    async def list_sources(self, uri: str) -> AsyncIterator[SourceDescriptor]:
        bucket, prefix = parse_s3_uri(uri)
        token: str | None = None
        while True:
            args: dict[str, Any] = {"bucket": bucket, "prefix": prefix}
            if token:
                args["continuation_token"] = token
            payload = await self.router.call_ok("s3_list_objects", args)
            for o in payload.get("objects", []):
                key = str(o["key"])
                if not key.lower().endswith(".pdf"):
                    continue
                etag = str(o.get("etag", "")).strip('"') or None
                yield SourceDescriptor(
                    uri=f"s3://{bucket}/{key}", kind=SourceKind.S3, name=key.rsplit("/", 1)[-1], size=o.get("size"),
                    modified_epoch=epoch_seconds(o["last_modified"]) if o.get("last_modified") else 0,
                    external_id=key, etag=etag, md5=etag if etag and "-" not in etag else None)
            token = payload.get("next_token")
            if not token:
                return

    async def fetch(self, desc: SourceDescriptor) -> bytes:
        bucket, key = parse_s3_uri(desc.uri)
        spool = await fetch_binary(self.router, "s3_get_object_stream", {"bucket": bucket, "key": key}, expected_size=desc.size)
        try:
            data = spool.read()
        finally:
            spool.close()
        if desc.md5 and hashlib.md5(data).hexdigest() != desc.md5.lower():  # noqa: S324 - integrity check, not security
            raise ToolInvocationError("s3_get_object_stream", f"ETag/MD5 mismatch for {key}")
        return data

    async def push_pair(self, target_uri: str, doc_id: str, md: bytes, js: bytes) -> SinkResult:
        bucket, prefix = parse_s3_uri(target_uri)
        prefix = prefix.strip("/")
        keys: list[str] = []
        for name, data, ctype in ((f"{doc_id}.json", js, "application/json"), (f"{doc_id}.md", md, "text/markdown")):
            key = f"{prefix}/{name}" if prefix else name
            res = await self.router.dispatch("s3_put_matched_pair", {
                "operation": "put", "bucket": bucket,
                "files": [{"key": key, "content_b64": base64.b64encode(data).decode(), "content_type": ctype}]})
            if not res.ok:
                if keys:
                    await self.router.dispatch("s3_put_matched_pair", {"operation": "delete", "bucket": bucket, "keys": keys})
                return SinkResult(sink=target_uri, doc_id=doc_id, ok=False, detail=res.error or "put failed", rolled_back=bool(keys))
            keys.append(key)
        return SinkResult(sink=target_uri, doc_id=doc_id, ok=True, detail="pair stored")
