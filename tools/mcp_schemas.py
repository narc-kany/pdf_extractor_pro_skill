"""Pydantic v2 data contracts for pdf_extractor_pro_skill (JSON Schema Draft 2020-12).

``DocumentArtifact`` is the strict schema every ``{doc_id}.json`` must satisfy.
The remaining models are the MCP tool I/O envelopes used by the router, connectors,
the bulk executor and the MCP server surface.
"""
from __future__ import annotations

from enum import Enum, IntEnum
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

JSON_SCHEMA_DIALECT: Final = "https://json-schema.org/draft/2020-12/schema"
SCHEMA_VERSION: Final = "1.0"
PIPELINE_VERSION: Final = "2.1.0-enterprise"

UUIDStr = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")]
Sha256Str = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Prob = Annotated[float, Field(ge=0.0, le=1.0)]
NonNeg = Annotated[int, Field(ge=0)]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class SourceKind(str, Enum):
    LOCAL = "local"
    SHAREPOINT = "sharepoint"
    GDRIVE = "gdrive"
    S3 = "s3"


class EntityType(str, Enum):
    PERSON = "PERSON"
    ORG = "ORG"
    JURISDICTION = "JURISDICTION"
    METRIC = "METRIC"
    CLAUSE = "CLAUSE"
    TECH_STACK = "TECH_STACK"


class EpistemicTier(IntEnum):
    GROUND_TRUTH = 1
    STRUCTURAL_MATRIX = 2
    VISION_CONSENSUS = 3
    CONTEXTUAL_INFERENCE = 4


class AnomalyKind(str, Enum):
    INVISIBLE_TEXT = "invisible_text"
    WHITE_TEXT = "white_text"
    OFFPAGE_TEXT = "offpage_text"
    TINY_TEXT = "tiny_text"
    PROMPT_INJECTION = "prompt_injection"
    JS_ACTION = "js_action"
    LAUNCH_ACTION = "launch_action"
    EMBEDDED_FILE = "embedded_file"
    BROKEN_CMAP = "broken_cmap"
    LOW_OCR_CONFIDENCE = "low_ocr_confidence"
    OCR_UNAVAILABLE = "ocr_unavailable"
    LAYOUT_CYCLE = "layout_cycle"
    TABLE_GRID_OPEN = "table_grid_open"
    LOSSY_PAGE = "lossy_page"


class JobStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETE = "COMPLETE"
    QUARANTINED = "QUARANTINED"
    FAILED = "FAILED"


class FailurePolicy(str, Enum):
    HARD_ABORT = "hard_abort"
    DEGRADE_WITH_FALLBACK = "degrade_with_fallback"
    SKIP_DOCUMENT = "skip_document"


class BBox(_Frozen):
    x0: float
    y0: float
    x1: float
    y1: float

    @model_validator(mode="after")
    def _ordered(self) -> "BBox":
        if self.x1 < self.x0 or self.y1 < self.y0:
            raise ValueError("bbox must satisfy x0<=x1 and y0<=y1")
        return self


class Provenance(_Frozen):
    source_kind: SourceKind
    source_uri: str
    original_filename: str
    external_file_id: str | None = None
    etag: str | None = None
    md5: str | None = None
    author: str | None = None
    sensitivity_label: str | None = None
    site_url: str | None = None
    acl: list[dict[str, str]] = Field(default_factory=list)
    ingested_at: Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")]
    source_sha256: Sha256Str
    source_bytes: NonNeg
    source_modified_epoch: NonNeg
    page_count: NonNeg
    pipeline_version: str = PIPELINE_VERSION


class CompanionMarkdown(_Frozen):
    filename: str
    bytes: NonNeg
    sha256: Sha256Str
    scope: Literal["body_excluding_frontmatter"] = "body_excluding_frontmatter"


