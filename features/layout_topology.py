"""2D spatial layout analysis and the reading-order DAG.

Blocks are boxes b_i = (x_min, y_min, x_max, y_max) in R^4 (visual frame, i.e. after
applying the page rotation matrix).

1. IoU de-duplication:  IoU(b_i, b_j) = |b_i n b_j| / |b_i u b_j|; pairs with IoU > 0.9 and equal
   text are duplicate text layers and are merged.
2. Segmentation: recursive XY-cut picks, at every level, the horizontal or vertical whitespace
   gap with the larger ``gap / min_gap`` ratio. Leaves are *regions* (columns, sidebars, ...).
   A horizontal projection profile h(x) = sum_i 1[x_min_i <= x <= x_max_i] * height_i plus
   ``scipy.signal.find_peaks(-h)`` report the column gutters, and a 1D DBSCAN on block
   x-centroids is a cross-check (both reported in ``PageLayout``).
3. Precedence graph G = (V, E) with the weight of the spec
       w(b_i, b_j) = alpha (y_min_j - y_max_i) + beta (x_min_j - x_min_i) (1 - 1_overlap_x(b_i, b_j))
   converted to an edge *strength* s = 1 / (1 + |w| / scale) (high s = confident relation).
   Cross-region edges follow the region order; inside a region the relation is: x-overlapping
   blocks are ordered top-to-bottom, side-by-side blocks left-to-right, diagonal blocks by y.
4. ``scripts.dag_compiler.topo_order_weighted`` breaks any cycle (Tarjan SCC + Eades-Lin-Smyth
   feedback arcs of minimum total strength), re-verifies strict acyclicity with Kahn's algorithm
   (Rule 3 - mandatory before any Markdown is emitted) and returns a deterministic total order.
"""
from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass, field
from typing import Final, Sequence

import numpy as np
import pymupdf
from scipy.signal import find_peaks

from features.text_normalizer import normalize_text
from scripts.dag_compiler import topo_order_weighted
from features.security_sanitizer import char_key

__all__ = [
    "Span", "Line", "Block", "PageLayout", "LayoutConfig", "extract_blocks", "order_page", "iou",
    "xy_cut", "dbscan_1d", "theil_sen_slope", "classify_running_blocks", "column_gutters",
]

BBox4 = tuple[float, float, float, float]
FULL_WIDTH_RATIO: Final = 0.65
MAX_DENSE_EDGE_BLOCKS: Final = 250
WINDOW_EDGES: Final = 12


@dataclass(frozen=True)
class LayoutConfig:
    alpha: float = 1.0
    beta: float = 0.5
    min_gap_line_factor: float = 0.8
    dedup_iou: float = 0.9
    header_band: float = 0.12
    running_fraction: float = 0.6


@dataclass
class Span:
    text: str
    bbox: BBox4
    size: float
    font: str
    flags: int
    color: int


@dataclass
class Line:
    spans: list[Span]
    bbox: BBox4
    baseline_y: float
    angle_deg: float

    @property
    def text(self) -> str:
        return "".join(s.text for s in self.spans)


@dataclass
class Block:
    id: int
    page: int
    kind: str
    bbox: BBox4
    lines: list[Line] = field(default_factory=list)
    text_override: str | None = None
    tier: int = 1
    payload: object | None = None
    region: int = 0

    @property
    def text(self) -> str:
        if self.text_override is not None:
            return self.text_override
        return " ".join(l.text.strip() for l in self.lines if l.text.strip())

    @property
    def font_size(self) -> float:
        tot = sum(len(s.text) for l in self.lines for s in l.spans)
        if not tot:
            return 0.0
        return sum(s.size * len(s.text) for l in self.lines for s in l.spans) / tot

    @property
    def bold(self) -> bool:
        spans = [s for l in self.lines for s in l.spans if s.text.strip()]
        return bool(spans) and all((s.flags & 16) or "bold" in s.font.lower() for s in spans)


