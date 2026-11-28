"""doc_id, cross-hashes, Merkle proofs, checkpoint ledger and PII redaction."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import fixtures_factory as ff
from features.document_extractor import ExtractionConfig, extract_document
from features.pii_redactor import luhn_valid, redact_text, verhoeff_valid
from scripts.integrity import (
    FRONTMATTER_BYTES, FRONTMATTER_LINES, canonical_json, collision_probability, compute_doc_id, epoch_seconds, json_companion_sha256,
    markdown_body_sha256, merkle_proof, merkle_root, normalize_uri, render_frontmatter, sha256_bytes, sha256_stream, split_frontmatter,
    verify_merkle_proof, verify_pair,
)
from scripts.state_manager import CheckpointLedger, StateError, source_key
from tools.mcp_schemas import JobStatus, SourceDescriptor, SourceKind, json_schema


def _out(seed: int = 1) -> object:
    fx = ff.simple_prose(1, seed=seed)
    sha = sha256_bytes(fx.pdf)
    uri = f"file:///synthetic/{seed}.pdf"
    src = SourceDescriptor(uri=uri, kind=SourceKind.LOCAL, name=f"{seed}.pdf", modified_epoch=5)
    return extract_document(fx.pdf, src, compute_doc_id(sha, uri, 5), sha, ExtractionConfig(ingested_at="2026-01-01T00:00:00Z"))


def test_uri_normalisation_and_epoch() -> None:
    assert normalize_uri("HTTPS://Ex.com/A//b/?q=1#f") == "https://ex.com/A/b"
    assert normalize_uri(r"C:\Users\x\a b.pdf") == "file:///C:/Users/x/a b.pdf"
    assert normalize_uri("s3://Bucket/key/") == "s3://bucket/key"
    assert epoch_seconds("2026-01-01T00:00:00Z") == 1767225600
    assert epoch_seconds(12.9) == 12


def test_doc_id_properties() -> None:
    sha = sha256_bytes(b"x")
    a = compute_doc_id(sha, "s3://b/k.pdf", 1)
    assert a == compute_doc_id(sha, "S3://B/k.pdf", 1)
    assert len(a) == 36 and a[14] == "5", "UUID version 5"
    with pytest.raises(ValueError):
        compute_doc_id("nothex", "s3://b/k", 1)
    assert collision_probability(10**7) < 1e-22


def test_stream_hash_matches_bytes(tmp_path: Path) -> None:
    data = b"abc" * 1_000_000
    p = tmp_path / "f.bin"
    p.write_bytes(data)
    with p.open("rb") as fh:
        assert sha256_stream(fh) == sha256_bytes(data)


def test_frontmatter_has_fixed_size() -> None:
    fm = render_frontmatter("a" * 36, "b" * 64)
    assert len(fm.encode()) == FRONTMATTER_BYTES and fm.count("\n") == FRONTMATTER_LINES == 4
    meta, body = split_frontmatter(fm + "body\n")
    assert meta["document_id"] == "a" * 36 and body == "body\n"


def test_offsets_are_valid_in_final_file() -> None:
    out = _out(7)
    lines = out.md_text.split("\n")
    topo = out.artifact.document_topology
    h = topo.headings[0]
    assert lines[h.line_start - 1].startswith("#")
    assert out.md_text.encode("utf-8")[h.byte_offset:].startswith(lines[h.line_start - 1].encode("utf-8"))
    for c in out.artifact.knowledge_graph_payload.chunk_manifest:
        assert 1 <= c.start_line <= c.end_line <= len(lines)
    assert markdown_body_sha256(out.md_text) == out.md_sha256 and json_companion_sha256(out.json_obj) == out.json_sha256
    assert not verify_pair(out.md_text, out.json_obj)


def test_schema_is_draft_2020_12() -> None:
    s = json_schema()
    assert s["$schema"] == "https://json-schema.org/draft/2020-12/schema" and "DocumentArtifact" in json.dumps(s) or "properties" in s
    assert canonical_json({"b": 1, "a": [1, 2]}) == b'{"a":[1,2],"b":1}'


def test_merkle_root_and_proofs_for_many_sizes() -> None:
    for n in (1, 2, 3, 7, 8, 33):
        entries = [(f"{i:08d}-0000-5000-8000-000000000000", sha256_bytes(str(i).encode()), sha256_bytes(str(-i).encode())) for i in range(n)]
        root = merkle_root(entries)
        for e in entries:
            assert verify_merkle_proof(e, merkle_proof(entries, e[0]), root)
        assert not verify_merkle_proof((entries[0][0], "0" * 64, entries[0][2]), merkle_proof(entries, entries[0][0]), root)
    with pytest.raises(KeyError):
        merkle_proof([("a", "b", "c")], "zz")


def test_ledger_claim_resume_force_and_stale(tmp_path: Path) -> None:
    led = CheckpointLedger(tmp_path / "s.db", jsonl_mirror=tmp_path / "s.jsonl")
    d = "11111111-1111-5111-8111-111111111111"
    assert led.claim(d, "u").acquired
    assert not led.claim(d, "u").acquired, "already running in this process"
    led.advance(d, "extracted")
    with pytest.raises(StateError):
        led.advance(d, "bogus")
    led.complete(d, status=JobStatus.COMPLETE, md_sha256="a" * 64, json_sha256="b" * 64, md_path="m", json_path="j")
    again = led.claim(d, "u")
    assert not again.acquired and again.status is JobStatus.COMPLETE
    assert led.claim(d, "u", force=True).acquired and led.get(d).attempts == 2
    led.release(d)
    assert led.reset_stale_running() == 1 and led.get(d).status is JobStatus.PENDING and [r.doc_id for r in led.pending()] == [d]
    led.register_source(source_key("s3://b/k", "etag1"), d)
    assert led.lookup_source(source_key("S3://B/k", "etag1")) == d and led.lookup_source(source_key("s3://b/k", "etag2")) is None
    assert (tmp_path / "s.jsonl").read_text().count("\n") >= 4
    led.close()


def test_ledger_verifies_artifacts_on_disk(tmp_path: Path) -> None:
    out = _out(3)
    led = CheckpointLedger(tmp_path / "s.db")
    led.claim(out.doc_id, "u")
    (tmp_path / f"{out.doc_id}.md").write_text(out.md_text, encoding="utf-8")
    (tmp_path / f"{out.doc_id}.json").write_text(json.dumps(out.json_obj), encoding="utf-8")
    led.complete(out.doc_id, status=JobStatus.COMPLETE, md_sha256=out.md_sha256, json_sha256=out.json_sha256, md_path="m", json_path="j")
    assert led.is_complete_verified(out.doc_id, tmp_path)
    (tmp_path / f"{out.doc_id}.md").write_text(out.md_text + "x", encoding="utf-8")
    assert not led.is_complete_verified(out.doc_id, tmp_path)
    led.close()


def test_pii_redaction_and_checksums() -> None:
    assert luhn_valid("4111 1111 1111 1111") and not luhn_valid("4111 1111 1111 1112")
    base = "23456789012"
    check = next(d for d in "0123456789" if verhoeff_valid(base + d))
    text = f"Mail a.b@example.org card 4111 1111 1111 1111 ssn 123-45-6789 aadhaar {base[:4]} {base[4:8]} {base[8:]}{check} ip 10.0.0.1 plain 1234"
    red, findings = redact_text(text)
    kinds = {f.pii_type for f in findings}
    assert {"EMAIL", "CREDIT_CARD", "US_SSN", "IN_AADHAAR", "IPV4"} <= kinds
    assert "example.org" not in red and "4111" not in red and "plain 1234" in red
    assert all(len(f.sha256_prefix) == 12 for f in findings)
