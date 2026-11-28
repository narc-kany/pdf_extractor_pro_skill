"""The per-document extraction pipeline (CPU-bound; safe to run in a worker process).

    open -> security scan -> per page [text layer | OCR] -> tables / equations -> headers/footers
         -> reading-order DAG (Rule 3) -> Markdown emit -> verify (eta, D_KL, tables, DAG)
         -> OCR fallback for failing pages (Rule 2) -> entities / chunks -> {doc_id}.md + {doc_id}.json

Rule 2: pages whose per-page eta < ``eta_min`` are re-extracted through the OCR fallback engine; the
better of the two candidates is kept and regions that stay unresolved are logged to
``epistemic_uncertainties[]`` (Tier 4) - never silently guessed into the Markdown.
"""
from __future__ import annotations

import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Final

import pymupdf

from features.entity_graph_builder import build_graph
from features.layout_topology import (
    Block, LayoutConfig, PageLayout, classify_running_blocks, extract_blocks, order_page, reading_frame_deg,
)
from features.markdown_emitter import EmittedMarkdown, emit_markdown
from features.ocr_fallback_engine import (
    EpistemicResolver, OCRBackend, OCRUnavailable, build_backend, cmap_health, ocr_words_to_blocks, page_needs_ocr, render_page_png,
)
from features.pii_redactor import redact_text
from features.quality_metrics import GateConfig, Quality, compute_quality, evaluate_gates
from features.security_sanitizer import scan_document_actions, scan_page, visible_injection_events
from features.semantic_chunker import chunk_document
from features.table_reconstructor import (
    TableResult, detect_line_grids, detect_text_tables, fill_cell_text, is_equation_block, table_recall, to_latex,
)
from features.text_normalizer import strip_markdown
from scripts.integrity import FRONTMATTER_LINES, json_companion_sha256, render_frontmatter, sha256_bytes
from tools.mcp_schemas import (
    AnomalyKind, BBox, CompanionMarkdown, DocumentArtifact, DocumentTopology, EpistemicEvent, EpistemicTier, EquationRef, HeadingNode,
    KnowledgeGraphPayload, PageLineRange, PIIFinding, Provenance, QualityMetrics, SourceDescriptor, TableRef,
)

__all__ = ["ExtractionConfig", "ExtractionOutput", "ExtractionError", "extract_document"]

_CONTENT_KINDS: Final = ("paragraph", "heading", "footnote", "table", "header", "footer")


class ExtractionError(Exception):
    """The PDF cannot be processed (corrupt, encrypted, empty)."""


@dataclass(frozen=True)
class ExtractionConfig:
    eta_min: float = 0.998
    kl_max: float = 1e-4
    table_recall_min: float = 0.95
    ocr_mode: str = "none"
    ocr_backend: Any = None
    redact_pii: bool = False
    max_chunk_tokens: int = 400
    layout: LayoutConfig = LayoutConfig(dedup_iou=1.01)
    ground_truth_pages: tuple[str, ...] | None = None
    ingested_at: str | None = None
    ocr_dpi: int = 300
    allow_text_tables: bool = True
    max_pages: int = 5000


@dataclass
class ExtractionOutput:
    doc_id: str
    md_text: str
    md_body: str
    json_obj: dict[str, Any]
    md_sha256: str
    json_sha256: str
    gate_failures: list[str]
    quality: Quality
    artifact: DocumentArtifact
    page_count: int
    page_latency_ms: list[float] = field(default_factory=list)


@dataclass
class _PageBuild:
    page_no: int
    width: float
    height: float
    blocks: list[Block]
    tables: dict[int, TableResult]
    events: list[EpistemicEvent]
    ref_text: str
    ocr_used: bool
    cmap: float
    skew: float
    next_id: int
    latency_ms: float = 0.0
    frame_deg: int = 0


def _center_in(w: tuple[float, ...], rects: list[pymupdf.Rect]) -> bool:
    cx, cy = (w[0] + w[2]) / 2, (w[1] + w[3]) / 2
    return any(r.x0 <= cx <= r.x1 and r.y0 <= cy <= r.y1 for r in rects)


