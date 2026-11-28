"""Layout, DAG, table, equation and header/footer behaviour on synthetic PDFs."""
from __future__ import annotations

import pymupdf
import pytest

import fixtures_factory as ff
from features.layout_topology import Block, Line, Span, classify_running_blocks, extract_blocks, order_page, xy_cut
from features.table_reconstructor import detect_line_grids, detect_text_tables, is_equation_block, render_table, to_latex
from scripts.dag_compiler import (
    CyclicDependencyError, DagNode, DanglingDependencyError, DuplicateNodeError, break_cycles, compile_dag, is_acyclic,
    kahn_order, strongly_connected_components, topo_order_weighted,
)


def _block(i: int, bbox: tuple[float, float, float, float], text: str = "x", size: float = 10.0) -> Block:
    lines: list[Line] = []
    y = bbox[1]
    while y + 10.0 <= bbox[3] + 0.01:
        lb = (bbox[0], y, bbox[2], y + 10.0)
        lines.append(Line([Span(text, lb, size, "helv", 0, 0)], lb, lb[3], 0.0))
        y += 12.0
    return Block(i, 1, "text", bbox, lines)


def test_kahn_waves_and_critical_path() -> None:
    dag = compile_dag([DagNode("a", (), 1), DagNode("b", ("a",), 5), DagNode("c", ("a",), 1), DagNode("d", ("b", "c"), 1)])
    assert dag.waves == (("a",), ("b", "c"), ("d",))
    assert dag.critical_path == ("a", "b", "d") and dag.critical_cost_ms == 7


def test_dag_errors() -> None:
    with pytest.raises(DanglingDependencyError):
        compile_dag([DagNode("a", ("zz",))])
    with pytest.raises(DuplicateNodeError):
        compile_dag([DagNode("a"), DagNode("a")])
    with pytest.raises(CyclicDependencyError) as ei:
        compile_dag([DagNode("a", ("c",)), DagNode("b", ("a",)), DagNode("c", ("b",))])
    assert len(ei.value.cycle) >= 3


def test_scc_and_feedback_arcs_minimise_strength() -> None:
    v = [1, 2, 3, 4]
    sccs = strongly_connected_components(v, [(1, 2), (2, 3), (3, 1), (3, 4)])
    assert sorted(map(sorted, sccs)) == [[1, 2, 3], [4]]
    kept, removed, broken = break_cycles(v, {(1, 2): 0.9, (2, 3): 0.9, (3, 1): 0.05, (3, 4): 0.5})
    assert removed == [(3, 1)] and broken == 1 and is_acyclic(v, kept)
    assert kahn_order([1, 2, 3], [(1, 2), (2, 3), (3, 1)])[1], "plain Kahn reports the cycle"
    assert topo_order_weighted([1], {(1, 1): 1.0}).removed_edges == ((1, 1),), "self loops are removed"


def test_xy_cut_two_columns_with_title() -> None:
    blocks = [_block(0, (72, 60, 330, 90)), _block(1, (72, 120, 287, 200)), _block(2, (72, 220, 287, 300)),
              _block(3, (324, 120, 540, 200)), _block(4, (324, 220, 540, 300))]
    regions = xy_cut(blocks, 10.0, 8.0)
    assert [[b.id for b in r] for r in regions] == [[0], [1], [2], [3], [4]]
    lay = order_page(blocks, 612, 792, 1)
    assert [b.id for b in lay.blocks] == [0, 1, 2, 3, 4] and lay.acyclic_verified and lay.columns == 2


def test_order_page_is_deterministic_under_input_permutation() -> None:
    base = [_block(i, (72 + (i % 2) * 252, 100 + (i // 2) * 120, 287 + (i % 2) * 252, 180 + (i // 2) * 120)) for i in range(6)]
    first = [b.id for b in order_page(list(base), 612, 792, 1).blocks]
    shuffled = [base[i] for i in (5, 2, 0, 4, 1, 3)]
    assert [b.id for b in order_page(shuffled, 612, 792, 1).blocks] == first


def test_ruled_table_grid_and_merged_cells() -> None:
    doc = pymupdf.open(stream=ff.ruled_table().pdf, filetype="pdf")
    t = detect_line_grids(doc[0], 1)
    assert len(t) == 1 and (t[0].nrows, t[0].ncols) == (4, 3) and t[0].closed and not t[0].has_spans
    doc2 = pymupdf.open(stream=ff.merged_header_table().pdf, filetype="pdf")
    m = detect_line_grids(doc2[0], 1)[0]
    assert m.has_spans and any(c.colspan == 3 for c in m.cells)
    from features.table_reconstructor import fill_cell_text

    fill_cell_text(doc2[0], [m], set())
    lines, mode = render_table(m)
    assert mode == "html" and '<td colspan="3">Quarterly Summary</td>' in lines[1]


def test_ruleless_table_detected_and_prose_columns_rejected() -> None:
    doc = pymupdf.open(stream=ff.ruleless_table().pdf, filetype="pdf")
    tabs = detect_text_tables(doc[0], 1, [], set())
    assert len(tabs) == 1 and tabs[0].strategy == "text_alignment" and tabs[0].ncols == 3
    prose = pymupdf.open(stream=ff.two_column().pdf, filetype="pdf")
    assert detect_text_tables(prose[0], 1, [], set()) == [], "multi-column prose must never be read as a table"


def test_equation_detection_and_latex() -> None:
    doc = pymupdf.open(stream=ff.equation_page().pdf, filetype="pdf")
    blocks = extract_blocks(doc[0], 1, set())
    eqs = [b for b in blocks if is_equation_block(b)]
    assert len(eqs) == 1 and to_latex(eqs[0]) == "E = mc^{2}"
    assert not any(is_equation_block(b) for b in blocks if b not in eqs)


def test_running_header_footer_classification() -> None:
    doc = pymupdf.open(stream=ff.running_headers(5).pdf, filetype="pdf")
    pages = [extract_blocks(p, i + 1, set()) for i, p in enumerate(doc)]
    classify_running_blocks(pages, [p.rect.height for p in doc])
    for blocks in pages:
        kinds = [b.kind for b in blocks]
        assert kinds.count("header") == 1 and kinds.count("footer") == 1 and kinds.count("text") == 1
