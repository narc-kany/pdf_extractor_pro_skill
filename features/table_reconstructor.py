"""Tier-2 structural reconstruction: ruled tables, ruleless tables and equations.

Ruled tables (``line_grid``): horizontal / vertical segments are harvested from the page
drawings (lines, thin rectangles, rectangle borders), merged, grouped into connected
components by intersection, and turned into a cell grid. A shared cell edge that is not
covered by a segment (>= 90% coverage) means the two cells are *merged* (row/col span).
Grid closure = all four outer edges covered; open grids are reported.

Ruleless tables (``text_alignment``): consecutive text lines whose words split into >= 3
aligned segments, accepted only under strict criteria (fill >= 0.9, short cells) so multi-column
prose is never mistaken for a table.

Metrics: ``table_cell_recall`` / precision match ground-truth words to extracted tokens
cell-by-cell with the Hungarian algorithm (``scipy.optimize.linear_sum_assignment``).

Equations: a block is an equation when it is short, carries math fonts/symbols or sub/superscript
spans and a relation operator; ``to_latex`` maps Unicode math to LaTeX and baseline offsets to
``^{}`` / ``_{}``.
"""
from __future__ import annotations

import html
import re
import statistics
import unicodedata
from dataclasses import dataclass, field
from typing import Final, Sequence

import numpy as np
import pymupdf
from scipy.optimize import linear_sum_assignment

from features.layout_topology import Block, dbscan_1d
from features.text_normalizer import UNICODE_TO_LATEX, normalize_text
from features.security_sanitizer import char_key

__all__ = [
    "Cell", "TableResult", "detect_line_grids", "detect_text_tables", "fill_cell_text", "render_table",
    "table_recall", "is_equation_block", "to_latex",
]

BBox4 = tuple[float, float, float, float]
TOL: Final = 2.0
COVER: Final = 0.9


@dataclass
class Cell:
    r0: int
    c0: int
    r1: int
    c1: int
    bbox: BBox4
    text: str = ""

    @property
    def rowspan(self) -> int:
        return self.r1 - self.r0

    @property
    def colspan(self) -> int:
        return self.c1 - self.c0


@dataclass
class TableResult:
    bbox: BBox4
    nrows: int
    ncols: int
    cells: list[Cell]
    strategy: str
    closed: bool = True
    recall: float = 1.0
    precision: float = 1.0
    page: int = 0
    block_id: int = -1

    @property
    def has_spans(self) -> bool:
        return any(c.rowspan > 1 or c.colspan > 1 for c in self.cells)


# ---------------------------------------------------------------- ruled tables
def _merge_intervals(items: list[tuple[float, float, float]], tol: float) -> list[tuple[float, float, float]]:
    """items: (pos, a, b). Cluster pos within tol, merge touching [a, b] intervals."""
    items = sorted(items)
    out: list[tuple[float, float, float]] = []
    group: list[tuple[float, float, float]] = []

    def flush() -> None:
        if not group:
            return
        pos = sum(g[0] for g in group) / len(group)
        ivs = sorted((g[1], g[2]) for g in group)
        ca, cb = ivs[0]
        for a, b in ivs[1:]:
            if a <= cb + tol:
                cb = max(cb, b)
            else:
                out.append((pos, ca, cb))
                ca, cb = a, b
        out.append((pos, ca, cb))

    for it in items:
        if group and it[0] - group[-1][0] > tol:
            flush()
            group = []
        group.append(it)
    flush()
    return out


def _segments(page: pymupdf.Page) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]]:
    hs: list[tuple[float, float, float]] = []
    vs: list[tuple[float, float, float]] = []

    def add_line(x0: float, y0: float, x1: float, y1: float) -> None:
        if abs(y1 - y0) <= 1.0 and abs(x1 - x0) > 3:
            hs.append(((y0 + y1) / 2, min(x0, x1), max(x0, x1)))
        elif abs(x1 - x0) <= 1.0 and abs(y1 - y0) > 3:
            vs.append(((x0 + x1) / 2, min(y0, y1), max(y0, y1)))

    for d in page.get_drawings():
        stroked = d.get("color") is not None
        filled = d.get("fill") is not None
        for it in d["items"]:
            if it[0] == "l":
                if stroked:
                    add_line(it[1].x, it[1].y, it[2].x, it[2].y)
            elif it[0] == "re" or it[0] == "qu":
                r = it[1] if it[0] == "re" else it[1].rect
                if r.width <= 1.5 and r.height > 3 and (filled or stroked):
                    add_line((r.x0 + r.x1) / 2, r.y0, (r.x0 + r.x1) / 2, r.y1)
                elif r.height <= 1.5 and r.width > 3 and (filled or stroked):
                    add_line(r.x0, (r.y0 + r.y1) / 2, r.x1, (r.y0 + r.y1) / 2)
                elif stroked and r.width > 3 and r.height > 3:
                    add_line(r.x0, r.y0, r.x1, r.y0)
                    add_line(r.x0, r.y1, r.x1, r.y1)
                    add_line(r.x0, r.y0, r.x0, r.y1)
                    add_line(r.x1, r.y0, r.x1, r.y1)
    return _merge_intervals(hs, TOL), _merge_intervals(vs, TOL)