def _page_event(page_no: int, w: float, h: float, tier: EpistemicTier, reason: str, kind: AnomalyKind | None, conf: float | None) -> EpistemicEvent:
    return EpistemicEvent(tier=tier, page=page_no, bbox=BBox(x0=0.0, y0=0.0, x1=w, y1=h), reason=reason, confidence=conf, anomaly_kind=kind)


def _skew(blocks: list[Block], rotation: int) -> float:
    angles = [l.angle_deg for b in blocks for l in b.lines]
    if not angles:
        return 0.0
    a = statistics.median(angles) + rotation
    return ((a + 45.0) % 90.0) - 45.0


def _build_page(doc: pymupdf.Document, idx: int, cfg: ExtractionConfig, backend: OCRBackend | None, resolver: EpistemicResolver,
                force_ocr: bool, start_id: int) -> _PageBuild:
    t0 = time.perf_counter()
    page = doc[idx]
    n = idx + 1
    w, h = page.rect.width, page.rect.height
    sec = scan_page(page, n)
    hidden = sec.hidden_keys
    words = [(x[0], x[1], x[2], x[3], x[4]) for x in page.get_text("words")
             if not _center_in(x, sec.hidden_rects)]
    ref_text = " ".join(x[4] for x in words)
    events = list(sec.events)
    events += visible_injection_events(ref_text, n)
    need, why = page_needs_ocr(ref_text, bool(page.get_images()))
    health = cmap_health(ref_text)
    use_ocr = need or force_ocr
    ocr_page = None
    if use_ocr and backend is not None:
        try:
            ocr_page = backend.recognize(render_page_png(page, cfg.ocr_dpi), n, (w, h), cfg.ocr_dpi)
        except OCRUnavailable as exc:
            events.append(_page_event(n, w, h, EpistemicTier.CONTEXTUAL_INFERENCE, f"OCR unavailable: {exc}", AnomalyKind.OCR_UNAVAILABLE, 0.0))
    elif need:
        kind = AnomalyKind.BROKEN_CMAP if health < 0.99 and ref_text.strip() else AnomalyKind.OCR_UNAVAILABLE
        events.append(_page_event(n, w, h, EpistemicTier.CONTEXTUAL_INFERENCE, f"{why}; no OCR backend configured", kind, health))
    if need and ocr_page is None and health < 0.99 and ref_text.strip():
        events.append(_page_event(n, w, h, EpistemicTier.CONTEXTUAL_INFERENCE, f"{why}", AnomalyKind.BROKEN_CMAP, health))
    tables: dict[int, TableResult] = {}
    if ocr_page is not None:
        res = resolver.resolve(n, ocr_page)
        events += res.events
        blocks = ocr_words_to_blocks(res.accepted, n, start_id)
        if need:
            ref_text = " ".join(x.text for x in res.accepted)
        mean_conf = sum(x.mean_conf for x in res.accepted) / len(res.accepted) if res.accepted else 0.0
        events.append(_page_event(n, w, h, EpistemicTier.VISION_CONSENSUS,
                                  f"page recovered through OCR backend {ocr_page.backend} ({why if need else 'low per-page eta'})",
                                  AnomalyKind.BROKEN_CMAP if health < 0.99 else None, mean_conf))
    else:
        grids = detect_line_grids(page, n)
        tabs = list(grids)
        if cfg.allow_text_tables:
            tabs += detect_text_tables(page, n, [g.bbox for g in grids], hidden)
        fill_cell_text(page, tabs, hidden)
        tabs = [t for t in tabs if len(t.cells) >= 2 and any(c.text for c in t.cells)]
        excluded = [pymupdf.Rect(t.bbox) + (-3, -3, 3, 3) for t in tabs]
        blocks = extract_blocks(page, n, hidden, excluded, start_id=start_id)
        nid = max([b.id for b in blocks], default=start_id - 1) + 1
        for t in tabs:
            r = pymupdf.Rect(t.bbox) * page.rotation_matrix
            r.normalize()
            t.recall, t.precision = table_recall(t, words)
            t.block_id = nid
            blocks.append(Block(nid, n, "table", (r.x0, r.y0, r.x1, r.y1), tier=2, payload=t))
            tables[nid] = t
            if not t.closed:
                events.append(EpistemicEvent(tier=EpistemicTier.STRUCTURAL_MATRIX, page=n, bbox=BBox(x0=r.x0, y0=r.y0, x1=r.x1, y1=r.y1),
                                             reason="table outer grid not closed", confidence=0.5, anomaly_kind=AnomalyKind.TABLE_GRID_OPEN))
            nid += 1
        for b in blocks:
            if b.kind == "text" and is_equation_block(b):
                b.kind, b.payload, b.tier = "equation", to_latex(b), 2
    texts = [b for b in blocks if b.kind == "text"]
    if len(texts) >= 4:
        med = statistics.median(b.font_size for b in texts if b.font_size > 0) if any(b.font_size > 0 for b in texts) else 0.0
        for b in texts:
            if med and 0 < b.font_size < 0.85 * med and b.bbox[1] > 0.65 * h:
                b.kind = "footnote"
    nxt = max([b.id for b in blocks], default=start_id - 1) + 1
    return _PageBuild(n, w, h, blocks, tables, events, ref_text, ocr_page is not None, health, _skew(blocks, page.rotation), nxt,
                      (time.perf_counter() - t0) * 1000.0, reading_frame_deg(blocks, page.rotation))


