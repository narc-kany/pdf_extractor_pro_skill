"""Boundary-aware semantic chunking + silhouette validation.

* Units (heading / paragraph / table / equation) are packed greedily up to ``max_tokens``;
  tables and equations are *atomic* - a chunk boundary never falls inside them. A heading is never
  stranded at the end of a chunk, and H1/H2 headings force a boundary.
* An ``Embedder`` Protocol produces vectors; the default ``TfidfSvdEmbedder`` is deterministic
  (sublinear TF, smoothed IDF, truncated SVD, L2 rows, sign-normalised components).
* Silhouette: for chunk i, a(i) = mean cosine distance to the other chunks of its section,
  b(i) = min over other sections of the mean distance; S(i) = (b - a) / max(a, b); S = mean S(i)
  in [-1, 1]. Chunks are labelled by their top-level (H1/H2) section.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Final, Protocol, Sequence

import numpy as np

from features.markdown_emitter import EmittedMarkdown
from features.text_normalizer import strip_markdown
from tools.mcp_schemas import ChunkRef

__all__ = ["Embedder", "TfidfSvdEmbedder", "Unit", "parse_units", "chunk_document", "silhouette_score", "count_tokens"]

_TOKEN: Final = re.compile(r"\w+|[^\w\s]")
_WORD: Final = re.compile(r"[A-Za-z0-9]{2,}")
CHUNK_NS: Final = uuid.UUID("6f1c2b0e-8c1d-5d2a-9f64-0d5d4b1a7c10")


def count_tokens(text: str) -> int:
    return len(_TOKEN.findall(text))


class Embedder(Protocol):
    name: str

    def embed(self, texts: Sequence[str]) -> np.ndarray: ...


class TfidfSvdEmbedder:
    name = "tfidf-svd"

    def __init__(self, dim: int = 32) -> None:
        self.dim = dim

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        docs = [[w.lower() for w in _WORD.findall(t)] for t in texts]
        vocab = sorted({w for d in docs for w in d})
        n = len(docs)
        if n == 0 or not vocab:
            return np.zeros((n, 1))
        idx = {w: i for i, w in enumerate(vocab)}
        x = np.zeros((n, len(vocab)))
        for i, d in enumerate(docs):
            for w in d:
                x[i, idx[w]] += 1.0
        x = np.where(x > 0, 1.0 + np.log(np.maximum(x, 1.0)), 0.0)
        df = (x > 0).sum(axis=0)
        x *= np.log((1.0 + n) / (1.0 + df)) + 1.0
        k = max(1, min(self.dim, n - 1, len(vocab)))
        if n >= 3 and k >= 1:
            u, s, vt = np.linalg.svd(x, full_matrices=False)
            k = min(k, len(s))
            emb = u[:, :k] * s[:k]
            for j in range(k):
                col = emb[:, j]
                if col.size and col[int(np.argmax(np.abs(col)))] < 0:
                    emb[:, j] = -col
        else:
            emb = x
        norms = np.linalg.norm(emb, axis=1, keepdims=True)
        return emb / np.where(norms == 0, 1.0, norms)


@dataclass(frozen=True)
class Unit:
    start_line: int
    end_line: int
    kind: str
    text: str
    level: int = 0

    @property
    def atomic(self) -> bool:
        return self.kind in ("table", "equation")


def parse_units(emitted: EmittedMarkdown, frontmatter_lines: int) -> list[Unit]:
    """Group consecutive same-kind lines of the body into units (markers skipped)."""
    lines = emitted.lines()
    units: list[Unit] = []
    cur: list[tuple[int, str]] = []
    cur_kind = ""

    def flush() -> None:
        nonlocal cur, cur_kind
        if cur:
            text = "\n".join(t for _, t in cur)
            level = 0
            if cur_kind == "heading":
                level = len(text) - len(text.lstrip("#"))
            units.append(Unit(cur[0][0], cur[-1][0], cur_kind, text, level))
        cur, cur_kind = [], ""

    for i, text in enumerate(lines):
        abs_line = i + 1 + frontmatter_lines
        kind = emitted.line_kinds.get(abs_line, "")
        if not text.strip() or kind in ("marker", ""):
            flush()
            continue
        if kind != cur_kind or kind in ("heading", "paragraph", "footnote", "header", "footer"):
            flush()
        cur_kind = kind
        cur.append((abs_line, text))
    flush()
    return units


def silhouette_score(emb: np.ndarray, labels: Sequence[int]) -> float | None:
    n = len(labels)
    if n < 3 or len(set(labels)) < 2:
        return None
    d = np.clip(1.0 - emb @ emb.T, 0.0, 2.0)
    lab = np.asarray(labels)
    scores: list[float] = []
    for i in range(n):
        same = (lab == lab[i]) & (np.arange(n) != i)
        if not same.any():
            scores.append(0.0)
            continue
        a = float(d[i, same].mean())
        b = min(float(d[i, lab == other].mean()) for other in set(labels) if other != lab[i])
        m = max(a, b)
        scores.append(0.0 if m == 0 else (b - a) / m)
    return float(np.clip(np.mean(scores), -1.0, 1.0))


def chunk_document(emitted: EmittedMarkdown, doc_id: str, frontmatter_lines: int, *, max_tokens: int = 400,
                   embedder: Embedder | None = None) -> tuple[list[ChunkRef], float | None]:
    units = parse_units(emitted, frontmatter_lines)
    chunks_units: list[list[Unit]] = []
    paths: list[list[str]] = []
    sections: list[int] = []
    stack: list[tuple[int, str]] = []
    section_idx = -1
    cur: list[Unit] = []
    cur_tokens = 0

    def flush(carry_heading: bool = False) -> None:
        nonlocal cur, cur_tokens
        carry: list[Unit] = []
        if carry_heading:
            while cur and cur[-1].kind == "heading":
                carry.insert(0, cur.pop())
        if cur:
            chunks_units.append(cur)
            paths.append(list(cur_path_at_start[0]))
            sections.append(cur_section_at_start[0])
        cur = carry
        cur_tokens = sum(count_tokens(u.text) for u in carry)
        cur_path_at_start[0] = [t for _, t in stack]
        cur_section_at_start[0] = max(section_idx, 0)

    cur_path_at_start: list[list[str]] = [[]]
    cur_section_at_start: list[int] = [0]
    for u in units:
        if u.kind == "heading":
            while stack and stack[-1][0] >= u.level:
                stack.pop()
            stack.append((u.level, strip_markdown(u.text).strip()))
            if u.level <= 2:
                section_idx += 1
                if cur:
                    flush()
                cur_path_at_start[0] = [t for _, t in stack]
                cur_section_at_start[0] = section_idx
        t = count_tokens(u.text)
        if cur and cur_tokens + t > max_tokens and u.kind != "heading":
            flush(carry_heading=True)
        if not cur:
            cur_path_at_start[0] = [t_ for _, t_ in stack]
            cur_section_at_start[0] = max(section_idx, 0)
        cur.append(u)
        cur_tokens += t
    if cur:
        flush()
    texts = ["\n".join(strip_markdown(u.text) for u in cu) for cu in chunks_units]
    emb_model: Embedder = embedder or TfidfSvdEmbedder()
    emb = emb_model.embed(texts) if texts else np.zeros((0, 1))
    refs: list[ChunkRef] = []
    for i, cu in enumerate(chunks_units):
        tokens = sum(count_tokens(u.text) for u in cu)
        top_terms: list[str] = []
        words = [w.lower() for w in _WORD.findall(texts[i])]
        if words:
            freq: dict[str, int] = {}
            for w in words:
                freq[w] = freq.get(w, 0) + 1
            top_terms = [w for w, _ in sorted(freq.items(), key=lambda kv: (-kv[1], kv[0]))[:5]]
        refs.append(ChunkRef(
            chunk_id=str(uuid.uuid5(CHUNK_NS, f"{doc_id}:{i}")), index=i, start_line=cu[0].start_line, end_line=cu[-1].end_line,
            token_count=tokens, heading_path=paths[i], contains_table=any(u.kind == "table" for u in cu),
            contains_equation=any(u.kind == "equation" for u in cu),
            oversize_atomic=tokens > max_tokens and len(cu) == 1,
            vector_meta={"embedder": emb_model.name, "dim": int(emb.shape[1]) if emb.size else 0, "l2_norm": 1.0, "top_terms": top_terms}))
    return refs, silhouette_score(emb, sections) if len(emb) else None
