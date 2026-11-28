# pdf_extractor_pro_skill

[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Token Conservation](https://img.shields.io/badge/Token_Conservation_%CE%B7-%E2%89%A5_0.998-0f766e)](#measured-extraction-quality)
[![KL Divergence](https://img.shields.io/badge/D__KL-%3C_1e--4-1d4ed8)](#mathematical--engineering-guarantees)
[![MCP Ready](https://img.shields.io/badge/MCP-SharePoint_%7C_Drive_%7C_S3_%7C_Qdrant_%7C_Neo4j-111827)](#mcp-federation--ocr-configuration)
[![YouTube Short](https://img.shields.io/badge/YouTube-Watch_Demo-FF0000?logo=youtube&logoColor=white)](http://www.youtube.com/watch?v=d_22M17a2X8)

Mathematically verified, **lossless `PDF -> Markdown + analytical JSON`** with Model Context Protocol (MCP) federation across **SharePoint Online**, **Google Drive**, **AWS S3**, **Qdrant**, and **Neo4j**.

**Owner & Architect:** Sivanesh S — `dodi / narc-kany`  
**Release:** `v2.1 Enterprise`

---

## Watch the 10-Second Overview

**Stop Letting Bad PDF Parsers Wreck Your RAG Pipeline** — featured on the **dodi** YouTube channel:

[![Stop Letting Bad PDF Parsers Wreck Your RAG Pipeline](https://img.youtube.com/vi/d_22M17a2X8/hqdefault.jpg)](https://youtube.com/shorts/d_22M17a2X8)

> Direct links: [YouTube Shorts](https://youtube.com/shorts/d_22M17a2X8) • [Standard Watch URL](http://www.youtube.com/watch?v=d_22M17a2X8)

---

## Why PDF Extractor Pro?

Standard PDF parsers silently drop table cells, scramble multi-column reading order, and guess blurred text—injecting compliance risks and retrieval hallucinations into enterprise RAG pipelines.

**PDF Extractor Pro treats quality as something *measured*, never asserted.** Every PDF compiles into a cryptographically paired artifact bundle:

* **`{doc_id}.md`** — Lossless, human-readable Markdown preserving every heading, paragraph, list, mathematical equation, and table.
* **`{doc_id}.json`** — Machine-ready analytical intelligence containing extracted entities, graph relationships, table-safe RAG chunks, PII/security flags, mathematical proof metrics, and an auditable lineage trail.

Both files are bound 1-to-1 by filename and mutual **SHA-256 cross-checksums** via a deterministic bijective identifier:

```text
doc_id = UUIDv5(NAMESPACE_OID, SHA256(B) || Normalize(U) || tau)
```

Before any document enters downstream search (**Qdrant**), knowledge graphs (**Neo4j**), or compliance storage, it must clear strict mathematical gates: token conservation **`eta >= 0.998`**, unigram/bigram **`D_KL < 1e-4`**, Strict-DAG reading order, table cell recall verification, and a **Tier-4 audit trail** for any uncertain scan or region.

---

## Measured Extraction Quality

### Executive Overview Chart

![Measured Extraction Quality vs. Legacy Parsers and Bijective MCP Ingestion Flow](docs/assets/benchmark_and_flow.png)

### Programmatic Benchmark & Pipeline Plot

![Programmatic Extraction Quality and Bijective MCP Ingestion Flow](docs/assets/Code_Generated_Image.jpg)

### Interactive Benchmark Chart

```mermaid
xychart-beta
    title "Extraction Quality & Compliance (%): Legacy Parsers vs. PDF Extractor Pro"
    x-axis ["Token Conservation (η)", "Table Cell Recall", "Multi-Column Order", "Audit & Lineage"]
    y-axis "Accuracy / Compliance (%)" 0 --> 105
    bar [86.5, 74.0, 68.0, 20.0]
    bar [99.8, 99.4, 100.0, 100.0]
```

> **Chart Legend:** First bar = **Legacy PDF Parsers** • Second bar = **PDF Extractor Pro (Verified)** (Mandatory SLA Gate: `η >= 99.8%`)

| Metric | Legacy PDF Parsers | PDF Extractor Pro (Verified) | Enforced Standard |
| :--- | :---: | :---: | :--- |
| **Token Conservation (`eta`)** | 86.5% | **99.8%** | Mandatory SLA Gate `eta >= 0.998` |
| **Distributional Fidelity** | Unmeasured | **Verified** | Unigram & Bigram `D_KL < 1e-4` |
| **Table Cell Recall** | 74.0% | **99.4%** | Full structural cell, span & row preservation |
| **Multi-Column Reading Order** | 68.0% | **100.0%** | Strict-DAG 2D bounding-box topological sort (Kahn's algorithm) |
| **Audit & Lineage Traceability** | 20.0% | **100.0%** | Mutual SHA-256 cross-hashes + UUIDv5 bijective key + Merkle proofs |

---

## Bijective MCP Ingestion & Verification Architecture

```mermaid
flowchart TB
    subgraph S["1. Cloud & Local Sources (MCP Federation)"]
        S1[SharePoint Online]
        S2[Google Drive]
        S3[AWS S3]
        S4[Local Bulk Archives]
    end

    subgraph G["2. Deterministic DAG & Math Verification Gate"]
        G1["DAG Compiler + Little's-Law Concurrency + EWMA Circuit Breaker"]
        G2["Strict-DAG 2D Layout Sort (Kahn's) • Table & Equation Reconstruction"]
        G3["Math Gates: η ≥ 0.998 • D_KL < 1e-4 • 4-Tier Epistemic OCR Audit"]
        G4["Integrity Engine: UUIDv5 Bijective Key • Mutual SHA-256 • Merkle + SQLite Ledger"]
        G1 --> G2 --> G3 --> G4
    end

    subgraph A["3. Cryptographically Paired Artifacts"]
        A1["{doc_id}.md\nLossless Text, Equations & Tables\nSHA-256 Cross-Linked"]
        A2["{doc_id}.json\nEntities, Graph, RAG Chunks,\nMetrics & Tier-4 Audit Trail"]
    end

    subgraph K["4. Enterprise AI & Knowledge Sinks"]
        K1[Qdrant Vector Search]
        K2[Neo4j GraphRAG]
        K3[Compliance Archives]
    end

    S --> G
    G4 --> A1
    G4 --> A2
    A1 --> K
    A2 --> K
```

---

## Mathematical & Engineering Guarantees

| Capability | Technical & Mathematical Standard | Production Impact |
| :--- | :--- | :--- |
| **Bijective Bulk Mapping** | `UUIDv5(NAMESPACE_OID, SHA256(B) \|\| Normalize(U) \|\| tau)` + mutual SHA-256 cross-checksums + Merkle tree verification | Zero file collisions across 10,000+ document batches with instant 1-to-1 lineage between raw text and metadata. |
| **Verified Lossless Text** | Token Conservation Ratio `eta >= 0.998` and Unigram/Bigram KL-Divergence `D_KL < 1e-4` | Proves mathematically that ≥99.8% of source words, clauses, and numeric values survive intact. |
| **Layout & Table Fidelity** | Strict-DAG 2D bounding-box reading order (Kahn's topological sort) + structured table & equation parsers | Preserves financial statements, multi-column legal contracts, and formulas without scrambled rows or columns. |
| **Zero-Hallucination Audit** | 4-Tier Epistemic Hierarchy with Tier-4 quarantine logs | Never guesses illegible figures, damaged scans, or signatures; uncertain spans are isolated for human review. |
| **Resilient Bulk Execution** | EWMA circuit breaker, Little's-Law adaptive concurrency control, and SQLite checkpoint ledger | Handles rate limits, transient cloud outages, and resumable bulk ingestion without duplicate processing. |
| **PII & Security Red-Teaming** | Built-in PII detection, prompt-injection/security hardening, and automated red-team evaluation harness | Separates functional regressions from security failures directly inside CI/CD pipelines. |

---

## Quick Start

### 1. Install Dependencies

```bash
pip install -r requirements.txt
```

### 2. Extract, Verify & Export Schema

```bash
# Bulk-extract local PDFs into paired {doc_id}.md + {doc_id}.json artifacts
python tools/cli.py extract ./pdfs --out ./pdfx_out --workers 8

# Cryptographically verify SHA-256 cross-links, Merkle integrity, and math gates
python tools/cli.py verify ./pdfx_out

# Emit the strict JSON Schema for downstream pipeline validation
python tools/cli.py schema > document-artifact.schema.json
```

### 3. Run Tests, Red-Team Modes & Evaluation Judges

```bash
# Run unit tests and security red-team scenarios
python -m pytest tests evals/red_team_modes.py -v

# Execute offline evaluation judges + red-team audit (writes evals/report.md)
python evals/judges.py --offline --red-team
```

**Judge Exit Codes (CI/CD Ready):**
* `0` — All functional quality gates and security checks passed.
* `1` — Functional / mathematical verification regression detected.
* `2` — Security or red-team policy violation detected.

---

## MCP Federation & OCR Configuration

* **Cloud Sources & Knowledge Sinks:** Remote URIs (`s3://`, `sharepoint://`, `gdrive://`) and knowledge-base sync (`--sink knowledge` for Qdrant & Neo4j) require the connector environment variables documented in [`reference/mcp_integration.md`](reference/mcp_integration.md).
* **OCR Fallback:** For scanned or hybrid PDFs, install Tesseract and configure `TESSERACT_CMD`, or set `ANTHROPIC_API_KEY` for vision-assisted fallback under the 4-Tier Epistemic Audit policy.

---

## Repository Layout

| Path | Role & Key Modules |
| :--- | :--- |
| `features/` | Layout Strict-DAG builder, table & equation extractors, OCR + 4-tier epistemic classifier, entity & graph extraction, table-safe RAG chunking, PII & security scanner, lossless Markdown emitter, quality metrics (`eta`, `D_KL`), and per-document pipeline. |
| `scripts/` | Zero-cycle DAG compiler, EWMA circuit breaker, Little's-Law concurrency controller, SQLite checkpoint ledger, telemetry hooks, and cryptographic integrity engine (`doc_id`, SHA-256 cross-hashes, Merkle proofs). |
| `tools/` | MCP router & connectors (SharePoint Online, Google Drive, AWS S3, Qdrant/Neo4j knowledge sink), JSON schemas, bulk worker executor, CLI (`tools/cli.py`), and MCP server entrypoint. |
| `evals/` | Automated evaluation judges (`evals/judges.py`), red-team test modes (`evals/red_team_modes.py`), synthetic PDF factory, test vectors, scoring rubric, generated benchmark & audit report (`evals/report.md`). |
| `reference/` | Engineering guidelines, mathematical foundations, MCP integration contracts (`reference/mcp_integration.md`), and system prompts. |
| `docs/assets/` | Visual benchmark charts (`benchmark_and_flow.png`, `Code_Generated_Image.jpg`) rendered in `README.md`. |
| `Skill.md` | Full formal specification, mathematical proofs, epistemic definitions, and documented architectural deviations. |

---

## Specification & Links

* **Full Specification & Proofs:** [`Skill.md`](Skill.md)
* **MCP Integration Guide:** [`reference/mcp_integration.md`](reference/mcp_integration.md)
* **YouTube Demo (dodi):** [Watch on YouTube Shorts](https://youtube.com/shorts/d_22M17a2X8)
* **GitHub:** [@narc-kany](https://github.com/narc-kany)
* **Portfolio:** [narc-kany.github.io](https://narc-kany.github.io/)
* **Technical Articles:** [Medium (@sivanesh.developer69)](https://medium.com/@sivanesh.developer69)
