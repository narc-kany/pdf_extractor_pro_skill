# Schema extraction - `{doc_id}.json`

The analytical JSON is produced deterministically by `features/document_extractor.py` and validated against `tools/mcp_schemas.DocumentArtifact`
(JSON Schema Draft 2020-12; export with `python tools/cli.py schema`). When a model is asked to *inspect or repair* a document artifact it must keep
these invariants:

* `document_id` is a UUIDv5 and equals the stem of `markdown_companion_uri` (`{document_id}.md`).
* `markdown_sha256 == companion_markdown_file.sha256` = SHA-256 of the Markdown body (frontmatter excluded); `companion_markdown_file.bytes` is the body size.
* Line numbers in `document_topology`, `knowledge_graph_payload` and `chunk_manifest` are 1-based lines of the *whole* `.md` file (frontmatter is 4 lines).
* `epistemic_uncertainties[]` contains Tier-4 events only; every low-confidence OCR region and every hidden-text finding carries a bbox.
* `chunk_manifest[]` boundaries never fall inside a table or an equation.
* Entities carry canonical UUIDv5 ids (`TYPE:normalised name`); relations are subject-predicate-object triples with confidence in [0, 1] and source lines.

Never edit a field by hand without regenerating both files: the JSON hash is recorded in the Markdown frontmatter.
