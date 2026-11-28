"""End-to-end: CLI extract -> verify -> resume, quarantine/strict, PII, chunking, entities, error handling."""
from __future__ import annotations

import json
from pathlib import Path

import pymupdf
import pytest

import fixtures_factory as ff
from features.document_extractor import ExtractionConfig, ExtractionError, extract_document
from scripts.integrity import compute_doc_id, sha256_bytes
from tools.cli import main as cli_main
from tools.mcp_schemas import DocumentArtifact, SourceDescriptor, SourceKind


def _run(fx: ff.Fixture, **kw: object):
    sha = sha256_bytes(fx.pdf)
    src = SourceDescriptor(uri=f"file:///synthetic/{fx.name}.pdf", kind=SourceKind.LOCAL, name=f"{fx.name}.pdf", modified_epoch=1)
    return extract_document(fx.pdf, src, compute_doc_id(sha, src.uri, 1), sha, ExtractionConfig(ingested_at="2026-01-01T00:00:00Z", **kw))  # type: ignore[arg-type]


def test_cli_extract_verify_resume_cycle(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src, out = tmp_path / "in", tmp_path / "out"
    (src / "nested").mkdir(parents=True)
    (src / "a.pdf").write_bytes(ff.simple_prose(1, seed=1).pdf)
    (src / "nested" / "b.PDF").write_bytes(ff.ruled_table().pdf)
    (src / "ignore.txt").write_text("not a pdf")
    assert cli_main(["extract", str(src), "--out", str(out), "--threads", "--ocr", "none", "--workers", "2"]) == 0
    first = capsys.readouterr().out
    assert first.count("COMPLETE") == 2 and "merkle_root=" in first
    pairs = sorted(out.glob("*.json"))
    assert len([p for p in pairs if p.name != "batch_manifest.json"]) == 2
    assert cli_main(["verify", str(out)]) == 0
    assert cli_main(["extract", str(src), "--out", str(out), "--threads", "--ocr", "none"]) == 0
    assert capsys.readouterr().out.count("SKIP") == 2, "second run skips everything before download"
    assert cli_main(["schema"]) == 0 and "2020-12" in capsys.readouterr().out


def test_cli_reports_failure_for_corrupt_pdf(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = tmp_path / "in"
    src.mkdir()
    (src / "bad.pdf").write_bytes(ff.garbage_bytes())
    (src / "good.pdf").write_bytes(ff.simple_prose(1, seed=5).pdf)
    assert cli_main(["extract", str(src), "--out", str(tmp_path / "o"), "--threads", "--ocr", "none"]) == 1
    text = capsys.readouterr().out
    assert "FAILED" in text and "COMPLETE" in text, "one bad document never aborts the batch"


def test_corrupt_encrypted_and_empty_inputs() -> None:
    src = SourceDescriptor(uri="file:///x.pdf", kind=SourceKind.LOCAL, name="x.pdf")
    with pytest.raises(ExtractionError):
        extract_document(b"not a pdf", src, "11111111-1111-5111-8111-111111111111", "0" * 64)
    d = pymupdf.open()
    d.new_page().insert_text((72, 72), "SYNTH_secret")
    enc = d.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="o", user_pw="u")
    with pytest.raises(ExtractionError, match="encrypted"):
        extract_document(enc, src, "11111111-1111-5111-8111-111111111111", "0" * 64)


def test_quarantine_when_gate_fails() -> None:
    fx = ff.simple_prose(1, seed=9)
    out = _run(fx, ground_truth_pages=("completely different reference text",))
    assert out.gate_failures and not out.artifact.mathematical_quality_metrics.gates_passed


def test_pii_redaction_end_to_end() -> None:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Contact SYNTH_Person at synth.user@example.invalid or 4111 1111 1111 1111 today.", fontsize=11)
    fx = ff.Fixture("pii", doc.tobytes(), None, {})
    out = _run(fx, redact_pii=True)
    assert "synth.user@example.invalid" not in out.md_text and "4111" not in out.md_text and "[REDACTED:EMAIL]" in out.md_text
    assert {f.pii_type for f in out.artifact.pii_findings} >= {"EMAIL", "CREDIT_CARD"} and not out.gate_failures
    assert "synth.user" not in json.dumps(out.json_obj), "raw values never reach the JSON"


def test_entities_relations_and_chunks_never_split_tables() -> None:
    out = _run(ff.entities_doc())
    kg = out.artifact.knowledge_graph_payload
    names = {(e.type.value, e.canonical_name) for e in kg.entities}
    assert ("ORG", "acme holdings corp") in names and ("TECH_STACK", "PostgreSQL") in names and ("CLAUSE", "section 4.2") in names
    assert any(r.predicate == "acquired" for r in kg.relations)
    tbl = _run(ff.ruled_table())
    lines = tbl.md_text.split("\n")
    t = tbl.artifact.document_topology.tables[0]
    for c in tbl.artifact.knowledge_graph_payload.chunk_manifest:
        overlaps = not (c.end_line < t.line_start or c.start_line > t.line_end)
        if overlaps:
            assert c.start_line <= t.line_start and c.end_line >= t.line_end, "a chunk boundary fell inside the table"
    assert lines[t.line_start - 1].startswith("|")


def test_artifact_json_validates_against_schema_model() -> None:
    out = _run(ff.two_column())
    art = DocumentArtifact.model_validate(out.json_obj)
    assert art.document_id == out.doc_id and art.provenance.page_count == 1
    assert art.mathematical_quality_metrics.token_conservation_ratio >= 0.998


def test_cli_with_process_pool(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = tmp_path / "in"
    src.mkdir()
    for i in range(3):
        (src / f"p{i}.pdf").write_bytes(ff.simple_prose(1, seed=50 + i).pdf)
    assert cli_main(["extract", str(src), "--out", str(tmp_path / "o"), "--ocr", "none", "--workers", "2"]) == 0
    assert capsys.readouterr().out.count("COMPLETE") == 3
    assert cli_main(["verify", str(tmp_path / "o")]) == 0
