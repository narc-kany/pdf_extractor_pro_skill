# pdf_extractor_pro_skill

[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/) [![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Mathematically verified, **lossless PDF -> Markdown + analytical JSON** with Model Context Protocol (MCP) federation across SharePoint Online,
Google Drive, AWS S3, Qdrant and Neo4j. Owner: Sivanesh S - `dodi / narc-kany`.

Every PDF becomes a pair `{doc_id}.md` + `{doc_id}.json`, where `doc_id = UUIDv5(NAMESPACE_OID, SHA256(B) || Normalize(U) || tau)` and the two files
are cross-linked by filename and SHA-256 hashes. Quality is *measured*, not asserted: token conservation `eta >= 0.998`, unigram / bigram
`D_KL < 1e-4`, strict-DAG reading order, table cell recall, Tier-4 audit trail for anything uncertain.

## Quick start
```bash
pip install -r requirements.txt
python tools/cli.py extract ./pdfs --out ./pdfx_out --workers 8
python tools/cli.py verify  ./pdfx_out
python tools/cli.py schema > document-artifact.schema.json
python -m pytest tests evals/red_team_modes.py -v
python evals/judges.py --offline --red-team          # writes evals/report.md; exit 0 / 1 functional / 2 security
```
Remote sources / sinks (`s3://`, `sharepoint://`, `gdrive://`, `--sink knowledge`) need the environment variables in
[`reference/mcp_integration.md`](reference/mcp_integration.md). OCR fallback: install Tesseract (`TESSERACT_CMD`) or set `ANTHROPIC_API_KEY`.

## Layout
| Path | Role |
|---|---|
| `features/` | layout DAG, tables / equations, OCR + epistemic tiers, entities / graph, chunking, PII, security, Markdown emitter, quality metrics, per-document pipeline |
| `scripts/` | DAG compiler, EWMA circuit breaker, Little's-Law concurrency control, SQLite checkpoint ledger, telemetry, integrity (doc_id, hashes, Merkle) |
| `tools/` | MCP router + connectors (SharePoint, Drive, S3, knowledge sink), schemas, bulk executor, CLI, MCP server |
| `evals/` | judges, red-team scenarios, synthetic PDF factory, test vectors, rubric, generated report, benchmark |
| `reference/` | guidelines, math foundations, MCP contracts, prompts |

See [`Skill.md`](Skill.md) for the full specification, math and documented deviations.