def _page_md(layout: PageLayout, tables: dict[int, TableResult]) -> str:
    return emit_markdown([layout], tables).body


def _slice_pages(emitted: EmittedMarkdown) -> list[str]:
    lines = emitted.lines()
    out: list[str] = []
    for pr in emitted.pages:
        out.append("\n".join(lines[pr.line_start - FRONTMATTER_LINES - 1: pr.line_end - FRONTMATTER_LINES]))
    return out


def _heading_tree(emitted: EmittedMarkdown) -> list[HeadingNode]:
    hs = emitted.headings
    if not hs:
        return []
    last_line = FRONTMATTER_LINES + len(emitted.lines())
    flat: list[tuple[int, HeadingNode, int]] = []
    ends: list[int] = []
    for i, h in enumerate(hs):
        end = last_line
        for nxt in hs[i + 1:]:
            if nxt.level <= h.level:
                end = nxt.line_start - 1
                break
        ends.append(max(end, h.line_end))
    roots: list[dict[str, Any]] = []
    stack: list[dict[str, Any]] = []
    for h, end in zip(hs, ends):
        node: dict[str, Any] = {"title": h.title, "level": h.level,
                                "line_start": h.line_start, "line_end": end, "byte_offset": h.byte_offset, "children": []}
        while stack and stack[-1]["level"] >= h.level:
            stack.pop()
        (stack[-1]["children"] if stack else roots).append(node)
        stack.append(node)
    return [HeadingNode.model_validate(r) for r in roots]


