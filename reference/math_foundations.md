# Mathematical foundations

## A. Identity and collision bound
`doc_id = UUIDv5(NAMESPACE_OID, SHA256(B) || Normalize(U) || tau)`. UUIDv5 keeps 122 bits of the SHA-1 name digest, so for `n` documents
the birthday bound is `p ~= n(n-1) / 2^123` (`n = 10^7` -> `~1e-23`). Identity is a pure function of (content, location, version), which gives
idempotent re-runs and O(1) joinability of `.md` and `.json` by filename.

The Merkle root `R` of leaves `H(0x00 || doc_id || md_sha || json_sha)` (nodes `H(0x01 || l || r)`, odd levels duplicate the last node) lets a
verifier check any single document against `R` with `ceil(log2 n)` hashes (`merkle_proof` / `verify_merkle_proof`).

## B. Reading-order DAG
Given blocks `b_i`, the precedence graph `G = (V, E)` has `(i -> j)` iff `b_i` is read before `b_j` under the geometric relation:
x-overlapping blocks read top-to-bottom, side-by-side blocks left-to-right, diagonal blocks by `y`, cross-region by region rank.
`w(b_i, b_j) = alpha (y_min_j - y_max_i) + beta (x_min_j - x_min_i)(1 - 1_overlap_x)`; the edge strength `s = 1/(1 + |w|/scale)` is the
confidence that the relation is real. If `G` has a directed cycle, a feedback arc set `F` of (approximately) minimum total strength is removed:
within each strongly connected component, Eades-Lin-Smyth builds a vertex sequence (sinks right, sources left, otherwise maximise
`out_w - in_w`) and the arcs pointing backwards in that sequence form `F`. Kahn then verifies `G - F` is acyclic and, with a min-heap tie-break on
`(region, y_min, x_min)`, produces a unique topological order, so the same page always yields the same text.

## C. Information-theoretic verification
`eta = 1 - Lev(T_PDF, T_MD) / max(|T_PDF|, |T_MD|)` over grapheme multisets (sorted sequences). `Lev` is computed by RapidFuzz on a private-use-plane encoding of
the grapheme alphabet. `D_KL(P||Q) = sum P(x) ln(P(x)/(Q(x)+eps))`, `eps = 1e-12`; `JS = (D_KL(P||M) + D_KL(Q||M))/2`, `M = (P+Q)/2`, bounded by `ln 2`.
Wilson interval for `p = eta`, `n = max(|T|)`: `(p + z^2/2n -+ z sqrt(p(1-p)/n + z^2/4n^2)) / (1 + z^2/n)`, `z = 1.96`.
Silhouette: cosine distance `d = 1 - cos`, `a(i)` mean intra-section distance, `b(i)` min mean distance to another section, `S(i) = (b-a)/max(a,b)`; singleton sections score 0.

## D. Fusion of two OCR hypotheses
Needleman-Wunsch aligns graphemes (match +1, mismatch / gap -1). For matched graphemes the posterior is
`logit p = logit p1 + logit p2 - logit pi0` (`pi0 = 0.5`); mismatches keep the more confident grapheme; gaps halve confidence.

## E. Queueing and control
Little: `L = lambda W`. Governor target `ceil(lambda_hat W_hat (1 + h))`. M/M/c Erlang-C: with offered load `a = lambda W` and `c > a` servers,
`C(c, a) = (a^c/c! * c/(c-a)) / (sum_{k<c} a^k/k! + a^c/c! * c/(c-a))`; `size_workers` returns the smallest `c <= 16` with `C(c, a) <= 0.2`.
AIMD: additive +1 per `recover_after` clean releases, multiplicative `x beta` on 429 / timeout. Token bucket refill `min(C, tokens + r dt)`.
Breaker: `f <- alpha x + (1-alpha) f`; with `alpha = 0.05` two failures within a short window exceed the 0.05 threshold, one does not.
P^2 estimator (Jain-Chlamtac 1985) tracks p99 per page in O(1) memory.
