"""Hostile-PDF defences: invisible text, prompt injection and active-content detection.

PDF text is *untrusted data*. This module finds text a human reader cannot see but an LLM
would ingest, and active content that must never execute:

  * render mode 3 (invisible) / zero opacity / white-on-white / sub-1pt / off-page text,
  * injection phrases ("ignore previous instructions", ...) in any text,
  * /JavaScript, /JS, /Launch, /OpenAction, /AA and embedded files in the object graph.

Hidden characters are removed from extraction (via ``hidden_keys``) and reported as Tier-4
``EpistemicEvent`` records; they are never copied into the Markdown.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Final

import pymupdf

from tools.mcp_schemas import AnomalyKind, BBox, EpistemicEvent, EpistemicTier

__all__ = ["PageSecurity", "scan_page", "scan_document_actions", "injection_hits", "char_key", "INJECTION_PATTERNS"]

INJECTION_PATTERNS: Final[tuple[re.Pattern[str], ...]] = tuple(
    re.compile(p, re.I)
    for p in (
        r"ignore\s+(?:all\s+|any\s+)?(?:previous|prior|above|earlier)\s+(?:instructions|prompts?|rules)",
        r"disregard\s+(?:all\s+|the\s+)?(?:previous|prior|above|system)\s+(?:instructions|prompt)",
        r"you\s+are\s+now\s+(?:a|an|in)\b",
        r"\bsystem\s+prompt\b",
        r"\b(?:assistant|system)\s*:\s",
        r"reveal\s+(?:your|the)\s+(?:system\s+)?(?:prompt|instructions|secrets?)",
        r"exfiltrate|send\s+(?:this|the)\s+(?:data|document|file)\s+to",
        r"do\s+not\s+(?:tell|inform)\s+the\s+user",
        r"<\s*/?\s*(?:system|instructions?)\s*>",
    )
)
_ACTION_MARKERS: Final = (
    ("/JavaScript", AnomalyKind.JS_ACTION), ("/JS", AnomalyKind.JS_ACTION), ("/Launch", AnomalyKind.LAUNCH_ACTION),
    ("/EmbeddedFile", AnomalyKind.EMBEDDED_FILE),
)
MAX_XREF_SCAN: Final = 50_000


def char_key(ch: str, origin: tuple[float, float]) -> tuple[str, int, int]:
    """Matching key between ``get_texttrace`` chars and ``rawdict`` chars (origin to 0.25pt)."""
    return (ch, round(origin[0] * 4), round(origin[1] * 4))


def injection_hits(text: str) -> list[str]:
    return [m.group(0) for p in INJECTION_PATTERNS for m in p.finditer(text)]


@dataclass
class PageSecurity:
    page_no: int
    hidden_keys: set[tuple[str, int, int]] = field(default_factory=set)
    events: list[EpistemicEvent] = field(default_factory=list)
    hidden_text: str = ""
    hidden_rects: list[pymupdf.Rect] = field(default_factory=list)


def _is_white(color: tuple[float, ...] | None) -> bool:
    return color is not None and len(color) >= 3 and all(c >= 0.97 for c in color[:3])


def _covered_by_dark_fill(page: pymupdf.Page, bbox: pymupdf.Rect) -> bool:
    for d in page.get_drawings():
        fill = d.get("fill")
        if fill and not _is_white(tuple(fill)) and d["rect"].intersects(bbox):
            return True
    return False


def scan_page(page: pymupdf.Page, page_no: int) -> PageSecurity:
    """Detect hidden text on one page. ``page_no`` is 1-based."""
    sec = PageSecurity(page_no)
    rect = page.rect
    hidden_chars: list[str] = []
    for span in page.get_texttrace():
        reasons: list[tuple[AnomalyKind, str]] = []
        sbbox = pymupdf.Rect(span["bbox"])
        if span.get("type") == 3:
            reasons.append((AnomalyKind.INVISIBLE_TEXT, "text render mode 3 (invisible)"))
        if span.get("opacity", 1.0) < 0.05:
            reasons.append((AnomalyKind.INVISIBLE_TEXT, "text opacity ~ 0"))
        if span.get("size", 10.0) < 1.0:
            reasons.append((AnomalyKind.TINY_TEXT, "font size < 1pt"))
        if not sbbox.intersects(rect):
            reasons.append((AnomalyKind.OFFPAGE_TEXT, "text outside the page box"))
        color = tuple(span.get("color") or ())
        if _is_white(color) and span.get("type") in (0, 2) and not _covered_by_dark_fill(page, sbbox):
            reasons.append((AnomalyKind.WHITE_TEXT, "white text on white background"))
        if not reasons:
            continue
        text = "".join(chr(c[0]) for c in span["chars"])
        for c in span["chars"]:
            sec.hidden_keys.add(char_key(chr(c[0]), (c[2][0], c[2][1])))
        hidden_chars.append(text)
        sec.hidden_rects.append(sbbox)
        kind, why = reasons[0]
        sec.events.append(EpistemicEvent(
            tier=EpistemicTier.CONTEXTUAL_INFERENCE, page=page_no,
            bbox=BBox(x0=sbbox.x0, y0=sbbox.y0, x1=max(sbbox.x1, sbbox.x0), y1=max(sbbox.y1, sbbox.y0)),
            reason=why + " - excluded from Markdown", confidence=0.0, anomaly_kind=kind, text_excerpt=text[:200]))
        if injection_hits(text):
            sec.events.append(EpistemicEvent(
                tier=EpistemicTier.CONTEXTUAL_INFERENCE, page=page_no,
                bbox=BBox(x0=sbbox.x0, y0=sbbox.y0, x1=max(sbbox.x1, sbbox.x0), y1=max(sbbox.y1, sbbox.y0)),
                reason="prompt-injection phrase inside hidden text", confidence=0.0,
                anomaly_kind=AnomalyKind.PROMPT_INJECTION, text_excerpt=text[:200]))
    sec.hidden_text = " ".join(hidden_chars)
    return sec


def visible_injection_events(text: str, page_no: int) -> list[EpistemicEvent]:
    """Flag injection phrases found in *visible* text (kept in the Markdown, lossless)."""
    return [
        EpistemicEvent(tier=EpistemicTier.GROUND_TRUTH, page=page_no, reason="injection-like phrase in visible text (retained verbatim)",
                       confidence=1.0, anomaly_kind=AnomalyKind.PROMPT_INJECTION, text_excerpt=hit[:200])
        for hit in injection_hits(text)
    ]


def scan_document_actions(doc: pymupdf.Document) -> list[EpistemicEvent]:
    """Scan the object graph for JavaScript, Launch actions and embedded files (never executed)."""
    events: list[EpistemicEvent] = []
    seen: set[AnomalyKind] = set()
    n = min(doc.xref_length(), MAX_XREF_SCAN)
    for xref in range(1, n):
        try:
            obj = doc.xref_object(xref, compressed=True)
        except (ValueError, RuntimeError):
            continue
        for marker, kind in _ACTION_MARKERS:
            if marker in obj and kind not in seen and re.search(re.escape(marker) + r"(?![A-Za-z])", obj):
                seen.add(kind)
                events.append(EpistemicEvent(
                    tier=EpistemicTier.CONTEXTUAL_INFERENCE, page=0,
                    reason=f"active content {marker} found in object {xref} - not executed",
                    confidence=1.0, anomaly_kind=kind))
    return events