def extract_document(pdf_bytes: bytes, source: SourceDescriptor, doc_id: str, source_sha256: str,
                     cfg: ExtractionConfig | None = None) -> ExtractionOutput:
    cfg = cfg or ExtractionConfig()
    try:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:  # noqa: BLE001 - corrupt input of any kind
        raise ExtractionError(f"cannot open PDF: {exc}") from exc
    if doc.needs_pass:
        raise ExtractionError("PDF is encrypted")
    if doc.page_count == 0:
        raise ExtractionError("PDF has no pages")
    if doc.page_count > cfg.max_pages:
        raise ExtractionError(f"PDF has {doc.page_count} pages (max {cfg.max_pages})")
    backend: OCRBackend | None = cfg.ocr_backend if cfg.ocr_backend is not None else build_backend(cfg.ocr_mode)
    if backend is not None and not backend.available():
        backend = None
    resolver = EpistemicResolver()
    doc_events: list[EpistemicEvent] = scan_document_actions(doc)

    builds: list[_PageBuild] = []
    nid = 0
    for i in range(doc.page_count):
        pb = _build_page(doc, i, cfg, backend, resolver, False, nid)
        nid = pb.next_id
        builds.append(pb)
    classify_running_blocks([b.blocks for b in builds], [b.height for b in builds], cfg.layout)
    layouts = [order_page(b.blocks, b.width, b.height, b.page_no, cfg.layout, skew_deg=b.skew, frame_deg=b.frame_deg) for b in builds]

    # ---- Rule 2: per-page eta gate -> OCR fallback for failing pages
    gt = cfg.ground_truth_pages
    for i, (pb, lay) in enumerate(zip(builds, layouts)):
        ref = gt[i] if gt else pb.ref_text
        eta0 = compute_quality([redact_text(ref)[0] if cfg.redact_pii else ref], [_page_md(lay, pb.tables)], ordered=bool(gt)).eta
        if eta0 >= cfg.eta_min:
            continue
        best_eta = eta0
        if backend is not None and not pb.ocr_used:
            alt = _build_page(doc, i, cfg, backend, resolver, True, nid)
            nid = alt.next_id
            alt_lay = order_page(alt.blocks, alt.width, alt.height, alt.page_no, cfg.layout, skew_deg=alt.skew, frame_deg=alt.frame_deg)
            alt_ref = gt[i] if gt else pb.ref_text
            eta1 = compute_quality([redact_text(alt_ref)[0] if cfg.redact_pii else alt_ref], [_page_md(alt_lay, alt.tables)], ordered=bool(gt)).eta
            if eta1 > eta0:
                alt.ref_text = pb.ref_text
                builds[i], layouts[i], best_eta = alt, alt_lay, eta1
        if best_eta < cfg.eta_min:
            cur = builds[i]
            cur.events.append(_page_event(cur.page_no, cur.width, cur.height, EpistemicTier.CONTEXTUAL_INFERENCE,
                                          f"unresolved loss on page: per-page eta={best_eta:.4f} < {cfg.eta_min}", AnomalyKind.LOSSY_PAGE, best_eta))

    # ---- PII redaction at block level (offsets stay exact because we redact before emitting)
    pii_by_block: dict[int, list[Any]] = {}
    if cfg.redact_pii:
        for pb in builds:
            for b in pb.blocks:
                if b.kind in ("text", "header", "footer", "footnote") and b.text.strip():
                    red, fnd = redact_text(b.text)
                    if fnd:
                        b.text_override = red
                        pii_by_block.setdefault(b.id, []).extend(fnd)
                elif b.kind == "table":
                    t = pb.tables[b.id]
                    for c in t.cells:
                        red, fnd = redact_text(c.text)
                        if fnd:
                            c.text = red
                            pii_by_block.setdefault(b.id, []).extend(fnd)
    all_tables: dict[int, TableResult] = {k: v for pb in builds for k, v in pb.tables.items()}
    emitted = emit_markdown(layouts, all_tables)
    ref_pages = [(gt[i] if gt else pb.ref_text) for i, pb in enumerate(builds)]
    if cfg.redact_pii:
        ref_pages = [redact_text(r)[0] for r in ref_pages]
    quality = compute_quality(ref_pages, _slice_pages(emitted), ordered=bool(gt))

    # ---- knowledge graph + chunks
    lines = emitted.lines()
    content = [(i + 1 + FRONTMATTER_LINES, strip_markdown(t)) for i, t in enumerate(lines)
               if emitted.line_kinds.get(i + 1 + FRONTMATTER_LINES) in _CONTENT_KINDS and t.strip()]
    entities, relations = build_graph(content)
    chunks, silhouette = chunk_document(emitted, doc_id, FRONTMATTER_LINES, max_tokens=cfg.max_chunk_tokens)

    recalls = [ti.table.recall for ti in emitted.tables]
    precs = [ti.table.precision for ti in emitted.tables]
    table_recall_v = statistics.fmean(recalls) if recalls else 1.0
    table_prec_v = statistics.fmean(precs) if precs else 1.0
    acyclic = all(l.acyclic_verified for l in layouts)
    removed = sum(l.removed_edges for l in layouts)
    events = doc_events + [e for pb in builds for e in pb.events]
    for l in layouts:
        if l.removed_edges:
            events.append(EpistemicEvent(tier=EpistemicTier.STRUCTURAL_MATRIX, page=l.page_no, reason=f"{l.removed_edges} reading-order cycle edge(s) removed",
                                         confidence=0.8, anomaly_kind=AnomalyKind.LAYOUT_CYCLE))
    gate_cfg = GateConfig(cfg.eta_min, cfg.kl_max, cfg.table_recall_min)
    failures = evaluate_gates(quality, table_recall=table_recall_v, silhouette=silhouette, acyclic=acyclic, cfg=gate_cfg)
    ocr_pages = [pb.page_no for pb in builds if pb.ocr_used]
    cmaps = [pb.cmap for pb in builds if pb.ref_text.strip() and not pb.ocr_used]

    pii: list[PIIFinding] = []
    for bid, fnd in pii_by_block.items():
        line = emitted.block_lines.get(bid, (1, 1))[0]
        pii += [PIIFinding(pii_type=f.pii_type, line=line, sha256_prefix=f.sha256_prefix) for f in fnd]

    body = emitted.body
    body_bytes = body.encode("utf-8")
    md_sha = sha256_bytes(body_bytes)
    meta = pymupdf.open(stream=pdf_bytes, filetype="pdf").metadata or {}
    ingested = cfg.ingested_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    art = DocumentArtifact(
        document_id=doc_id, markdown_companion_uri=f"{doc_id}.md", markdown_sha256=md_sha,
        companion_markdown_file=CompanionMarkdown(filename=f"{doc_id}.md", bytes=len(body_bytes), sha256=md_sha),
        provenance=Provenance(
            source_kind=source.kind, source_uri=source.uri, original_filename=source.name, external_file_id=source.external_id,
            etag=source.etag, md5=source.md5, author=source.author or (meta.get("author") or None),
            sensitivity_label=source.sensitivity_label, site_url=source.site_url, acl=source.acl, ingested_at=ingested,
            source_sha256=source_sha256, source_bytes=len(pdf_bytes), source_modified_epoch=source.modified_epoch,
            page_count=doc.page_count),
        mathematical_quality_metrics=QualityMetrics(
            token_conservation_ratio=quality.eta, token_conservation_ci_low=quality.eta_ci_low,
            per_page_token_conservation=quality.per_page, kl_divergence_unigram=quality.kl_unigram,
            kl_divergence_bigram=quality.kl_bigram, js_divergence=quality.js, layout_dag_acyclic_verified=acyclic,
            removed_cycle_edges=removed, table_cell_recall=table_recall_v, table_cell_precision=table_prec_v,
            ocr_fallback_pages=ocr_pages, semantic_silhouette_score=silhouette, cmap_health=min(cmaps) if cmaps else 1.0,
            gates_passed=not failures, gate_failures=failures),
        document_topology=DocumentTopology(
            headings=_heading_tree(emitted),
            page_line_map=[PageLineRange(page=p.page, line_start=p.line_start, line_end=max(p.line_end, p.line_start)) for p in emitted.pages],
            tables=[TableRef(table_id=f"tbl-{ti.table.page}-{ti.table.block_id}", page=ti.table.page, rows=ti.table.nrows,
                             cols=ti.table.ncols, line_start=ti.line_start, line_end=ti.line_end,
                             render_mode="html" if ti.render_mode == "html" else "gfm",
                             strategy="line_grid" if ti.table.strategy == "line_grid" else "text_alignment",
                             bbox=BBox(x0=ti.table.bbox[0], y0=ti.table.bbox[1], x1=ti.table.bbox[2], y1=ti.table.bbox[3]),
                             cell_recall=ti.table.recall) for ti in emitted.tables],
            equations=[EquationRef(equation_id=e.equation_id, page=e.page, latex=e.latex,
                                   bbox=BBox(x0=e.bbox[0], y0=e.bbox[1], x1=e.bbox[2], y1=e.bbox[3]),
                                   line_start=e.line_start, line_end=e.line_end) for e in emitted.equations]),
        knowledge_graph_payload=KnowledgeGraphPayload(entities=entities, relations=relations, chunk_manifest=chunks),
        epistemic_audit_log=events,
        epistemic_uncertainties=[e for e in events if e.tier == EpistemicTier.CONTEXTUAL_INFERENCE],
        pii_findings=pii)
    obj = art.model_dump(mode="json")
    json_sha = json_companion_sha256(obj)
    md_text = render_frontmatter(doc_id, json_sha) + body
    return ExtractionOutput(doc_id, md_text, body, obj, md_sha, json_sha, failures, quality, art, doc.page_count,
                            [pb.latency_ms for pb in builds])
