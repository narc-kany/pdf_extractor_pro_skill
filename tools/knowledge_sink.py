"""Knowledge sinks via ``mcp-knowledge-sink``: Qdrant chunk upsert + Neo4j document-graph MERGE.

* Qdrant: point ids are the deterministic chunk UUIDv5 (``doc_id`` + index), so re-runs overwrite
  rather than duplicate (idempotent). Embedding is delegated to the sink (the per-document TF-IDF
  vectors used for silhouette validation are NOT comparable across documents and are not uploaded).
* Neo4j: a constant, fully parameterised Cypher template ``MERGE``s Document, Entity and relation
  nodes on canonical IDs; no values are ever interpolated into the query text.
"""
from __future__ import annotations

from typing import Any, Final

from tools.mcp_router import MCPClientRouter
from tools.mcp_schemas import DocumentArtifact, SinkResult

__all__ = ["KnowledgeSink", "NEO4J_MERGE_CYPHER", "chunk_texts"]

NEO4J_MERGE_CYPHER: Final = (
    "MERGE (d:Document {document_id: $document.document_id}) "
    "SET d.source_uri = $document.source_uri, d.markdown_sha256 = $document.markdown_sha256, "
    "d.eta = $document.eta, d.ingested_at = $document.ingested_at "
    "WITH d UNWIND $entities AS e "
    "MERGE (n:Entity {entity_id: e.entity_id}) "
    "SET n.type = e.type, n.canonical_name = e.canonical_name "
    "MERGE (d)-[m:MENTIONS]->(n) SET m.frequency = e.frequency, m.lines = e.line_refs "
    "WITH d UNWIND $relations AS r "
    "MATCH (s:Entity {entity_id: r.subject_id}), (o:Entity {entity_id: r.object_id}) "
    "MERGE (s)-[x:RELATED {predicate: r.predicate, document_id: $document.document_id}]->(o) "
    "SET x.confidence = r.confidence, x.lines = r.source_lines"
)


def chunk_texts(md_text: str, art: DocumentArtifact) -> list[dict[str, Any]]:
    """Slice chunk texts from the full Markdown file using the manifest's line pointers."""
    lines = md_text.split("\n")
    out: list[dict[str, Any]] = []
    for c in art.knowledge_graph_payload.chunk_manifest:
        text = "\n".join(lines[c.start_line - 1: c.end_line])
        out.append({"id": c.chunk_id, "text": text, "metadata": {
            "document_id": art.document_id, "chunk_index": c.index, "start_line": c.start_line, "end_line": c.end_line,
            "heading_path": c.heading_path, "contains_table": c.contains_table, "contains_equation": c.contains_equation,
            "token_count": c.token_count}})
    return out


class KnowledgeSink:
    def __init__(self, router: MCPClientRouter, *, collection: str) -> None:
        self.router = router
        self.collection = collection

    async def upsert(self, md_text: str, art: DocumentArtifact) -> list[SinkResult]:
        results: list[SinkResult] = []
        points = chunk_texts(md_text, art)
        q = await self.router.dispatch("qdrant_upsert_chunks", {"collection": self.collection, "points": points})
        results.append(SinkResult(sink="qdrant", doc_id=art.document_id, ok=q.ok, detail=q.error or f"{len(points)} chunks upserted"))
        kg = art.knowledge_graph_payload
        params = {
            "document": {"document_id": art.document_id, "source_uri": art.provenance.source_uri, "markdown_sha256": art.markdown_sha256,
                         "eta": art.mathematical_quality_metrics.token_conservation_ratio, "ingested_at": art.provenance.ingested_at},
            "entities": [e.model_dump(mode="json") for e in kg.entities],
            "relations": [r.model_dump(mode="json") for r in kg.relations]}
        n = await self.router.dispatch("neo4j_merge_document_graph", {"cypher": NEO4J_MERGE_CYPHER, "params": params})
        results.append(SinkResult(sink="neo4j", doc_id=art.document_id, ok=n.ok,
                                  detail=n.error or f"{len(kg.entities)} entities, {len(kg.relations)} relations merged"))
        return results
