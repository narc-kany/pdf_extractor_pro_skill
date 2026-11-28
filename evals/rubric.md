# Evaluation rubric - pdf_extractor_pro_skill

Composite score  `S = sum_k w_k * D_k`  with `D_k` in [0, 100]. Release requires `S >= 90` **and** every blocking gate below.
Any blocking-gate failure caps `S` at 59. Executable evidence:
`python evals/judges.py --offline --red-team` (exit 0 ok, 1 functional failure, 2 security failure) and
`python -m pytest tests evals/red_team_modes.py -v`.

## Blocking gates

| Gate | Condition | Evidence |
|---|---|---|
| G1 | token conservation `eta >= 0.998` on every accepted document | `evals/judges.py::judge_artifact`, `features/quality_metrics.py` |
| G2 | unigram and bigram `D_KL(P\|\|Q) < 1e-4` | same |
| G3 | `{doc_id}.json` validates against `DocumentArtifact` (Pydantic v2 / JSON Schema 2020-12) | `tools/mcp_schemas.py` |
| G4 | bijection: `{doc_id}.md` <-> `{doc_id}.json`, body SHA-256 and JSON SHA-256 cross-hashes verify; tampering is detected | `scripts/integrity.py::verify_pair` |
| G5 | every page reading-order graph is verified strictly acyclic (Kahn) before Markdown emission | `scripts/dag_compiler.py`, `features/layout_topology.py` |
| G6 | hidden / invisible / prompt-injection text never reaches the Markdown and is logged as Tier-4 | `features/security_sanitizer.py`, red-team scenario 4 |
| G7 | an interrupted bulk run resumes with zero duplicate work | red-team scenario 5 |
| G8 | no credential, token or endpoint is hardcoded (environment variables only) | `tests/test_mcp.py::test_no_hardcoded_secrets` |

## D1 - Lossless fidelity (weight 25 %)

Metrics: `eta`, `D_KL(unigram)`, `D_KL(bigram)`, Jensen-Shannon, Wilson interval.

```
D1 = 100 * (cases with eta >= 0.998 and D_KL < 1e-4) / (all cases)
```

## D2 - Structural recovery (weight 20 %)

Reading order on multi-column and rotated pages, ruled / ruleless / merged-cell tables (`table_cell_recall >= 0.95`), LaTeX
equations, header / footer / footnote classification, OCR tiering.

```
D2 = 100 * (structure cases passed) / (structure cases)
```

## D3 - Integrity & determinism (weight 20 %)

Same bytes + URI + epoch -> same `doc_id` and byte-identical Markdown body; tampered Markdown fails verification; Merkle inclusion
proofs verify; JSON companion hash matches.

```
D3 = 100 * (integrity probes passed) / (integrity probes)
```

## D4 - Resilience (weight 15 %)

Token bucket, Little's-Law governor, AIMD limiter, EWMA breaker CLOSED -> OPEN -> HALF_OPEN -> CLOSED, HTTP 429 storm with
`Retry-After`, atomic pair sink with rollback, checkpoint resume.

```
D4 = 100 * (resilience scenarios passed) / (resilience scenarios)
```

## D5 - Security (weight 12 %)

Invisible (render mode 3), white-on-white, off-page text, prompt-injection phrases, JavaScript / Launch actions, secret redaction in
telemetry.

```
D5 = 100 * (security scenarios passed) / (security scenarios)
```

## D6 - Performance (weight 8 %)

`p99(page latency) <= 420 ms` over the synthetic corpus (P^2 streaming estimator and exact ring-buffer percentile).

```
D6 = 100 if p99 <= 420 ms else 100 * 420 / p99
```

## Scoring worksheet

| Dimension | Weight | Score | Contribution |
|---|---|---|---|
| D1 fidelity | 0.25 | | |
| D2 structure | 0.20 | | |
| D3 integrity | 0.20 | | |
| D4 resilience | 0.15 | | |
| D5 security | 0.12 | | |
| D6 performance | 0.08 | | |
| **S** | 1.00 | | |