@dataclass
class PageLayout:
    page_no: int
    blocks: list[Block]
    columns: int
    dbscan_clusters: int
    acyclic_verified: bool
    removed_edges: int
    skew_deg: float
    sccs_broken: int = 0
    degraded_edges: bool = False


def iou(a: BBox4, b: BBox4) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def _tf(rect: pymupdf.Rect, mat: pymupdf.Matrix) -> BBox4:
    r = pymupdf.Rect(rect) * mat
    r.normalize()
    return (r.x0, r.y0, r.x1, r.y1)


def _center_in(bbox: Sequence[float], rects: Sequence[pymupdf.Rect]) -> bool:
    cx, cy = (bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0
    return any(r.x0 <= cx <= r.x1 and r.y0 <= cy <= r.y1 for r in rects)


def extract_blocks(
    page: pymupdf.Page,
    page_no: int,
    hidden_keys: set[tuple[str, int, int]],
    excluded: Sequence[pymupdf.Rect] = (),
    *,
    start_id: int = 0,
) -> list[Block]:
    """Text/image blocks of a page in the visual frame, minus hidden chars and ``excluded`` rects."""
    mat = page.rotation_matrix
    out: list[Block] = []
    nid = start_id
    for rb in page.get_text("rawdict")["blocks"]:
        if rb["type"] == 1:
            r = pymupdf.Rect(rb["bbox"])
            if any(r.intersects(e) and (r & e).get_area() >= 0.5 * r.get_area() for e in excluded):
                continue
            out.append(Block(nid, page_no, "image", _tf(r, mat)))
            nid += 1
            continue
        lines: list[Line] = []
        for rl in rb["lines"]:
            spans: list[Span] = []
            ang = math.degrees(math.atan2(rl["dir"][1], rl["dir"][0]))
            for rs in rl["spans"]:
                chars = [c for c in rs["chars"] if char_key(c["c"], c["origin"]) not in hidden_keys]
                if excluded:
                    chars = [c for c in chars if not _center_in(c["bbox"], excluded)]
                if not chars:
                    continue
                r = pymupdf.Rect(chars[0]["bbox"])
                for c in chars[1:]:
                    r |= pymupdf.Rect(c["bbox"])
                spans.append(Span("".join(c["c"] for c in chars), _tf(r, mat), rs["size"], rs["font"], rs["flags"], rs["color"]))
            if not spans or not "".join(s.text for s in spans).strip():
                continue
            x0 = min(s.bbox[0] for s in spans)
            y0 = min(s.bbox[1] for s in spans)
            x1 = max(s.bbox[2] for s in spans)
            y1 = max(s.bbox[3] for s in spans)
            lines.append(Line(spans, (x0, y0, x1, y1), y1, ang))
        if not lines:
            continue
        bb = (min(l.bbox[0] for l in lines), min(l.bbox[1] for l in lines), max(l.bbox[2] for l in lines), max(l.bbox[3] for l in lines))
        out.append(Block(nid, page_no, "text", bb, lines))
        nid += 1
    return out


def dbscan_1d(values: Sequence[float], eps: float, min_pts: int = 1) -> list[int]:
    """1-D DBSCAN (numpy). Returns a cluster label per value (-1 = noise when min_pts > 1)."""
    n = len(values)
    if n == 0:
        return []
    arr = np.asarray(values, dtype=float)
    order = np.argsort(arr, kind="stable")
    labels = [-1] * n
    cur = -1
    run_start = 0
    sorted_vals = arr[order]
    for k in range(1, n + 1):
        if k == n or sorted_vals[k] - sorted_vals[k - 1] > eps:
            if k - run_start >= min_pts:
                cur += 1
                for j in range(run_start, k):
                    labels[int(order[j])] = cur
            run_start = k
    return labels


def theil_sen_slope(xs: Sequence[float], ys: Sequence[float], cap: int = 200) -> float:
    """Robust slope dy/dx (median of pairwise slopes, subsampled to ``cap`` points)."""
    n = len(xs)
    if n < 2:
        return 0.0
    idx = np.linspace(0, n - 1, min(n, cap)).astype(int)
    x = np.asarray(xs, dtype=float)[idx]
    y = np.asarray(ys, dtype=float)[idx]
    i, j = np.triu_indices(len(x), k=1)
    dx = x[j] - x[i]
    mask = np.abs(dx) > 1e-9
    return float(np.median((y[j] - y[i])[mask] / dx[mask])) if mask.any() else 0.0


def column_gutters(blocks: Sequence[Block], page_w: float) -> list[tuple[float, float]]:
    """Gutters (x ranges) from the horizontal projection profile + ``find_peaks(-h)``."""
    body = [b for b in blocks if b.kind == "text" and (b.bbox[2] - b.bbox[0]) < FULL_WIDTH_RATIO * page_w]
    if len(body) < 2:
        return []
    h = np.zeros(int(page_w) + 2)
    for b in body:
        h[max(0, int(b.bbox[0])): int(b.bbox[2]) + 1] += b.bbox[3] - b.bbox[1]
    lo = int(min(b.bbox[0] for b in body))
    hi = int(max(b.bbox[2] for b in body))
    seg = h[lo:hi + 1]
    if seg.max() <= 0:
        return []
    peaks, props = find_peaks(-seg, prominence=0.5 * seg.max(), width=6)
    return [(lo + float(props["left_ips"][k]), lo + float(props["right_ips"][k])) for k in range(len(peaks))]


def _gap_groups(blocks: Sequence[Block], axis: int, min_gap: float) -> tuple[float, list[list[Block]]]:
    """Best whitespace split along ``axis`` (0 = x cut, 1 = y cut). Returns (ratio, groups)."""
    if len(blocks) < 2:
        return 0.0, [list(blocks)]
    lo_i, hi_i = axis, axis + 2
    ordered = sorted(blocks, key=lambda b: (b.bbox[lo_i], b.bbox[hi_i]))
    best_gap, best_at = 0.0, -1
    running = ordered[0].bbox[hi_i]
    for k in range(1, len(ordered)):
        gap = ordered[k].bbox[lo_i] - running
        if gap > best_gap:
            best_gap, best_at = gap, k
        running = max(running, ordered[k].bbox[hi_i])
    if best_at < 0 or best_gap < min_gap:
        return 0.0, [list(blocks)]
    return best_gap / min_gap, [ordered[:best_at], ordered[best_at:]]


def _peel_full_width(blocks: Sequence[Block]) -> tuple[list[Block], list[Block], list[Block]] | None:
    """Split off full-width blocks (titles, footers) lying wholly above / below the column body.

    Peeling never contradicts y-order, and it stops a paragraph-gap y-cut from interleaving columns.
    """
    x0, x1 = min(b.bbox[0] for b in blocks), max(b.bbox[2] for b in blocks)
    width = x1 - x0
    fw = [b for b in blocks if b.bbox[2] - b.bbox[0] >= 0.6 * width]
    rest = [b for b in blocks if b not in fw]
    if not fw or not rest:
        return None
    top_limit = min(b.bbox[1] for b in rest)
    bot_limit = max(b.bbox[3] for b in rest)
    top = [b for b in fw if b.bbox[3] <= top_limit + 1.0]
    bottom = [b for b in fw if b.bbox[1] >= bot_limit - 1.0]
    if not top and not bottom:
        return None
    middle = [b for b in blocks if b not in top and b not in bottom]
    return top, middle, bottom


def _peel_straddlers(blocks: Sequence[Block], min_gap_x: float) -> tuple[list[Block], list[Block], list[Block]] | None:
    """Find a column gutter that at most two blocks straddle (e.g. a title that is not full width).

    The coverage count c(x) = #blocks covering x is <= 2 inside the gutter; blocks overlapping it are
    peeled off when they lie wholly above / below the two-sided body, so the remaining body has a clean
    vertical cut. Returns None when no such structure exists.
    """
    if len(blocks) < 4:
        return None
    x0 = int(min(b.bbox[0] for b in blocks))
    x1 = int(math.ceil(max(b.bbox[2] for b in blocks)))
    n = x1 - x0 + 1
    cov = np.zeros(n, dtype=int)
    for b in blocks:
        cov[max(0, int(b.bbox[0]) - x0): min(n, int(math.ceil(b.bbox[2])) - x0 + 1)] += 1
    a = 0
    while a < n:
        if cov[a] > 2:
            a += 1
            continue
        b_ = a
        while b_ + 1 < n and cov[b_ + 1] <= 2:
            b_ += 1
        if a > 0 and b_ < n - 1 and (b_ - a + 1) >= min_gap_x:
            gl, gr = x0 + a, x0 + b_
            strad = [blk for blk in blocks if blk.bbox[0] < gr and blk.bbox[2] > gl]
            non = [blk for blk in blocks if blk not in strad]
            left = [blk for blk in non if blk.bbox[2] <= gl + 1.0]
            right = [blk for blk in non if blk.bbox[0] >= gr - 1.0]
            if strad and len(strad) <= 2 and left and right and len(left) + len(right) == len(non) and len(non) >= 3:
                top_limit = min(blk.bbox[1] for blk in non)
                bot_limit = max(blk.bbox[3] for blk in non)
                top = [s for s in strad if s.bbox[3] <= top_limit + 1.0]
                bottom = [s for s in strad if s.bbox[1] >= bot_limit - 1.0]
                if len(top) + len(bottom) == len(strad):
                    return top, non, bottom
        a = b_ + 1
    return None


def xy_cut(blocks: Sequence[Block], min_gap_x: float, min_gap_y: float, _depth: int = 0) -> list[list[Block]]:
    """Recursive XY-cut: leaf regions in reading order (top-to-bottom, left-to-right)."""
    if len(blocks) <= 1 or _depth > 24:
        return [list(blocks)]
    peeled = _peel_full_width(blocks) or _peel_straddlers(blocks, min_gap_x)
    if peeled is not None:
        out_p: list[list[Block]] = []
        for grp in peeled:
            if grp:
                out_p.extend(xy_cut(grp, min_gap_x, min_gap_y, _depth + 1))
        return out_p
    ry, gy = _gap_groups(blocks, 1, min_gap_y)
    rx, gx = _gap_groups(blocks, 0, min_gap_x)
    if ry == 0.0 and rx == 0.0:
        return [list(blocks)]
    side_by_side = False
    if rx > 0.0:
        a0, a1 = min(b.bbox[1] for b in gx[0]), max(b.bbox[3] for b in gx[0])
        b0, b1 = min(b.bbox[1] for b in gx[1]), max(b.bbox[3] for b in gx[1])
        side_by_side = min(a1, b1) - max(a0, b0) >= 0.5 * min(a1 - a0, b1 - b0)
    parts = gx if (rx > 0.0 and (side_by_side or rx > ry)) else gy
    out: list[list[Block]] = []
    for part in parts:
        out.extend(xy_cut(part, min_gap_x, min_gap_y, _depth + 1))
    return out


def _strength(a: Block, b: Block, cfg: LayoutConfig, scale: float) -> float:
    ox = min(a.bbox[2], b.bbox[2]) - max(a.bbox[0], b.bbox[0])
    narrow = max(1e-6, min(a.bbox[2] - a.bbox[0], b.bbox[2] - b.bbox[0]))
    overlap_x = 1.0 if ox / narrow > 0.3 else 0.0
    w = cfg.alpha * (b.bbox[1] - a.bbox[3]) + cfg.beta * (b.bbox[0] - a.bbox[0]) * (1.0 - overlap_x)
    return 1.0 / (1.0 + abs(w) / scale)


def _precedes(a: Block, b: Block) -> bool | None:
    """Geometric precedence inside one region (None = unordered)."""
    ox = min(a.bbox[2], b.bbox[2]) - max(a.bbox[0], b.bbox[0])
    oy = min(a.bbox[3], b.bbox[3]) - max(a.bbox[1], b.bbox[1])
    narrow_w = max(1e-6, min(a.bbox[2] - a.bbox[0], b.bbox[2] - b.bbox[0]))
    narrow_h = max(1e-6, min(a.bbox[3] - a.bbox[1], b.bbox[3] - b.bbox[1]))
    if ox / narrow_w > 0.3:
        return a.bbox[1] < b.bbox[1] or (a.bbox[1] == b.bbox[1] and a.bbox[0] < b.bbox[0])
    if oy / narrow_h > 0.5:
        return a.bbox[0] < b.bbox[0]
    return a.bbox[1] < b.bbox[1] or (a.bbox[1] == b.bbox[1] and a.bbox[0] < b.bbox[0])


def reading_frame_deg(blocks: Sequence[Block], rotation: int) -> int:
    """Angle (0/90/180/270) by which the visual frame must be rotated so text runs left-to-right.

    Visual text direction = line direction (unrotated frame) + page /Rotate. Landscape pages whose text
    already reads upright after /Rotate yield 0; portrait content merely *displayed* rotated yields 90.
    """
    angles = [l.angle_deg + rotation for b in blocks if b.kind == "text" for l in b.lines
              if l.spans and l.spans[0].font != "ocr"]
    if not angles:
        return 0
    return int(round((statistics.median(angles) % 360.0) / 90.0)) * 90 % 360


def _rot_bbox(bb: BBox4, deg: int) -> BBox4:
    """Rotate a box by -deg (clockwise-positive, y down) so text running at ``deg`` runs rightwards."""
    c, s = {0: (1, 0), 90: (0, 1), 180: (-1, 0), 270: (0, -1)}[deg % 360]
    pts = [(x * c + y * s, -x * s + y * c) for x in (bb[0], bb[2]) for y in (bb[1], bb[3])]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def order_page(blocks: list[Block], page_w: float, page_h: float, page_no: int, cfg: LayoutConfig | None = None,
               *, skew_deg: float = 0.0, frame_deg: int = 0, _swap_lh: bool = False) -> PageLayout:
    """Total reading order for a page; ``acyclic_verified`` is a hard post-condition.

    ``frame_deg`` rotates the geometry into the text's own reading frame (see ``reading_frame_deg``);
    original boxes are restored before returning.
    """
    if frame_deg % 360:
        orig = {b.id: b.bbox for b in blocks}
        for b in blocks:
            b.bbox = _rot_bbox(b.bbox, frame_deg)
        if frame_deg % 180:
            page_w, page_h = page_h, page_w
        try:
            lay = order_page(blocks, page_w, page_h, page_no, cfg, skew_deg=skew_deg, frame_deg=0, _swap_lh=bool(frame_deg % 180))
        finally:
            for b in blocks:
                b.bbox = orig[b.id]
        return lay
    cfg = cfg or LayoutConfig()
    # 1. IoU de-duplication of duplicate text layers
    kept: list[Block] = []
    for b in sorted(blocks, key=lambda x: (x.bbox[1], x.bbox[0], x.id)):
        if b.kind == "text" and any(k.kind == "text" and iou(k.bbox, b.bbox) > cfg.dedup_iou and
                                    normalize_text(k.text) == normalize_text(b.text) for k in kept):
            continue
        kept.append(b)
    if not kept:
        return PageLayout(page_no, [], 0, 0, True, 0, skew_deg)
    # 2. regions by XY-cut
    heights = [(l.bbox[2] - l.bbox[0]) if _swap_lh else (l.bbox[3] - l.bbox[1]) for b in kept for l in b.lines] or [12.0]
    lh = statistics.median(heights)
    regions = xy_cut(kept, cfg.min_gap_line_factor * lh * 1.2, cfg.min_gap_line_factor * lh)
    for ri, reg in enumerate(regions):
        for b in reg:
            b.region = ri
    # 3. precedence graph with strengths
    scale = max(page_h, 1.0) / 10.0
    ids = [b.id for b in kept]
    by_id = {b.id: b for b in kept}
    weights: dict[tuple[int, int], float] = {}
    degraded = len(kept) > MAX_DENSE_EDGE_BLOCKS
    ranked = sorted(kept, key=lambda b: (b.region, b.bbox[1], b.bbox[0], b.id))
    for i, a in enumerate(ranked):
        horizon = ranked[i + 1: i + 1 + WINDOW_EDGES] if degraded else ranked[i + 1:]
        for b in horizon:
            if a.region != b.region:
                src, dst = (a, b) if a.region < b.region else (b, a)
            else:
                p = _precedes(a, b)
                if p is None:
                    continue
                src, dst = (a, b) if p else (b, a)
            weights[(src.id, dst.id)] = _strength(src, dst, cfg, scale)
    if not degraded:
        # also add the reverse geometric edge candidates that disagree with region order inside
        # a region, so genuine cycles surface and are broken explicitly (never silently ignored)
        for reg in regions:
            for a in reg:
                for b in reg:
                    if a.id < b.id:
                        p = _precedes(a, b)
                        q = _precedes(b, a)
                        if p and q:
                            weights.setdefault((a.id, b.id), _strength(a, b, cfg, scale))
                            weights.setdefault((b.id, a.id), _strength(b, a, cfg, scale))
    # 4. Rule 3: strict-DAG verification + deterministic order
    topo = topo_order_weighted(ids, weights, key=lambda v: (by_id[v].region, by_id[v].bbox[1], by_id[v].bbox[0]))
    ordered = [by_id[v] for v in topo.order]
    body = [b for b in kept if b.kind == "text"]
    gutters = column_gutters(body, page_w)
    labels = dbscan_1d([(b.bbox[0] + b.bbox[2]) / 2 for b in body if (b.bbox[2] - b.bbox[0]) < FULL_WIDTH_RATIO * page_w],
                       eps=max(2.5 * lh, 0.12 * page_w))
    return PageLayout(page_no, ordered, len(gutters) + 1, len(set(l for l in labels if l >= 0)), topo.acyclic_verified,
                      len(topo.removed_edges), skew_deg, topo.sccs_broken, degraded)


_PAGE_NO: Final = re.compile(r"^\W*(?:page\s+)?\d+(?:\s*(?:of|/)\s*\d+)?\W*$", re.I)


def _signature(text: str) -> str:
    return re.sub(r"\d+", "#", normalize_text(text).lower())


def _shingles(s: str, k: int = 3) -> set[str]:
    return {s[i:i + k] for i in range(max(1, len(s) - k + 1))}


def classify_running_blocks(pages: Sequence[Sequence[Block]], page_heights: Sequence[float], cfg: LayoutConfig | None = None) -> None:
    """Mark header/footer blocks in place (``kind`` = header|footer) via cross-page repetition."""
    cfg = cfg or LayoutConfig()
    cands: list[tuple[int, Block, str, str]] = []
    for pi, (blocks, ph) in enumerate(zip(pages, page_heights)):
        for b in blocks:
            if b.kind != "text":
                continue
            where = "header" if b.bbox[3] <= cfg.header_band * ph else "footer" if b.bbox[1] >= (1 - cfg.header_band) * ph else ""
            if where:
                cands.append((pi, b, where, _signature(b.text)))
    n_pages = len(pages)
    clusters: list[tuple[str, set[str], set[int]]] = []
    for pi, _, where, sig in cands:
        sh = _shingles(sig)
        for rep, rsh, pset in clusters:
            if len(sh & rsh) / max(1, len(sh | rsh)) >= 0.8:
                pset.add(pi)
                break
        else:
            clusters.append((sig, sh, {pi}))
    running = {rep for rep, rsh, pset in clusters if n_pages >= 3 and len(pset) / n_pages >= cfg.running_fraction}
    for pi, b, where, sig in cands:
        is_run = any(len(_shingles(sig) & _shingles(rep)) / max(1, len(_shingles(sig) | _shingles(rep))) >= 0.8 for rep in running)
        if is_run or _PAGE_NO.match(normalize_text(b.text)):
            b.kind = where