class QualityMetrics(_Frozen):
    token_conservation_ratio: Prob
    token_conservation_ci_low: Prob
    per_page_token_conservation: dict[str, Prob] = Field(default_factory=dict)
    kl_divergence_unigram: Annotated[float, Field(ge=0.0)]
    kl_divergence_bigram: Annotated[float, Field(ge=0.0)]
    js_divergence: Annotated[float, Field(ge=0.0)]
    layout_dag_acyclic_verified: bool
    removed_cycle_edges: NonNeg = 0
    table_cell_recall: Prob
    table_cell_precision: Prob
    ocr_fallback_pages: list[int] = Field(default_factory=list)
    semantic_silhouette_score: Annotated[float, Field(ge=-1.0, le=1.0)] | None = None
    cmap_health: Prob = 1.0
    gates_passed: bool
    gate_failures: list[str] = Field(default_factory=list)


class HeadingNode(_Frozen):
    title: str
    level: Annotated[int, Field(ge=1, le=6)]
    line_start: Annotated[int, Field(ge=1)]
    line_end: Annotated[int, Field(ge=1)]
    byte_offset: NonNeg
    children: list["HeadingNode"] = Field(default_factory=list)


class PageLineRange(_Frozen):
    page: Annotated[int, Field(ge=1)]
    line_start: Annotated[int, Field(ge=1)]
    line_end: Annotated[int, Field(ge=1)]


class TableRef(_Frozen):
    table_id: str
    page: Annotated[int, Field(ge=1)]
    rows: NonNeg
    cols: NonNeg
    line_start: Annotated[int, Field(ge=1)]
    line_end: Annotated[int, Field(ge=1)]
    render_mode: Literal["gfm", "html"]
    strategy: Literal["line_grid", "text_alignment", "ocr"]
    bbox: BBox
    cell_recall: Prob


class EquationRef(_Frozen):
    equation_id: str
    page: Annotated[int, Field(ge=1)]
    latex: str
    bbox: BBox
    line_start: Annotated[int, Field(ge=1)]
    line_end: Annotated[int, Field(ge=1)]


class DocumentTopology(_Frozen):
    headings: list[HeadingNode] = Field(default_factory=list)
    page_line_map: list[PageLineRange] = Field(default_factory=list)
    tables: list[TableRef] = Field(default_factory=list)
    equations: list[EquationRef] = Field(default_factory=list)


class Entity(_Frozen):
    entity_id: UUIDStr
    type: EntityType
    canonical_name: str
    surface_forms: list[str]
    frequency: Annotated[int, Field(ge=1)]
    line_refs: list[Annotated[int, Field(ge=1)]]


class Relation(_Frozen):
    subject_id: UUIDStr
    predicate: str
    object_id: UUIDStr
    confidence: Prob
    source_lines: list[Annotated[int, Field(ge=1)]]


class ChunkRef(_Frozen):
    chunk_id: UUIDStr
    index: NonNeg
    start_line: Annotated[int, Field(ge=1)]
    end_line: Annotated[int, Field(ge=1)]
    token_count: NonNeg
    heading_path: list[str]
    contains_table: bool
    contains_equation: bool
    oversize_atomic: bool = False
    vector_meta: dict[str, Any] = Field(default_factory=dict)


class KnowledgeGraphPayload(_Frozen):
    entities: list[Entity] = Field(default_factory=list)
    relations: list[Relation] = Field(default_factory=list)
    chunk_manifest: list[ChunkRef] = Field(default_factory=list)


class EpistemicEvent(_Frozen):
    tier: EpistemicTier
    page: Annotated[int, Field(ge=0)]
    bbox: BBox | None = None
    reason: str
    confidence: Prob | None = None
    anomaly_kind: AnomalyKind | None = None
    text_excerpt: Annotated[str, Field(max_length=200)] | None = None


class PIIFinding(_Frozen):
    pii_type: str
    line: Annotated[int, Field(ge=1)]
    sha256_prefix: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{12}$")]


