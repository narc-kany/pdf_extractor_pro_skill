"""Deterministic Markdown renderer with an exact line / byte offset map.

Same input blocks -> byte-identical output. The *body* (everything after the frontmatter) is
rendered first; the frontmatter has a fixed byte/line size (``scripts.integrity.FRONTMATTER_*``)
so all offsets recorded here are directly valid in the final ``{doc_id}.md``.

Heading detection: a block is a heading when it is short (<= 200 chars, <= 3 lines) and its font
size exceeds the body median by >= 15 %, or it is entirely bold, single-line and <= 80 chars. Levels
are assigned by the rank of distinct font sizes (largest = H1, max H6).
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from typing import Final, Sequence

from features.layout_topology import Block, PageLayout
from features.table_reconstructor import TableResult, render_table, to_latex
from features.text_normalizer import md_escape_inline
from scripts.integrity import FRONTMATTER_BYTES, FRONTMATTER_LINES

__all__ = ["EmittedMarkdown", "HeadingInfo", "PageRange", "TableInfo", "EquationInfo", "emit_markdown", "assign_heading_levels"]

HEADING_RATIO: Final = 1.15


@dataclass
class HeadingInfo:
    title: str
    level: int
    line_start: int
    line_end: int
    byte_offset: int


@dataclass
class PageRange:
    page: int
    line_start: int
    line_end: int


@dataclass
class TableInfo:
    table: TableResult
    line_start: int
    line_end: int
    render_mode: str


@dataclass
class EquationInfo:
    equation_id: str
    page: int
    latex: str
    bbox: tuple[float, float, float, float]
    line_start: int
    line_end: int


@dataclass
class EmittedMarkdown:
    body: str
    headings: list[HeadingInfo] = field(default_factory=list)
    pages: list[PageRange] = field(default_factory=list)
    tables: list[TableInfo] = field(default_factory=list)
    equations: list[EquationInfo] = field(default_factory=list)
    block_lines: dict[int, tuple[int, int]] = field(default_factory=dict)
    line_kinds: dict[int, str] = field(default_factory=dict)

    def lines(self) -> list[str]:
        return self.body.split("\n")


def assign_heading_levels(layouts: Sequence[PageLayout]) -> dict[int, int]:
    """Map block id -> heading level (1..6) for heading-like blocks."""
    sizes: list[float] = []
    for lay in layouts:
        for b in lay.blocks:
            if b.kind == "text" and b.font_size > 0:
                sizes.extend([b.font_size] * max(1, len(b.text)))
    if not sizes:
        return {}
    body = statistics.median(sizes)
    cand: dict[int, float] = {}
    bold_ids: set[int] = set()
    for lay in layouts:
        for b in lay.blocks:
            if b.kind != "text" or not b.lines:
                continue
            t = b.text
            if len(t) > 200 or len(b.lines) > 3:
                continue
            if b.font_size >= HEADING_RATIO * body:
                cand[b.id] = round(b.font_size, 1)
            elif b.bold and len(b.lines) == 1 and len(t) <= 80:
                bold_ids.add(b.id)
    distinct = sorted(set(cand.values()), reverse=True)
    levels = {bid: min(6, distinct.index(sz) + 1) for bid, sz in cand.items()}
    low = min(6, len(distinct) + 1)
    for bid in bold_ids:
        levels[bid] = low
    return levels


def emit_markdown(layouts: Sequence[PageLayout], tables: dict[int, TableResult] | None = None) -> EmittedMarkdown:
    """Render ordered pages. ``tables`` maps block id -> TableResult for ``kind == 'table'`` blocks."""
    tables = tables or {}
    levels = assign_heading_levels(layouts)
    out = EmittedMarkdown(body="")
    lines: list[str] = []
    byte_pos = 0

    def push(text: str, kind: str = "text") -> tuple[int, int]:
        nonlocal byte_pos
        start = len(lines) + 1 + FRONTMATTER_LINES
        for ln in text.split("\n"):
            out.line_kinds[len(lines) + 1 + FRONTMATTER_LINES] = kind
            lines.append(ln)
            byte_pos += len(ln.encode("utf-8")) + 1
        return start, len(lines) + FRONTMATTER_LINES

    def blank() -> None:
        nonlocal byte_pos
        lines.append("")
        byte_pos += 1

    for lay in layouts:
        page_start = len(lines) + 1 + FRONTMATTER_LINES
        push(f"<!-- page {lay.page_no} -->", "marker")
        blank()
        for b in lay.blocks:
            if b.kind == "image":
                push(f"<!-- image page={lay.page_no} bbox={b.bbox[0]:.1f},{b.bbox[1]:.1f},{b.bbox[2]:.1f},{b.bbox[3]:.1f} -->", "marker")
                blank()
                continue
            if b.kind == "table" and b.id in tables:
                t = tables[b.id]
                tl, mode = render_table(t)
                s, e = push("\n".join(tl), "table")
                out.tables.append(TableInfo(t, s, e, mode))
                out.block_lines[b.id] = (s, e)
                blank()
                continue
            if b.kind == "equation":
                latex = str(b.payload)
                s, e = push("$$\n" + latex + "\n$$", "equation")
                out.equations.append(EquationInfo(f"eq-{lay.page_no}-{b.id}", lay.page_no, latex, b.bbox, s, e))
                out.block_lines[b.id] = (s, e)
                blank()
                continue
            text = b.text
            if not text.strip():
                continue
            if b.kind in ("header", "footer"):
                push(f"<!-- {b.kind} -->", "marker")
                s, e = push("> " + md_escape_inline(text), b.kind)
                out.block_lines[b.id] = (s, e)
                blank()
                continue
            lvl = levels.get(b.id)
            if lvl is not None and b.kind == "text":
                start_byte = byte_pos
                s, e = push("#" * lvl + " " + md_escape_inline(text), "heading")
                out.headings.append(HeadingInfo(text, lvl, s, e, FRONTMATTER_BYTES + start_byte))
            else:
                s, e = push(md_escape_inline(text), "footnote" if b.kind == "footnote" else "paragraph")
            out.block_lines[b.id] = (s, e)
            blank()
        page_end = max(page_start, len(lines) - 1 + FRONTMATTER_LINES)
        out.pages.append(PageRange(lay.page_no, page_start, page_end))
    out.body = "\n".join(lines).rstrip("\n") + "\n"
    return out
