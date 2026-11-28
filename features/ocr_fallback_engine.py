"""Tier-3 OCR / vision fallback and the four-tier epistemic resolver.

Tiers: 1 vector text with a healthy ToUnicode CMap | 2 structural matrices |
3 OCR/vision with per-character confidence p(c_i) >= 0.95 | 4 anything below the bar.
Tier-4 material is **never** written to Markdown; it is returned as ``EpistemicEvent`` records
(for ``epistemic_uncertainties[]``) with exact bounding boxes.

CMap health   h = 1 - (#U+FFFD + #private-use glyphs) / #chars   (healthy when h >= 0.99).

Two OCR hypotheses for the same word are fused with a Needleman-Wunsch grapheme alignment and
log-odds Bayesian fusion   logit p = logit p1 + logit p2 - logit pi0   (pi0 = prior 0.5).
"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Final, Mapping, Protocol, Sequence

import pymupdf
import regex

from features.layout_topology import Block, Line, Span
from tools.mcp_schemas import AnomalyKind, BBox, EpistemicEvent, EpistemicTier

__all__ = [
    "OCRWord", "OCRPage", "OCRBackend", "TesseractBackend", "ClaudeVisionBackend", "FakeOCRBackend", "OCRUnavailable",
    "cmap_health", "page_needs_ocr", "EpistemicResolver", "fuse_words", "ocr_words_to_blocks", "build_backend",
    "CONF_MIN", "CMAP_HEALTHY",
]

CONF_MIN: Final = 0.95
CMAP_HEALTHY: Final = 0.99
_PUA: Final = re.compile("[-\U000f0000-\U000ffffd]")
_GRAPHEME: Final = regex.compile(r"\X")
BBox4 = tuple[float, float, float, float]


class OCRUnavailable(RuntimeError):
    """The selected OCR backend cannot run in this environment."""


@dataclass(frozen=True)
class OCRWord:
    text: str
    bbox: BBox4
    char_conf: tuple[float, ...]

    @property
    def min_conf(self) -> float:
        return min(self.char_conf) if self.char_conf else 0.0

    @property
    def mean_conf(self) -> float:
        return sum(self.char_conf) / len(self.char_conf) if self.char_conf else 0.0


@dataclass(frozen=True)
class OCRPage:
    page_no: int
    words: tuple[OCRWord, ...]
    backend: str
    dpi: int = 300


class OCRBackend(Protocol):
    name: str

    def available(self) -> bool: ...

    def recognize(self, png: bytes, page_no: int, page_size: tuple[float, float], dpi: int) -> OCRPage: ...


def cmap_health(text: str) -> float:
    """1 - (replacement + private-use glyphs) / total (1.0 for empty text)."""
    chars = [c for c in text if not c.isspace()]
    if not chars:
        return 1.0
    bad = sum(1 for c in chars if c == "�" or _PUA.match(c) or unicodedata.category(c) == "Cn")
    return 1.0 - bad / len(chars)


def page_needs_ocr(text_layer: str, has_images: bool, hidden_chars: int = 0, visible_text_len: int | None = None) -> tuple[bool, str]:
    """Decide whether a page requires the Tier-3 layer and why."""
    stripped = "".join(text_layer.split())
    if not stripped:
        return (True, "no text layer") if has_images else (False, "empty page")
    h = cmap_health(text_layer)
    if h < CMAP_HEALTHY:
        return True, f"broken CMap (health={h:.3f})"
    if hidden_chars and visible_text_len is not None and visible_text_len < 0.2 * hidden_chars and has_images:
        return True, "text layer is mostly invisible (scan with injected layer)"
    return False, "vector text healthy"


def render_page_png(page: pymupdf.Page, dpi: int = 300) -> bytes:
    return page.get_pixmap(dpi=dpi).tobytes("png")


# ---------------------------------------------------------------- backends
class TesseractBackend:
    """Local Tesseract through its CLI (TSV output gives word boxes and confidences)."""

    name = "tesseract"

    def __init__(self, lang: str = "eng", binary: str | None = None) -> None:
        self.lang = lang
        self.binary = binary or os.environ.get("TESSERACT_CMD") or shutil.which("tesseract")

    def available(self) -> bool:
        return bool(self.binary)

    def recognize(self, png: bytes, page_no: int, page_size: tuple[float, float], dpi: int = 300) -> OCRPage:
        if not self.binary:
            raise OCRUnavailable("tesseract binary not found (set TESSERACT_CMD)")
        proc = subprocess.run([self.binary, "stdin", "stdout", "-l", self.lang, "--dpi", str(dpi), "tsv"],
                              input=png, capture_output=True, check=False, timeout=120)
        if proc.returncode != 0:
            raise OCRUnavailable(f"tesseract failed: {proc.stderr.decode('utf-8', 'replace')[:200]}")
        scale = 72.0 / dpi
        words: list[OCRWord] = []
        for row in proc.stdout.decode("utf-8", "replace").splitlines()[1:]:
            f = row.split("\t")
            if len(f) < 12 or f[0] != "5" or not f[11].strip():
                continue
            left, top, w, h, conf = float(f[6]), float(f[7]), float(f[8]), float(f[9]), float(f[10])
            if conf < 0:
                continue
            text = f[11]
            words.append(OCRWord(text, (left * scale, top * scale, (left + w) * scale, (top + h) * scale),
                                 tuple(conf / 100.0 for _ in _GRAPHEME.findall(text))))
        return OCRPage(page_no, tuple(words), self.name, dpi)


class ClaudeVisionBackend:
    """Claude vision OCR (optional). Confidence is model self-reported per word."""

    name = "claude-vision"

    def __init__(self, model: str | None = None, prompt_path: Path | None = None, client: Any = None) -> None:
        self.model = model or os.environ.get("PDFX_VISION_MODEL", "claude-sonnet-5-5")
        self.prompt_path = prompt_path or Path(__file__).resolve().parent.parent / "reference" / "prompts" / "vision_ocr.md"
        self._client = client

    def available(self) -> bool:
        if self._client is not None:
            return True
        if not os.environ.get("ANTHROPIC_API_KEY"):
            return False
        try:
            import anthropic  # noqa: F401
        except ImportError:
            return False
        return True

    def recognize(self, png: bytes, page_no: int, page_size: tuple[float, float], dpi: int = 300) -> OCRPage:
        if not self.available():
            raise OCRUnavailable("ANTHROPIC_API_KEY / anthropic package missing")
        client: Any = self._client
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        system = self.prompt_path.read_text(encoding="utf-8") if self.prompt_path.is_file() else "Transcribe the page as JSON words."
        msg = client.messages.create(  # type: ignore[attr-defined]
            model=self.model, max_tokens=8192, system=system,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(png).decode()}},
                {"type": "text", "text": f"Page size in points: {page_size[0]:.1f} x {page_size[1]:.1f}. Return JSON only."}]}])
        raw = "".join(getattr(b, "text", "") for b in msg.content)
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            raise OCRUnavailable("vision model returned no JSON")
        data = json.loads(m.group(0))
        words: list[OCRWord] = []
        for w in data.get("words", []):
            text = str(w.get("text", ""))
            bb = w.get("bbox") or [0, 0, 0, 0]
            conf = float(w.get("confidence", 0.0))
            if text and len(bb) == 4:
                words.append(OCRWord(text, (float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])),
                                     tuple(min(1.0, max(0.0, conf)) for _ in _GRAPHEME.findall(text))))
        return OCRPage(page_no, tuple(words), self.name, dpi)


class FakeOCRBackend:
    """Deterministic backend for tests: ``script`` maps page_no -> words."""

    name = "fake"

    def __init__(self, script: Mapping[int, Sequence[OCRWord]] | Callable[[int], Sequence[OCRWord]]) -> None:
        self._script = script

    def available(self) -> bool:
        return True

    def recognize(self, png: bytes, page_no: int, page_size: tuple[float, float], dpi: int = 300) -> OCRPage:
        words = self._script(page_no) if callable(self._script) else self._script.get(page_no, ())
        return OCRPage(page_no, tuple(words), self.name, dpi)


def build_backend(mode: str) -> OCRBackend | None:
    """``none`` -> None; ``tesseract`` / ``claude`` explicit; ``auto`` picks the first available."""
    if mode == "none":
        return None
    if mode == "tesseract":
        return TesseractBackend()
    if mode == "claude":
        return ClaudeVisionBackend()
    for cand in (TesseractBackend(), ClaudeVisionBackend()):
        if cand.available():
            return cand
    return None


# ---------------------------------------------------------------- fusion
def _logit(p: float) -> float:
    p = min(1 - 1e-6, max(1e-6, p))
    return math.log(p / (1 - p))


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def fuse_words(a: OCRWord, b: OCRWord, prior: float = 0.5) -> OCRWord:
    """Needleman-Wunsch alignment of two hypotheses + log-odds fusion per grapheme."""
    ga, gb = _GRAPHEME.findall(a.text), _GRAPHEME.findall(b.text)
    n, m = len(ga), len(gb)
    score = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        score[i][0] = -i
    for j in range(1, m + 1):
        score[0][j] = -j
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            score[i][j] = max(score[i - 1][j - 1] + (1 if ga[i - 1] == gb[j - 1] else -1), score[i - 1][j] - 1, score[i][j - 1] - 1)
    i, j = n, m
    out: list[tuple[str, float]] = []
    pa = list(a.char_conf) + [0.0] * n
    pb = list(b.char_conf) + [0.0] * m
    while i > 0 or j > 0:
        if i > 0 and j > 0 and score[i][j] == score[i - 1][j - 1] + (1 if ga[i - 1] == gb[j - 1] else -1):
            if ga[i - 1] == gb[j - 1]:
                out.append((ga[i - 1], _sigmoid(_logit(pa[i - 1]) + _logit(pb[j - 1]) - _logit(prior))))
            else:
                out.append((ga[i - 1], pa[i - 1]) if pa[i - 1] >= pb[j - 1] else (gb[j - 1], pb[j - 1]))
            i, j = i - 1, j - 1
        elif i > 0 and score[i][j] == score[i - 1][j] - 1:
            out.append((ga[i - 1], pa[i - 1] * 0.5))
            i -= 1
        else:
            out.append((gb[j - 1], pb[j - 1] * 0.5))
            j -= 1
    out.reverse()
    bbox = (min(a.bbox[0], b.bbox[0]), min(a.bbox[1], b.bbox[1]), max(a.bbox[2], b.bbox[2]), max(a.bbox[3], b.bbox[3]))
    return OCRWord("".join(c for c, _ in out), bbox, tuple(p for _, p in out))


# ---------------------------------------------------------------- epistemic resolution
@dataclass
class ResolvedPage:
    accepted: list[OCRWord] = field(default_factory=list)
    uncertain: list[OCRWord] = field(default_factory=list)
    events: list[EpistemicEvent] = field(default_factory=list)


class EpistemicResolver:
    """Applies the Tier-3 acceptance rule p(c_i) >= 0.95; everything else is Tier 4."""

    def __init__(self, conf_min: float = CONF_MIN) -> None:
        self.conf_min = conf_min

    def resolve(self, page_no: int, ocr: OCRPage) -> ResolvedPage:
        res = ResolvedPage()
        for w in ocr.words:
            if w.char_conf and w.min_conf >= self.conf_min:
                res.accepted.append(w)
            else:
                res.uncertain.append(w)
                x0, y0, x1, y1 = w.bbox
                res.events.append(EpistemicEvent(
                    tier=EpistemicTier.CONTEXTUAL_INFERENCE, page=page_no,
                    bbox=BBox(x0=x0, y0=y0, x1=max(x1, x0), y1=max(y1, y0)),
                    reason=f"OCR word below p(c_i) >= {self.conf_min:.2f} (min={w.min_conf:.3f}) - excluded from Markdown",
                    confidence=w.min_conf, anomaly_kind=AnomalyKind.LOW_OCR_CONFIDENCE, text_excerpt=w.text[:200]))
        return res


def ocr_words_to_blocks(words: Sequence[OCRWord], page_no: int, start_id: int) -> list[Block]:
    """Group OCR words into lines (y clustering) and blocks (vertical gaps / column jumps)."""
    if not words:
        return []
    mh = statistics.median(w.bbox[3] - w.bbox[1] for w in words) or 10.0
    ordered = sorted(words, key=lambda w: ((w.bbox[1] + w.bbox[3]) / 2, w.bbox[0]))
    rows: list[list[OCRWord]] = []
    for w in ordered:
        cy = (w.bbox[1] + w.bbox[3]) / 2
        if rows and abs(cy - statistics.mean((r.bbox[1] + r.bbox[3]) / 2 for r in rows[-1])) <= 0.6 * mh:
            rows[-1].append(w)
        else:
            rows.append([w])
    lines: list[Line] = []
    for r in rows:
        r.sort(key=lambda w: w.bbox[0])
        # split a row into separate lines at large horizontal gaps (columns)
        segs: list[list[OCRWord]] = [[r[0]]]
        for w in r[1:]:
            if w.bbox[0] - segs[-1][-1].bbox[2] > 3.0 * mh:
                segs.append([w])
            else:
                segs[-1].append(w)
        for seg in segs:
            spans = [Span(w.text + (" " if k < len(seg) - 1 else ""), w.bbox, max(1.0, w.bbox[3] - w.bbox[1]), "ocr", 0, 0) for k, w in enumerate(seg)]
            lines.append(Line(spans, (seg[0].bbox[0], min(w.bbox[1] for w in seg), seg[-1].bbox[2], max(w.bbox[3] for w in seg)),
                              max(w.bbox[3] for w in seg), 0.0))
    blocks: list[Block] = []
    cur: list[Line] = []
    for ln in sorted(lines, key=lambda l: (round(l.bbox[0] / (4 * mh)), l.bbox[1])):
        if cur and (ln.bbox[1] - cur[-1].bbox[3] > 1.2 * mh or abs(ln.bbox[0] - cur[0].bbox[0]) > 4 * mh):
            blocks.append(_mk_block(start_id + len(blocks), page_no, cur))
            cur = []
        cur.append(ln)
    if cur:
        blocks.append(_mk_block(start_id + len(blocks), page_no, cur))
    return blocks


def _mk_block(bid: int, page_no: int, lines: list[Line]) -> Block:
    bb = (min(l.bbox[0] for l in lines), min(l.bbox[1] for l in lines), max(l.bbox[2] for l in lines), max(l.bbox[3] for l in lines))
    return Block(bid, page_no, "text", bb, list(lines), tier=3)