class DocumentArtifact(_Frozen):
    """The ``{doc_id}.json`` contract."""

    schema_version: Literal["1.0"] = "1.0"
    document_id: UUIDStr
    markdown_companion_uri: str
    markdown_sha256: Sha256Str
    companion_markdown_file: CompanionMarkdown
    provenance: Provenance
    mathematical_quality_metrics: QualityMetrics
    document_topology: DocumentTopology
    knowledge_graph_payload: KnowledgeGraphPayload
    epistemic_audit_log: list[EpistemicEvent] = Field(default_factory=list)
    epistemic_uncertainties: list[EpistemicEvent] = Field(default_factory=list)
    pii_findings: list[PIIFinding] = Field(default_factory=list)

    @model_validator(mode="after")
    def _bijection(self) -> "DocumentArtifact":
        expected = f"{self.document_id}.md"
        if self.markdown_companion_uri != expected:
            raise ValueError("markdown_companion_uri must equal {document_id}.md")
        if self.companion_markdown_file.filename != expected:
            raise ValueError("companion_markdown_file.filename must equal {document_id}.md")
        if self.companion_markdown_file.sha256 != self.markdown_sha256:
            raise ValueError("markdown_sha256 must equal companion_markdown_file.sha256")
        return self

    @field_validator("epistemic_uncertainties")
    @classmethod
    def _tier4_only(cls, v: list[EpistemicEvent]) -> list[EpistemicEvent]:
        for ev in v:
            if ev.tier != EpistemicTier.CONTEXTUAL_INFERENCE:
                raise ValueError("epistemic_uncertainties may only contain Tier-4 events")
        return v


HeadingNode.model_rebuild()


def json_schema() -> dict[str, Any]:
    """Draft 2020-12 JSON Schema of ``DocumentArtifact``."""
    schema = DocumentArtifact.model_json_schema()
    return {"$schema": JSON_SCHEMA_DIALECT, **schema}


def validate_artifact(obj: dict[str, Any]) -> DocumentArtifact:
    return DocumentArtifact.model_validate(obj)


# ------------------------------------------------------------------ MCP envelopes
class SourceDescriptor(_Frozen):
    """One remote or local PDF discovered by a connector."""

    uri: str
    kind: SourceKind
    name: str
    size: NonNeg | None = None
    modified_epoch: NonNeg = 0
    external_id: str | None = None
    etag: str | None = None
    md5: str | None = None
    author: str | None = None
    sensitivity_label: str | None = None
    site_url: str | None = None
    acl: list[dict[str, str]] = Field(default_factory=list)

    @property
    def version_token(self) -> str:
        return self.etag or self.md5 or f"{self.modified_epoch}:{self.size}"


class SinkTarget(_Frozen):
    uri: str
    kind: Literal["local", "sharepoint", "gdrive", "s3", "qdrant", "neo4j"]


class ExtractionRequest(_Frozen):
    sources: list[str] = Field(min_length=1)
    out_dir: str
    sinks: list[str] = Field(default_factory=list)
    workers: Annotated[int, Field(ge=1, le=16)] = 4
    ocr: Literal["none", "tesseract", "claude", "auto"] = "auto"
    redact_pii: bool = False
    strict: bool = False
    resume: bool = True
    eta_min: Prob = 0.998
    kl_max: Annotated[float, Field(gt=0.0)] = 1e-4


class FallbackEnvelope(_Frozen):
    """Typed degradation marker returned instead of raising when a breaker is open."""

    is_fallback: Literal[True] = True
    tool: str
    reason: str
    breaker_state: str
    retry_after_s: float | None = None
    degraded: bool = True


class ToolResult(_Frozen):
    tool: str
    ok: bool
    payload: dict[str, Any] = Field(default_factory=dict)
    latency_ms: Annotated[float, Field(ge=0.0)] = 0.0
    attempts: Annotated[int, Field(ge=0)] = 1
    from_fallback: bool = False
    error: str | None = None


class SinkResult(_Frozen):
    sink: str
    doc_id: UUIDStr
    ok: bool
    detail: str = ""
    rolled_back: bool = False


class DocumentOutcome(_Frozen):
    doc_id: UUIDStr | None
    source_uri: str
    status: JobStatus
    md_path: str | None = None
    json_path: str | None = None
    md_sha256: Sha256Str | None = None
    json_sha256: Sha256Str | None = None
    gate_failures: list[str] = Field(default_factory=list)
    skipped_resume: bool = False
    error: str | None = None


class BatchManifest(_Frozen):
    created_at: str
    total: NonNeg
    complete: NonNeg
    quarantined: NonNeg
    failed: NonNeg
    merkle_root: Sha256Str
    leaves: list[dict[str, str]]
