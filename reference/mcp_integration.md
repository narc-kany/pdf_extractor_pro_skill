# MCP integration contract

Protocol revision `2025-11-25`. All endpoints and credentials are read from the environment - nothing is hardcoded. `skill.json` stores
the *names* of the variables (`endpoint_env`, `token_env`, `env_passthrough`).

## Environment variables
| Variable | Used by | Purpose |
|---|---|---|
| `MCP_SHAREPOINT_URI` | mcp-sharepoint-enterprise | streamable-HTTP endpoint of the SharePoint MCP server |
| `MCP_SHAREPOINT_TOKEN` | same (fallback) | bearer token when `EntraTokenProvider` is not configured |
| `MS_TENANT_ID`, `MS_CLIENT_ID`, `MS_CLIENT_SECRET`, `MS_REFRESH_TOKEN`, `MS_AUTHORITY_HOST` | `EntraTokenProvider` | delegated refresh-token flow (`MS_REFRESH_TOKEN`) or client credentials (`MS_CLIENT_SECRET`); `MS_AUTHORITY_HOST` is the login authority base URL |
| `GOOGLE_APPLICATION_CREDENTIALS` | mcp-google-drive (child process) | service-account key path consumed by the Drive MCP server |
| `AWS_PROFILE`, `AWS_REGION`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` | mcp-s3-datalake (child process) | standard AWS credential chain |
| `MCP_KNOWLEDGE_URI`, `MCP_KNOWLEDGE_TOKEN` | mcp-knowledge-sink | Qdrant / Neo4j sink endpoint and bearer token |
| `ANTHROPIC_API_KEY`, `PDFX_VISION_MODEL` | `ClaudeVisionBackend` | optional vision OCR (default model `claude-sonnet-5-5`) |
| `TESSERACT_CMD` | `TesseractBackend` | path to the tesseract binary (otherwise `PATH`) |

## Tool contracts (JSON in / JSON out)
Binary tools reply `{"data_b64" | "chunk_b64": str, "eof": bool}` for `offset` / `length` requests (4 MiB chunks).

| Tool | Arguments | Reply |
|---|---|---|
| `sharepoint_list_SiteDrives` | `site_url, library, folder_path, mime_type?, page_token?, list_only?` | `drive_id, items[{id,name,size,eTag,lastModifiedDateTime,createdBy,sensitivityLabel,siteUrl}], next_page_token \| @odata.nextLink` |
| `sharepoint_stream_binary` | `drive_id, item_id, offset, length` | chunk |
| `sharepoint_push_artifacts` | `operation: upload \| delete, drive_id, folder_path, files[{name,content_b64,content_type}] \| names[]` | `{uploaded}` / `{deleted}` |
| `gdrive_search_query` | `query, page_size, page_token?` | `files[{id,name,size,md5Checksum,modifiedTime,owners,permissions}], next_page_token?` |
| `gdrive_export_stream` | `file_id, offset, length` | chunk |
| `gdrive_upload_pair` | `operation: upload \| delete, folder_id, files[] \| file_ids[]` | `{file_ids}` |
| `s3_list_objects` | `bucket, prefix, continuation_token?` | `objects[{key,size,etag,last_modified}], next_token?` |
| `s3_get_object_stream` | `bucket, key, offset, length` | chunk |
| `s3_put_matched_pair` | `operation: put \| delete, bucket, files[{key,content_b64,content_type}] \| keys[]` | `{}` |
| `qdrant_upsert_chunks` | `collection, points[{id (chunk UUIDv5), text, metadata}]` | `{}` (embedding is done by the sink) |
| `neo4j_merge_document_graph` | `cypher` (constant parameterised MERGE template), `params{document, entities, relations}` | `{}` |

## Resilience semantics
Per server: token bucket (`rate_limit`), adaptive limiter (`concurrency`, <= 16), EWMA circuit breaker (`failure_rate_threshold = 0.05`). HTTP 429 and
5xx count as breaker failures and are retried with `Retry-After` / decorrelated jitter; other 4xx are permanent (`ToolResult.ok = False`). An open
circuit returns a `FallbackEnvelope` (or raises `HardAbortError` for HARD_ABORT tools) without touching the server.

## Sink atomicity
`push_pair` uploads `{doc_id}.json` first, then `{doc_id}.md`; if the second upload fails the first is deleted (`rolled_back = True`). Qdrant point ids are
the deterministic chunk UUIDs, so re-runs overwrite instead of duplicating; Neo4j uses `MERGE` on canonical entity ids.