def _cluster(values: Sequence[float], tol: float) -> list[float]:
    out: list[list[float]] = []
    for v in sorted(values):
        if out and v - out[-1][-1] <= tol:
            out[-1].append(v)
        else:
            out.append([v])
    return [sum(g) / len(g) for g in out]


def _covered(segs: Sequence[tuple[float, float, float]], pos: float, a: float, b: float) -> bool:
    """Is the edge at ``pos`` spanning [a, b] covered by segments (>= 90%)?"""
    spans = sorted((s[1], s[2]) for s in segs if abs(s[0] - pos) <= TOL + 0.5)
    covered = 0.0
    cur = a
    for s0, s1 in spans:
        lo, hi = max(s0, cur), min(s1, b)
        if hi > lo:
            covered += hi - lo
            cur = hi
    return covered >= COVER * (b - a)


def detect_line_grids(page: pymupdf.Page, page_no: int) -> list[TableResult]:
    """Detect ruled tables (cell geometry only; text is filled by :func:`fill_cell_text`)."""
    hs, vs = _segments(page)
    nodes = [("h", i) for i in range(len(hs))] + [("v", i) for i in range(len(vs))]
    parent = {n: n for n in nodes}

    def find(n: tuple[str, int]) -> tuple[str, int]:
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    for i, (y, xa, xb) in enumerate(hs):
        for j, (x, ya, yb) in enumerate(vs):
            if xa - TOL <= x <= xb + TOL and ya - TOL <= y <= yb + TOL:
                parent[find(("h", i))] = find(("v", j))
    comps: dict[tuple[str, int], list[tuple[str, int]]] = {}
    for n in nodes:
        comps.setdefault(find(n), []).append(n)
    tables: list[TableResult] = []
    for comp in comps.values():
        ch = [hs[i] for k, i in comp if k == "h"]
        cv = [vs[i] for k, i in comp if k == "v"]
        if len(ch) < 2 or len(cv) < 2:
            continue
        xs = _cluster([v[0] for v in cv], TOL)
        ys = _cluster([h[0] for h in ch], TOL)
        if len(xs) < 2 or len(ys) < 2:
            continue
        nr, nc = len(ys) - 1, len(xs) - 1
        uf = list(range(nr * nc))

        def uf_find(a: int) -> int:
            while uf[a] != a:
                uf[a] = uf[uf[a]]
                a = uf[a]
            return a

        for i in range(nr):
            for j in range(nc):
                if j + 1 < nc and not _covered(cv, xs[j + 1], ys[i], ys[i + 1]):
                    uf[uf_find(i * nc + j)] = uf_find(i * nc + j + 1)
                if i + 1 < nr and not _covered(ch, ys[i + 1], xs[j], xs[j + 1]):
                    uf[uf_find(i * nc + j)] = uf_find((i + 1) * nc + j)
        groups: dict[int, list[int]] = {}
        for k in range(nr * nc):
            groups.setdefault(uf_find(k), []).append(k)
        cells: list[Cell] = []
        for members in groups.values():
            rs = [m // nc for m in members]
            cs = [m % nc for m in members]
            r0, r1, c0, c1 = min(rs), max(rs) + 1, min(cs), max(cs) + 1
            if (r1 - r0) * (c1 - c0) != len(members):
                for m in members:
                    cells.append(Cell(m // nc, m % nc, m // nc + 1, m % nc + 1, (xs[m % nc], ys[m // nc], xs[m % nc + 1], ys[m // nc + 1])))
            else:
                cells.append(Cell(r0, c0, r1, c1, (xs[c0], ys[r0], xs[c1], ys[r1])))
        cells.sort(key=lambda c: (c.r0, c.c0))
        closed = (_covered(ch, ys[0], xs[0], xs[-1]) and _covered(ch, ys[-1], xs[0], xs[-1])
                  and _covered(cv, xs[0], ys[0], ys[-1]) and _covered(cv, xs[-1], ys[0], ys[-1]))
        tables.append(TableResult((xs[0], ys[0], xs[-1], ys[-1]), nr, nc, cells, "line_grid", closed, page=page_no))
    tables.sort(key=lambda t: (t.bbox[1], t.bbox[0]))
    return tables


# ---------------------------------------------------------------- ruleless tables
def detect_text_tables(page: pymupdf.Page, page_no: int, taken: Sequence[BBox4], hidden_keys: set[tuple[str, int, int]]) -> list[TableResult]:
    """Aligned-column tables without ruling lines (strict acceptance)."""
    words: list[tuple[float, float, float, float, str]] = []
    for rb in page.get_text("rawdict")["blocks"]:
        if rb["type"] != 0:
            continue
        for rl in rb["lines"]:
            cur: list[dict[str, object]] = []
            for rs in rl["spans"]:
                for c in rs["chars"]:
                    if char_key(c["c"], c["origin"]) in hidden_keys:
                        continue
                    if c["c"].isspace():
                        if cur:
                            words.append(_mk_word(cur))
                            cur = []
                    else:
                        cur.append(c)
            if cur:
                words.append(_mk_word(cur))
    words = [w for w in words if not any(t[0] <= (w[0] + w[2]) / 2 <= t[2] and t[1] <= (w[1] + w[3]) / 2 <= t[3] for t in taken)]
    if len(words) < 9:
        return []
    mh = statistics.median(w[3] - w[1] for w in words)
    rows: list[list[tuple[float, float, float, float, str]]] = []
    for w in sorted(words, key=lambda w: ((w[1] + w[3]) / 2, w[0])):
        cy = (w[1] + w[3]) / 2
        if rows and abs(cy - statistics.mean((r[1] + r[3]) / 2 for r in rows[-1])) <= 0.5 * mh:
            rows[-1].append(w)
        else:
            rows.append([w])
    seg_rows: list[list[tuple[float, float, str]]] = []
    for r in rows:
        r.sort(key=lambda w: w[0])
        segs: list[list[tuple[float, float, str]]] = [[(r[0][0], r[0][2], r[0][4])]]
        for w in r[1:]:
            if w[0] - segs[-1][-1][1] > 0.7 * mh:
                segs.append([(w[0], w[2], w[4])])
            else:
                segs[-1].append((w[0], w[2], w[4]))
        seg_rows.append([(s[0][0], s[-1][1], " ".join(t[2] for t in s)) for s in segs])
    tables: list[TableResult] = []
    i = 0
    while i < len(rows):
        j = i
        while j < len(rows) and len(seg_rows[j]) >= 3 and (j == i or (rows[j][0][1] - rows[j - 1][0][3]) <= 2.5 * mh):
            j += 1
        if j - i >= 3:
            cand = seg_rows[i:j]
            starts = [s[0] for row in cand for s in row]
            labels = dbscan_1d(starts, eps=8.0)
            k = len(set(labels))
            cells_text = [s[2] for row in cand for s in row]
            fill = len(cells_text) / float(len(cand) * k) if k else 0
            median_words = statistics.median(len(t.split()) for t in cells_text)
            if 3 <= k <= 12 and fill >= 0.9 and median_words <= 3 and statistics.mean(len(t) for t in cells_text) <= 24:
                anchors = sorted(statistics.mean(v for v, l in zip(starts, labels) if l == lab) for lab in set(labels))
                col_edges = [min(r[0] for rr in rows[i:j] for r in rr) - 2.0]
                col_edges += [(anchors[a] + anchors[a + 1]) / 2 for a in range(len(anchors) - 1)]
                col_edges.append(max(r[2] for rr in rows[i:j] for r in rr) + 2.0)
                row_edges = [rows[i][0][1] - 2.0]
                for a in range(i, j - 1):
                    row_edges.append((max(w[3] for w in rows[a]) + min(w[1] for w in rows[a + 1])) / 2)
                row_edges.append(max(w[3] for w in rows[j - 1]) + 2.0)
                bbox = (col_edges[0], row_edges[0], col_edges[-1], row_edges[-1])
                if not any(t[0] < bbox[2] and t[2] > bbox[0] and t[1] < bbox[3] and t[3] > bbox[1] for t in taken):
                    cells = [Cell(r, c, r + 1, c + 1, (col_edges[c], row_edges[r], col_edges[c + 1], row_edges[r + 1]))
                             for r in range(len(row_edges) - 1) for c in range(len(col_edges) - 1)]
                    tables.append(TableResult(bbox, len(row_edges) - 1, len(col_edges) - 1, cells, "text_alignment", True, page=page_no))
        i = max(j, i + 1)
    return tables


def _mk_word(chars: list[dict[str, object]]) -> tuple[float, float, float, float, str]:
    r = pymupdf.Rect(chars[0]["bbox"])  # type: ignore[arg-type]
    for c in chars[1:]:
        r |= pymupdf.Rect(c["bbox"])  # type: ignore[arg-type]
    return (r.x0, r.y0, r.x1, r.y1, "".join(str(c["c"]) for c in chars))


# ---------------------------------------------------------------- cell text + rendering
def fill_cell_text(page: pymupdf.Page, tables: Sequence[TableResult], hidden_keys: set[tuple[str, int, int]]) -> None:
    """Assign every non-hidden character inside a table bbox to its (nearest) cell, in reading order."""
    if not tables:
        return
    per_cell: dict[tuple[int, int], list[tuple[float, float, str]]] = {}
    cell_of: dict[tuple[int, int], Cell] = {}
    for ti, t in enumerate(tables):
        for ci, c in enumerate(t.cells):
            cell_of[(ti, ci)] = c
    for rb in page.get_text("rawdict")["blocks"]:
        if rb["type"] != 0:
            continue
        for rl in rb["lines"]:
            buckets: dict[tuple[int, int], list[str]] = {}
            pos: dict[tuple[int, int], tuple[float, float]] = {}
            for rs in rl["spans"]:
                for ch in rs["chars"]:
                    if char_key(ch["c"], ch["origin"]) in hidden_keys:
                        continue
                    b = ch["bbox"]
                    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
                    for ti, t in enumerate(tables):
                        tb = t.bbox
                        if tb[0] - 3 <= cx <= tb[2] + 3 and tb[1] - 3 <= cy <= tb[3] + 3:
                            best = min(range(len(t.cells)), key=lambda k: _dist(t.cells[k].bbox, cx, cy))
                            key = (ti, best)
                            buckets.setdefault(key, []).append(ch["c"])
                            pos.setdefault(key, (round(cy), b[0]))
                            break
            for key, chars in buckets.items():
                per_cell.setdefault(key, []).append((pos[key][0], pos[key][1], "".join(chars)))
    for key, parts in per_cell.items():
        parts.sort()
        cell_of[key].text = " ".join(p[2].strip() for p in parts if p[2].strip())


def _dist(bb: BBox4, cx: float, cy: float) -> float:
    dx = max(bb[0] - cx, 0.0, cx - bb[2])
    dy = max(bb[1] - cy, 0.0, cy - bb[3])
    return dx * dx + dy * dy


def _cell_md(text: str) -> str:
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ") or " "


def render_table(t: TableResult) -> tuple[list[str], str]:
    """Lines of Markdown for a table + render mode ('gfm' | 'html')."""
    if t.has_spans:
        lines = ["<table>"]
        for r in range(t.nrows):
            row = sorted((c for c in t.cells if c.r0 == r), key=lambda c: c.c0)
            tds = []
            for c in row:
                attrs = (f' colspan="{c.colspan}"' if c.colspan > 1 else "") + (f' rowspan="{c.rowspan}"' if c.rowspan > 1 else "")
                tds.append(f"<td{attrs}>{html.escape(c.text, quote=False)}</td>")
            lines.append("<tr>" + "".join(tds) + "</tr>")
        lines.append("</table>")
        return lines, "html"
    grid = [[" " for _ in range(t.ncols)] for _ in range(t.nrows)]
    for c in t.cells:
        grid[c.r0][c.c0] = _cell_md(c.text)
    lines = ["| " + " | ".join(grid[0]) + " |", "| " + " | ".join("---" for _ in range(t.ncols)) + " |"]
    lines += ["| " + " | ".join(row) + " |" for row in grid[1:]]
    return lines, "gfm"


# ---------------------------------------------------------------- metrics
def table_recall(t: TableResult, words: Sequence[tuple[float, float, float, float, str]]) -> tuple[float, float]:
    """Word-level (recall, precision) of the extracted cells; Hungarian matching per cell."""
    bb = t.bbox
    gt = [w for w in words if bb[0] - 1 <= (w[0] + w[2]) / 2 <= bb[2] + 1 and bb[1] - 1 <= (w[1] + w[3]) / 2 <= bb[3] + 1]
    if not gt:
        return 1.0, 1.0
    matched = 0
    n_tokens = 0
    for c in t.cells:
        toks = [normalize_text(x) for x in c.text.split()]
        n_tokens += len(toks)
        in_cell = [normalize_text(w[4]) for w in gt if c.bbox[0] <= (w[0] + w[2]) / 2 <= c.bbox[2] and c.bbox[1] <= (w[1] + w[3]) / 2 <= c.bbox[3]]
        if not toks or not in_cell:
            continue
        cost = np.array([[0.0 if a == b else 1.0 for b in toks] for a in in_cell])
        ri, ci = linear_sum_assignment(cost)
        matched += int(sum(1 for r, k in zip(ri, ci) if cost[r, k] == 0.0))
    return matched / len(gt), (matched / n_tokens if n_tokens else 1.0)


# ---------------------------------------------------------------- equations
_MATH_FONT: Final = re.compile(r"(math|cmmi|cmsy|cmex|cmr|symbol|stix|euler)", re.I)
_RELATION: Final = re.compile(r"[=\u2264\u2265\u2260\u2248\u2261\u221d\u2208\u2192\u21d2<>]")
_LATEX_SPECIAL: Final = {"%": "\\%", "#": "\\#", "&": "\\&", "$": "\\$"}


def _script_spans(block: Block) -> bool:
    for line in block.lines:
        sizes = [s.size for s in line.spans if s.text.strip()]
        if not sizes:
            continue
        top = max(sizes)
        main_centers = [(s.bbox[1] + s.bbox[3]) / 2 for s in line.spans if s.size >= 0.9 * top and s.text.strip()]
        if not main_centers:
            continue
        mc = statistics.mean(main_centers)
        for s in line.spans:
            if s.text.strip() and s.size < 0.85 * top and abs((s.bbox[1] + s.bbox[3]) / 2 - mc) > 0.12 * top:
                return True
    return False


def is_equation_block(block: Block) -> bool:
    if block.kind != "text" or not block.lines or len(block.lines) > 3:
        return False
    text = block.text
    if not text.strip() or len(text) > 200:
        return False
    has_font = any(_MATH_FONT.search(s.font) for l in block.lines for s in l.spans)
    n_uni = sum(1 for ch in text if ch in UNICODE_TO_LATEX or (ord(ch) > 127 and unicodedata.category(ch) == "Sm"))
    words = len(text.split())
    if has_font and (n_uni or _RELATION.search(text)):
        return True
    return bool((_script_spans(block) or n_uni >= 1) and _RELATION.search(text) and words <= 8 and len(text) <= 120)


def to_latex(block: Block) -> str:
    """Unicode math -> LaTeX; baseline offsets -> ``^{}`` / ``_{}``."""
    parts: list[str] = []
    for line in block.lines:
        sizes = [s.size for s in line.spans if s.text.strip()]
        top = max(sizes) if sizes else 0.0
        main = [(s.bbox[1] + s.bbox[3]) / 2 for s in line.spans if s.size >= 0.9 * top and s.text.strip()]
        mc = statistics.mean(main) if main else 0.0
        for s in line.spans:
            body = "".join(UNICODE_TO_LATEX.get(ch, _LATEX_SPECIAL.get(ch, ch)) + (" " if ch in UNICODE_TO_LATEX else "") for ch in s.text)
            body = body.strip()
            if not body:
                continue
            center = (s.bbox[1] + s.bbox[3]) / 2
            if top and s.size < 0.85 * top and abs(center - mc) > 0.12 * top:
                parts.append(("^{" if center < mc else "_{") + body + "}")
            else:
                parts.append(body)
        parts.append(" ")
    out = ""
    for p in parts:
        if p == " " or p.startswith(("^{", "_{")):
            out += p
        else:
            out += (" " if out and not out.endswith(" ") else "") + p
    return re.sub(r"\s+", " ", out).strip()
