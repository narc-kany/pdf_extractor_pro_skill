"""Information-theoretic quality metrics and the acceptance gate (shared by pipeline and judges).

Token conservation (multiset form, per the spec):
    eta = 1 - Lev(T_PDF, T_MD) / max(|T_PDF|, |T_MD|)
where T_* are the multisets of normalised non-whitespace grapheme clusters. A multiset has no
order, so both sides are *sorted* before the Levenshtein distance is taken (``ordered=False``);
when a trusted reading order exists (ground truth in tests) ``ordered=True`` compares sequences.

KL divergence over unigram and (within-token) bigram grapheme distributions with additive eps:
    D_KL(P || Q) = sum_x P(x) log( P(x) / (Q(x) + eps) )
Bigrams are taken *inside* whitespace-delimited tokens so that reading-order differences of whole
words do not perturb the distribution. Jensen-Shannon divergence (symmetric, <= ln 2) is reported
as well. eta carries a 95% Wilson interval (reported; the gate uses the point estimate).
"""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from typing import Final, Mapping, Sequence

from rapidfuzz.distance import Levenshtein

from features.text_normalizer import graphemes, normalize_text, strip_markdown

__all__ = [
    "GateConfig", "Quality", "eta_ratio", "wilson_lower", "unigram_dist", "bigram_dist", "kl_divergence", "js_divergence",
    "compute_quality", "evaluate_gates", "encode_symbols", "token_graphemes",
]

EPS: Final = 1e-12
_PUA_BASE: Final = 0x100000


@dataclass(frozen=True)
class GateConfig:
    eta_min: float = 0.998
    kl_max: float = 1e-4
    table_recall_min: float = 0.95
    silhouette_min: float | None = None


@dataclass
class Quality:
    eta: float
    eta_ci_low: float
    per_page: dict[str, float]
    kl_unigram: float
    kl_bigram: float
    js: float
    ref_len: int
    md_len: int
    page_eta: list[float] = field(default_factory=list)


def encode_symbols(*seqs: Sequence[str]) -> list[str]:
    """Map grapheme clusters to single private-use code points (shared alphabet) -> strings."""
    table: dict[str, str] = {}
    out: list[str] = []
    for seq in seqs:
        out.append("".join(table.setdefault(g, chr(_PUA_BASE + len(table))) for g in seq))
    return out


def eta_ratio(ref: Sequence[str], md: Sequence[str], *, ordered: bool = False) -> float:
    if not ref and not md:
        return 1.0
    a, b = encode_symbols(ref if ordered else sorted(ref), md if ordered else sorted(md))
    dist = Levenshtein.distance(a, b)
    return max(0.0, 1.0 - dist / max(len(a), len(b)))


def wilson_lower(p: float, n: int, z: float = 1.96) -> float:
    if n <= 0:
        return 0.0
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (centre - margin) / denom)


def token_graphemes(text: str) -> list[list[str]]:
    """Normalised text -> list of tokens, each a list of grapheme clusters."""
    return [graphemes(tok) for tok in normalize_text(text).split(" ") if tok]


def unigram_dist(tokens: Sequence[Sequence[str]]) -> dict[str, float]:
    c: Counter[str] = Counter(g for t in tokens for g in t)
    total = sum(c.values())
    return {k: v / total for k, v in c.items()} if total else {}


def bigram_dist(tokens: Sequence[Sequence[str]]) -> dict[str, float]:
    c: Counter[str] = Counter(t[i] + "\x00" + t[i + 1] for t in tokens for i in range(len(t) - 1))
    total = sum(c.values())
    return {k: v / total for k, v in c.items()} if total else {}


def kl_divergence(p: Mapping[str, float], q: Mapping[str, float], eps: float = EPS) -> float:
    return max(0.0, sum(px * math.log(px / (q.get(x, 0.0) + eps)) for x, px in p.items() if px > 0))


def js_divergence(p: Mapping[str, float], q: Mapping[str, float]) -> float:
    keys = set(p) | set(q)
    m = {k: 0.5 * (p.get(k, 0.0) + q.get(k, 0.0)) for k in keys}
    return 0.5 * kl_divergence(p, m, 0.0) + 0.5 * kl_divergence(q, m, 0.0)


def compute_quality(ref_pages: Sequence[str], md_pages: Sequence[str], *, ordered: bool = False) -> Quality:
    """Document + per-page quality. ``md_pages`` are *Markdown* page bodies (syntax is stripped here)."""
    if len(ref_pages) != len(md_pages):
        raise ValueError("ref_pages and md_pages must have equal length")
    ref_g: list[str] = []
    md_g: list[str] = []
    per_page: dict[str, float] = {}
    page_eta: list[float] = []
    for i, (r, m) in enumerate(zip(ref_pages, md_pages), start=1):
        rg, mg = graphemes(r), graphemes(strip_markdown(m))
        e = eta_ratio(rg, mg, ordered=ordered)
        per_page[str(i)] = e
        page_eta.append(e)
        ref_g.extend(rg)
        md_g.extend(mg)
    eta = eta_ratio(ref_g, md_g, ordered=ordered)
    ref_t = token_graphemes(" ".join(ref_pages))
    md_t = token_graphemes(strip_markdown(" ".join(md_pages)))
    pu, qu = unigram_dist(ref_t), unigram_dist(md_t)
    pb, qb = bigram_dist(ref_t), bigram_dist(md_t)
    n = max(len(ref_g), len(md_g))
    return Quality(eta, wilson_lower(eta, n), per_page, kl_divergence(pu, qu), kl_divergence(pb, qb),
                   js_divergence(pu, qu) + js_divergence(pb, qb), len(ref_g), len(md_g), page_eta)


def evaluate_gates(q: Quality, *, table_recall: float, silhouette: float | None, acyclic: bool, cfg: GateConfig) -> list[str]:
    """Acceptance gate (Rule 2). Returns the list of failed gates (empty == accepted)."""
    fails: list[str] = []
    if q.eta < cfg.eta_min:
        fails.append(f"eta={q.eta:.5f} < {cfg.eta_min}")
    if q.kl_unigram >= cfg.kl_max:
        fails.append(f"D_KL(unigram)={q.kl_unigram:.3e} >= {cfg.kl_max:g}")
    if q.kl_bigram >= cfg.kl_max:
        fails.append(f"D_KL(bigram)={q.kl_bigram:.3e} >= {cfg.kl_max:g}")
    if table_recall < cfg.table_recall_min:
        fails.append(f"table_cell_recall={table_recall:.3f} < {cfg.table_recall_min}")
    if not acyclic:
        fails.append("layout DAG not verified acyclic")
    if cfg.silhouette_min is not None and silhouette is not None and silhouette < cfg.silhouette_min:
        fails.append(f"silhouette={silhouette:.3f} < {cfg.silhouette_min}")
    return fails
