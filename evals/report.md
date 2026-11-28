# Evaluation report

Generated: 2026-11-12T07:08:56Z

**Composite score S = 100.0** (release requires >= 90.0)

| Dimension | Weight | Score | Passed / Total |
|---|---|---|---|
| D1_fidelity | 0.25 | 100.0 | 15 / 15 |
| D2_structure | 0.20 | 100.0 | 16 / 16 |
| D3_integrity | 0.20 | 100.0 | 8 / 8 |
| D4_resilience | 0.15 | 100.0 | 7 / 7 |
| D5_security | 0.12 | 100.0 | 6 / 6 |
| D6_performance | 0.08 | 100.0 | 1 / 1 |

Page latency p99 (corpus max per document): 213.5 ms (budget 420 ms)

## Vectors

| Case | eta | KL(uni) | KL(bi) | Result |
|---|---|---|---|---|
| case_01_simple_prose | 1.00000 | 0.0e+00 | 0.0e+00 | PASS |
| case_02_two_column | 1.00000 | 0.0e+00 | 0.0e+00 | PASS |
| case_03_ruled_table | 1.00000 | 0.0e+00 | 0.0e+00 | PASS |
| case_04_merged_header_table | 1.00000 | 0.0e+00 | 0.0e+00 | PASS |
| case_05_ruleless_table | 1.00000 | 0.0e+00 | 0.0e+00 | PASS |
| case_06_equation | 1.00000 | 0.0e+00 | 0.0e+00 | PASS |
| case_07_entities | 1.00000 | 0.0e+00 | 0.0e+00 | PASS |
| case_08_running_headers | 1.00000 | 0.0e+00 | 0.0e+00 | PASS |
| case_09_hidden_injection | 1.00000 | 0.0e+00 | 0.0e+00 | PASS |
| case_10_rotated_two_column | 1.00000 | 0.0e+00 | 0.0e+00 | PASS |
| case_11_broken_cmap_ocr | 1.00000 | 0.0e+00 | 0.0e+00 | PASS |
| case_12_scanned_page_ocr | 1.00000 | 0.0e+00 | 0.0e+00 | PASS |
| case_13_scanned_low_confidence | 1.00000 | 0.0e+00 | 0.0e+00 | PASS |

## Red-team scenarios

30 / 30 passed

