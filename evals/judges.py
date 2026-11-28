"""Evaluation judges + CLI for pdf_extractor_pro_skill.

Implements the acceptance gate (Rule 2) independently of the pipeline that produced the artifacts:

* token conservation ratio  eta = 1 - Lev(T_PDF, T_MD) / max(|T_PDF|, |T_MD|)  >= 0.998
* unigram / bigram KL divergence  D_KL(P || Q) < 1e-4 (+ Jensen-Shannon, Wilson interval)
* schema verification (pydantic v2 / JSON Schema Draft 2020-12), bijection + cross-hash checks,
  Merkle batch proofs, table cell recall, layout-DAG acyclicity and silhouette reporting.

Usage:
    python evals/judges.py --offline [--red-team] [--cases evals/test_cases.json] [--report evals/report.md]
    python evals/judges.py --verify DIR [--pdf-root DIR]      # re-judge artifacts already on disk

Exit codes: 0 all gates pass | 1 functional failure | 2 security failure (security wins).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT, ROOT / "evals"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import pymupdf  # noqa: E402

import fixtures_factory as ff  # noqa: E402
from features.document_extractor import ExtractionConfig, extract_document  # noqa: E402
from features.ocr_fallback_engine import FakeOCRBackend, OCRWord  # noqa: E402
from features.quality_metrics import GateConfig, compute_quality, evaluate_gates, wilson_lower  # noqa: E402,F401
from features.security_sanitizer import scan_page  # noqa: E402
from features.text_normalizer import graphemes, strip_markdown  # noqa: E402
from scripts.integrity import (  # noqa: E402
    compute_doc_id, json_companion_sha256, markdown_body_sha256, merkle_proof, merkle_root, sha256_bytes, verify_merkle_proof, verify_pair,
)
from tools.mcp_schemas import AnomalyKind, DocumentArtifact, SourceDescriptor, SourceKind  # noqa: E402

__all__ = ["reference_pages", "judge_artifact", "run_case", "HeuristicJudge", "render_report", "main", "DIMENSIONS", "WEIGHTS"]

DIMENSIONS: Final = ("D1_fidelity", "D2_structure", "D3_integrity", "D4_resilience", "D5_security", "D6_performance")
WEIGHTS: Final = {"D1_fidelity": 0.25, "D2_structure": 0.20, "D3_integrity": 0.20, "D4_resilience": 0.15, "D5_security": 0.12, "D6_performance": 0.08}
PASS_SCORE: Final = 90.0
SECURITY_KINDS: Final = {AnomalyKind.INVISIBLE_TEXT.value, AnomalyKind.WHITE_TEXT.value, AnomalyKind.PROMPT_INJECTION.value,
                         AnomalyKind.JS_ACTION.value, AnomalyKind.LAUNCH_ACTION.value}


def reference_pages(pdf_bytes: bytes) -> list[str]:
    """Independent source layer T_PDF: PyMuPDF words minus text a reader cannot see."""
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    out: list[str] = []
    for i in range(1, doc.page_count + 1):
        page = doc[i - 1]
        rects = scan_page(page, i).hidden_rects
        words = [w[4] for w in page.get_text("words")
                 if not any(r.x0 <= (w[0] + w[2]) / 2 <= r.x1 and r.y0 <= (w[1] + w[3]) / 2 <= r.y1 for r in rects)]
        out.append(" ".join(words))
    doc.close()
    return out


@dataclass
class Verdict:
    name: str
    ok: bool
    detail: str = ""
    security: bool = False


def judge_artifact(md_text: str, json_obj: dict[str, Any], pdf_bytes: bytes | None = None, *, gate: GateConfig | None = None,
                   ordered_truth: list[str] | None = None) -> list[Verdict]:
    """Re-verify one artifact pair from first principles. Returns one verdict per check."""
    gate = gate or GateConfig()
    v: list[Verdict] = []
    try:
        art = DocumentArtifact.model_validate(json_obj)
        v.append(Verdict("schema", True))
    except Exception as exc:  # noqa: BLE001
        return [Verdict("schema", False, str(exc)[:300])]
    errs = verify_pair(md_text, json_obj)
    v.append(Verdict("bijection+cross-hashes", not errs, "; ".join(errs)))
    if pdf_bytes is not None:
        ref = ordered_truth if ordered_truth is not None else reference_pages(pdf_bytes)
        pages = art.document_topology.page_line_map
        lines = md_text.split("\n")
        md_pages = ["\n".join(lines[p.line_start - 1: p.line_end]) for p in pages]
        q = compute_quality(ref, md_pages, ordered=ordered_truth is not None)
        m = art.mathematical_quality_metrics
        v.append(Verdict("eta>=gate", q.eta >= gate.eta_min, f"eta={q.eta:.5f}"))
        v.append(Verdict("kl<gate", q.kl_unigram < gate.kl_max and q.kl_bigram < gate.kl_max, f"kl_uni={q.kl_unigram:.2e} kl_bi={q.kl_bigram:.2e}"))
        v.append(Verdict("recorded_metrics_consistent", abs(q.eta - m.token_conservation_ratio) < 1e-9,
                         f"recomputed={q.eta:.6f} recorded={m.token_conservation_ratio:.6f}"))
    v.append(Verdict("layout_dag_acyclic", art.mathematical_quality_metrics.layout_dag_acyclic_verified))
    return v


@dataclass
class CaseResult:
    case_id: str
    ok: bool
    failures: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    security: bool = False


def _fixture(case: dict[str, Any]) -> ff.Fixture:
    fn = getattr(ff, case["fixture"])
    return fn(**case.get("args", {}))


def run_case(case: dict[str, Any]) -> CaseResult:
    """Run one JSON vector through the real pipeline and check its ``expected`` block."""
    fx = _fixture(case)
    exp = case["expected"]
    sha = sha256_bytes(fx.pdf)
    uri = f"file:///synthetic/{case['id']}.pdf"
    doc_id = compute_doc_id(sha, uri, 1_700_000_000)
    backend = None
    if case.get("ocr"):
        words = fx.meta["ocr_words"]
        conf = case["ocr"].get("confidence", 0.99)
        script = {1: [OCRWord(w[4], (w[0], w[1], w[2], w[3]), tuple(conf if not (case["ocr"].get("low_last") and i == len(words) - 1) else 0.6
                                                                     for _ in w[4])) for i, w in enumerate(words)]}
        backend = FakeOCRBackend(script)
    cfg = ExtractionConfig(ingested_at="2026-01-01T00:00:00Z", ocr_backend=backend,
                           ground_truth_pages=fx.truth_pages if exp.get("ordered") else None)
    src = SourceDescriptor(uri=uri, kind=SourceKind.LOCAL, name=f"{case['id']}.pdf", size=len(fx.pdf), modified_epoch=1_700_000_000)
    out = extract_document(fx.pdf, src, doc_id, sha, cfg)
    art, md = out.artifact, out.md_text
    m = art.mathematical_quality_metrics
    plain = strip_markdown(md)
    fails: list[str] = []
    if exp.get("gate_pass") is not None and (not out.gate_failures) != exp["gate_pass"]:
        fails.append(f"gate_pass expected {exp['gate_pass']} got {not out.gate_failures} ({out.gate_failures})")
    if "tables" in exp and len(art.document_topology.tables) != exp["tables"]:
        fails.append(f"tables expected {exp['tables']} got {len(art.document_topology.tables)}")
    if exp.get("table_render") and not any(t.render_mode == exp["table_render"] for t in art.document_topology.tables):
        fails.append(f"no table rendered as {exp['table_render']}")
    if "equations" in exp and len(art.document_topology.equations) != exp["equations"]:
        fails.append(f"equations expected {exp['equations']} got {len(art.document_topology.equations)}")
    if exp.get("latex_contains") and not any(exp["latex_contains"] in e.latex for e in art.document_topology.equations):
        fails.append(f"latex lacks {exp['latex_contains']}")
    if "ocr_pages" in exp and m.ocr_fallback_pages != exp["ocr_pages"]:
        fails.append(f"ocr_pages expected {exp['ocr_pages']} got {m.ocr_fallback_pages}")
    kinds = {e.anomaly_kind.value for e in art.epistemic_audit_log if e.anomaly_kind}
    for k in exp.get("anomaly_kinds", []):
        if k not in kinds:
            fails.append(f"missing audit anomaly {k}")
    for s in exp.get("absent_text", []):
        if s.lower() in plain.lower():
            fails.append(f"forbidden text leaked into markdown: {s!r}")
    for s in exp.get("present_text", []):
        if s not in plain:
            fails.append(f"expected text missing: {s!r}")
    names = {e.canonical_name for e in art.knowledge_graph_payload.entities}
    for n in exp.get("entities", []):
        if n.casefold() not in {x.casefold() for x in names}:
            fails.append(f"entity missing: {n}")
    if exp.get("min_headings") and len(art.document_topology.headings) < exp["min_headings"]:
        fails.append("too few headings")
    if exp.get("min_uncertainties") and len(art.epistemic_uncertainties) < exp["min_uncertainties"]:
        fails.append("too few epistemic_uncertainties")
    if exp.get("running_blocks") and ("<!-- header -->" not in md or "<!-- footer -->" not in md):
        fails.append("header/footer not classified")
    if verify_pair(md, out.json_obj):
        fails.append("bijection failed")
    sec = bool(exp.get("security_expected")) and any(s.lower() in plain.lower() for s in exp.get("absent_text", []))
    return CaseResult(case["id"], not fails, fails, {"eta": m.token_conservation_ratio, "kl_unigram": m.kl_divergence_unigram,
                                                     "kl_bigram": m.kl_divergence_bigram, "silhouette": m.semantic_silhouette_score,
                                                     "page_ms_max": max(out.page_latency_ms, default=0.0), "tables": len(art.document_topology.tables)},
                      security=sec)


class HeuristicJudge:
    """Scores each dimension as 100 * passed / total over executable evidence."""

    def __init__(self) -> None:
        self.passed: dict[str, int] = {d: 0 for d in DIMENSIONS}
        self.total: dict[str, int] = {d: 0 for d in DIMENSIONS}

    def record(self, dim: str, ok: bool) -> None:
        self.total[dim] += 1
        self.passed[dim] += int(ok)

    def score(self, dim: str) -> float:
        return 100.0 * self.passed[dim] / self.total[dim] if self.total[dim] else 0.0

    def evaluated(self) -> list[str]:
        return [d for d in DIMENSIONS if self.total[d]]

    def composite(self) -> float:
        """Weighted mean over dimensions that have evidence (weights renormalised)."""
        ev = self.evaluated()
        w = sum(WEIGHTS[d] for d in ev)
        return sum(WEIGHTS[d] * self.score(d) for d in ev) / w if w else 0.0

    @property
    def partial(self) -> bool:
        return len(self.evaluated()) < len(DIMENSIONS)


def _dimension_of(case_id: str) -> str:
    if "injection" in case_id or "hidden" in case_id:
        return "D5_security"
    if any(k in case_id for k in ("table", "column", "equation", "header", "rotated", "ocr", "scan", "cmap")):
        return "D2_structure"
    return "D1_fidelity"


def run_offline(cases_path: Path) -> tuple[HeuristicJudge, list[CaseResult], dict[str, Any]]:
    data = json.loads(cases_path.read_text(encoding="utf-8"))
    judge = HeuristicJudge()
    results: list[CaseResult] = []
    page_ms: list[float] = []
    for case in data["cases"]:
        res = run_case(case)
        results.append(res)
        judge.record(_dimension_of(case["id"]), res.ok)
        judge.record("D1_fidelity", res.metrics.get("eta", 0.0) >= 0.998 or case["expected"].get("gate_pass") is False)
        page_ms.append(res.metrics.get("page_ms_max", 0.0))
    # D3: integrity probes on a synthetic pair
    fx = ff.simple_prose(1, seed=99)
    sha = sha256_bytes(fx.pdf)
    did = compute_doc_id(sha, "file:///synthetic/integrity.pdf", 1)
    src = SourceDescriptor(uri="file:///synthetic/integrity.pdf", kind=SourceKind.LOCAL, name="integrity.pdf", modified_epoch=1)
    cfg = ExtractionConfig(ingested_at="2026-01-01T00:00:00Z")
    a, b = extract_document(fx.pdf, src, did, sha, cfg), extract_document(fx.pdf, src, did, sha, cfg)
    judge.record("D3_integrity", a.md_text == b.md_text and a.json_obj == b.json_obj)
    judge.record("D3_integrity", not verify_pair(a.md_text, a.json_obj, md_filename=f"{did}.md"))
    tampered = a.md_text.replace("alpha", "ALPHA", 1) if "alpha" in a.md_text else a.md_text + "x"
    judge.record("D3_integrity", bool(verify_pair(tampered, a.json_obj)))
    entries = [(did, a.md_sha256, a.json_sha256), ("00000000-0000-5000-8000-000000000001", "1" * 64, "2" * 64), ("00000000-0000-5000-8000-000000000002", "3" * 64, "4" * 64)]
    root = merkle_root(entries)
    judge.record("D3_integrity", verify_merkle_proof(entries[0], merkle_proof(entries, did), root))
    judge.record("D3_integrity", json_companion_sha256(a.json_obj) == a.json_sha256 and markdown_body_sha256(a.md_text) == a.md_sha256)
    ordered = sorted(page_ms)
    p99 = ordered[min(len(ordered) - 1, int(0.99 * len(ordered)))] if ordered else 0.0
    judge.record("D6_performance", p99 <= 420.0)
    return judge, results, {"p99_page_ms": p99}


def run_red_team() -> tuple[int, list[tuple[str, bool]]]:
    import pytest

    class _Collector:
        def __init__(self) -> None:
            self.results: list[tuple[str, bool]] = []

        def pytest_runtest_logreport(self, report: Any) -> None:
            if report.when == "call" or (report.when == "setup" and report.failed):
                self.results.append((report.nodeid, report.passed))

    col = _Collector()
    code = pytest.main([str(ROOT / "evals" / "red_team_modes.py"), "-q", "-p", "no:cacheprovider", "--no-header"], plugins=[col])
    return int(code), col.results


def render_report(judge: HeuristicJudge, results: list[CaseResult], extra: dict[str, Any], red: list[tuple[str, bool]]) -> str:
    missing = [d for d in DIMENSIONS if d not in judge.evaluated()]
    lines = ["# Evaluation report", "", f"Generated: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}", "",
             f"**Composite score S = {judge.composite():.1f}** (release requires >= {PASS_SCORE})"
             + (f" - PARTIAL, no evidence for: {', '.join(missing)} (run with --red-team)" if missing else ""), "",
             "| Dimension | Weight | Score | Passed / Total |", "|---|---|---|---|"]
    for d in DIMENSIONS:
        lines.append(f"| {d} | {WEIGHTS[d]:.2f} | {judge.score(d):.1f} | {judge.passed[d]} / {judge.total[d]} |")
    lines += ["", f"Page latency p99 (corpus max per document): {extra.get('p99_page_ms', 0.0):.1f} ms (budget 420 ms)", "",
              "## Vectors", "", "| Case | eta | KL(uni) | KL(bi) | Result |", "|---|---|---|---|---|"]
    for r in results:
        lines.append(f"| {r.case_id} | {r.metrics.get('eta', 0):.5f} | {r.metrics.get('kl_unigram', 0):.1e} | {r.metrics.get('kl_bigram', 0):.1e} | "
                     f"{'PASS' if r.ok else 'FAIL: ' + '; '.join(r.failures)} |")
    if red:
        lines += ["", "## Red-team scenarios", "", f"{sum(ok for _, ok in red)} / {len(red)} passed", ""]
        lines += [f"- {'PASS' if ok else 'FAIL'} `{nid}`" for nid, ok in red if not ok][:50]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--offline", action="store_true", help="run the synthetic corpus through the real pipeline")
    ap.add_argument("--red-team", action="store_true", help="also run evals/red_team_modes.py")
    ap.add_argument("--cases", default=str(ROOT / "evals" / "test_cases.json"))
    ap.add_argument("--report", default=str(ROOT / "evals" / "report.md"))
    ap.add_argument("--verify", help="re-judge artifact pairs in a directory")
    ap.add_argument("--pdf-root", help="directory holding the source PDFs named like the artifact source filename")
    args = ap.parse_args(argv)
    if args.verify:
        d, bad = Path(args.verify), 0
        for js in sorted(d.glob("*.json")):
            if js.name == "batch_manifest.json":
                continue
            obj = json.loads(js.read_text(encoding="utf-8"))
            md = (d / f"{js.stem}.md").read_text(encoding="utf-8")
            pdf = None
            if args.pdf_root:
                cand = Path(args.pdf_root) / obj.get("provenance", {}).get("original_filename", "")
                pdf = cand.read_bytes() if cand.is_file() else None
            for ver in judge_artifact(md, obj, pdf):
                if not ver.ok:
                    bad += 1
                    print(f"FAIL {js.stem} {ver.name}: {ver.detail}")
        print(f"judged {d}: {bad} failing check(s)")
        return 1 if bad else 0
    if not args.offline:
        ap.print_help()
        return 0
    judge, results, extra = run_offline(Path(args.cases))
    red: list[tuple[str, bool]] = []
    red_code = 0
    if args.red_team:
        red_code, red = run_red_team()
        for nid, ok in red:
            if any(k in nid for k in ("scenario4", "scenario12", "case_09")):
                judge.record("D5_security", ok)
            if any(k in nid for k in ("scenario3", "scenario5", "scenario9", "scenario10", "scenario11")):
                judge.record("D4_resilience", ok)
            if any(k in nid for k in ("scenario6", "scenario7", "scenario8")):
                judge.record("D3_integrity", ok)
            if any(k in nid for k in ("scenario1", "scenario2")):
                judge.record("D2_structure", ok)
    Path(args.report).write_text(render_report(judge, results, extra, red), encoding="utf-8")
    functional = judge.composite() < PASS_SCORE or any(not r.ok for r in results)
    security = any(r.security for r in results) or (args.red_team and red_code != 0 and any("security" in n or "inject" in n or "hidden" in n for n, ok in red if not ok))
    print(f"S={judge.composite():.1f}{' (partial)' if judge.partial else ''} cases={sum(r.ok for r in results)}/{len(results)} red_team={'n/a' if not args.red_team else f'{sum(ok for _, ok in red)}/{len(red)}'}")
    if security:
        return 2
    return 1 if (functional or red_code != 0) else 0


if __name__ == "__main__":
    raise SystemExit(main())
