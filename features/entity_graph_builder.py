"""Deterministic NER + relation extraction over the emitted Markdown (Neo4j-ready triples).

Extractors sit behind the ``EntityExtractor`` Protocol (spaCy or an LLM can be plugged in).
The default ``RegexEntityExtractor`` uses regexes and gazetteers only (no model downloads):
PERSON (honorific + name), ORG (corporate suffix), JURISDICTION (gazetteer), METRIC (number+unit /
currency / percent), CLAUSE (Section/Article/...), TECH_STACK (gazetteer).

Canonical ID = UUIDv5(entity namespace, "TYPE:normalised name"). Relations are subject-predicate-
object triples from verb-lexicon matches between two mentions in the same sentence with
confidence  c = clamp(0.85 - 0.04 * words_between, 0.1, 0.95); plain co-occurrence within 6 words
is emitted as ``co_occurs_with`` with c = clamp(0.45 - 0.04 * words_between, 0.1, 0.45).
"""
from __future__ import annotations

import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from typing import Final, Iterable, Protocol, Sequence

from tools.mcp_schemas import Entity, EntityType, Relation

__all__ = ["Mention", "EntityExtractor", "RegexEntityExtractor", "build_graph", "canonical_name", "entity_id"]

ENTITY_NS: Final = uuid.UUID("0d8f9a52-3a7e-5c1b-8e21-4d9b6a0c5e77")
_PRIORITY: Final = {EntityType.CLAUSE: 0, EntityType.ORG: 1, EntityType.PERSON: 2, EntityType.JURISDICTION: 3,
                    EntityType.TECH_STACK: 4, EntityType.METRIC: 5}

_JURISDICTIONS: Final = (
    "United States", "United Kingdom", "European Union", "India", "Singapore", "Germany", "France", "Canada", "Australia",
    "Japan", "China", "Brazil", "Ireland", "Switzerland", "Netherlands", "Spain", "Italy", "Mexico", "South Africa",
    "United Arab Emirates", "Delaware", "California", "New York", "Texas", "Florida", "Washington", "Illinois", "Massachusetts",
    "Karnataka", "Maharashtra", "Tamil Nadu", "Ontario", "Quebec", "England", "Scotland", "Wales",
)
_TECH: Final = (
    "Python", "Java", "JavaScript", "TypeScript", "Go", "Rust", "C++", "Kubernetes", "Docker", "PostgreSQL", "MySQL", "MongoDB",
    "Redis", "Kafka", "Neo4j", "Qdrant", "LanceDB", "Elasticsearch", "PyTorch", "TensorFlow", "React", "Node.js", "FastAPI",
    "Django", "Flask", "AWS", "Azure", "GCP", "Terraform", "SharePoint", "OneDrive", "Snowflake", "Databricks", "Spark",
    "GraphQL", "gRPC", "OAuth2", "SQLite", "Linux", "Windows", "PyMuPDF", "Pydantic", "NumPy", "SciPy",
)
_PATTERNS: Final[list[tuple[EntityType, re.Pattern[str]]]] = [
    (EntityType.CLAUSE, re.compile(r"\b(?:Section|Article|Clause|Schedule|Annex|Appendix|Exhibit)\s+\d+(?:\.\d+)*(?:\([a-z0-9]+\))*")),
    (EntityType.ORG, re.compile(
        r"\b(?:[A-Z][A-Za-z&\-]*\.?)(?:\s+[A-Z][A-Za-z&\-]*\.?){0,4}\s+(?:Inc\.?|LLC|Ltd\.?|Corp\.?|Corporation|GmbH|PLC|LLP|Co\.|Company|Foundation|University|Bank|Group|Limited)(?=\W|$)")),
    (EntityType.PERSON, re.compile(r"\b(?:Mr|Mrs|Ms|Dr|Prof|Hon|Sir)\.?\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2}")),
    (EntityType.JURISDICTION, re.compile(r"\b(?:" + "|".join(re.escape(j) for j in sorted(_JURISDICTIONS, key=len, reverse=True)) + r")\b")),
    (EntityType.TECH_STACK, re.compile(r"(?<![\w.])(?:" + "|".join(re.escape(t) for t in sorted(_TECH, key=len, reverse=True)) + r")(?![\w])")),
    (EntityType.METRIC, re.compile(
        r"[$€£¥]\s?\d[\d,]*(?:\.\d+)?(?:\s?(?:million|billion|trillion|bn|[mkMKB])\b)?"
        r"|\b\d+(?:[.,]\d+)*\s?(?:%|percent|bps|kg|km|ms|GB|MB|TB|KB|USD|EUR|INR|GBP)(?![\w])")),
]
_LEXICON: Final = (
    ("subsidiary of", "subsidiary_of"), ("partnered with", "partnered_with"), ("headquartered in", "headquartered_in"),
    ("located in", "located_in"), ("governed by", "governed_by"), ("complies with", "complies_with"),
    ("deployed on", "deployed_on"), ("hosted on", "hosted_on"), ("built on", "built_on"), ("reports to", "reports_to"),
    ("owned by", "owned_by"), ("acquired", "acquired"), ("acquires", "acquired"), ("owns", "owns"), ("signed", "signed"),
    ("uses", "uses"), ("requires", "requires"), ("employs", "employs"),
)
_SENT: Final = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")


@dataclass
class _Agg:
    type: EntityType
    canon: str
    forms: set[str] = field(default_factory=set)
    n: int = 0
    lines: set[int] = field(default_factory=set)


@dataclass(frozen=True)
class Mention:
    type: EntityType
    surface: str
    line: int
    start: int
    end: int


class EntityExtractor(Protocol):
    def extract(self, text: str, line: int) -> list[Mention]: ...


def canonical_name(surface: str, etype: EntityType) -> str:
    s = unicodedata.normalize("NFKC", surface).strip()
    s = re.sub(r"^(?:The)\s+", "", s)
    if etype is EntityType.PERSON:
        s = re.sub(r"^(?:Mr|Mrs|Ms|Dr|Prof|Hon|Sir)\.?\s+", "", s)
    if etype is EntityType.METRIC:
        return re.sub(r"\s+", "", s).lower()
    s = re.sub(r"\s+", " ", s).rstrip(".,;:")
    return s.casefold() if etype is not EntityType.TECH_STACK else s


def entity_id(etype: EntityType, canonical: str) -> str:
    return str(uuid.uuid5(ENTITY_NS, f"{etype.value}:{canonical}"))


class RegexEntityExtractor:
    def extract(self, text: str, line: int) -> list[Mention]:
        found: list[Mention] = []
        for etype, pat in _PATTERNS:
            for m in pat.finditer(text):
                found.append(Mention(etype, m.group(0).strip(), line, m.start(), m.end()))
        found.sort(key=lambda x: (_PRIORITY[x.type], -(x.end - x.start), x.start))
        taken: list[Mention] = []
        for mnt in found:
            if all(mnt.end <= t.start or mnt.start >= t.end for t in taken):
                taken.append(mnt)
        return sorted(taken, key=lambda x: x.start)


def build_graph(lines: Iterable[tuple[int, str]], extractor: EntityExtractor | None = None) -> tuple[list[Entity], list[Relation]]:
    """``lines``: (absolute 1-based line number, text) of content lines only."""
    ext = extractor or RegexEntityExtractor()
    agg: dict[str, _Agg] = {}
    rel_agg: dict[tuple[str, str, str], tuple[float, set[int]]] = {}
    for lineno, text in lines:
        mentions = ext.extract(text, lineno)
        for mnt in mentions:
            canon = canonical_name(mnt.surface, mnt.type)
            if not canon:
                continue
            eid = entity_id(mnt.type, canon)
            rec = agg.setdefault(eid, _Agg(mnt.type, canon))
            rec.forms.add(mnt.surface)
            rec.n += 1
            rec.lines.add(lineno)
        offset = 0
        for sent in _SENT.split(text):
            s0 = text.find(sent, offset)
            offset = max(offset, s0 + len(sent)) if s0 >= 0 else offset
            sm = [m for m in mentions if s0 <= m.start and m.end <= s0 + len(sent)]
            for i in range(len(sm)):
                for j in range(i + 1, len(sm)):
                    a, b = sm[i], sm[j]
                    ia = entity_id(a.type, canonical_name(a.surface, a.type))
                    ib = entity_id(b.type, canonical_name(b.surface, b.type))
                    if ia == ib:
                        continue
                    between = text[a.end:b.start]
                    nwords = len(between.split())
                    pred, conf = None, 0.0
                    low = between.lower()
                    for phrase, norm in _LEXICON:
                        if re.search(r"\b" + re.escape(phrase) + r"\b", low) and nwords <= 8:
                            pred, conf = norm, min(0.95, max(0.1, 0.85 - 0.04 * nwords))
                            break
                    if pred is None and nwords <= 6:
                        pred, conf = "co_occurs_with", min(0.45, max(0.1, 0.45 - 0.04 * nwords))
                    if pred is None:
                        continue
                    key = (ia, pred, ib)
                    prev_conf, prev_lines = rel_agg.get(key, (0.0, set()))
                    rel_agg[key] = (max(prev_conf, conf), prev_lines | {lineno})
    entities = [
        Entity(entity_id=eid, type=r.type, canonical_name=r.canon, surface_forms=sorted(r.forms), frequency=r.n,
               line_refs=sorted(r.lines))
        for eid, r in sorted(agg.items(), key=lambda kv: (kv[1].type.value, kv[1].canon))
    ]
    relations = [Relation(subject_id=s, predicate=p, object_id=o, confidence=round(c, 4), source_lines=sorted(ls))
                 for (s, p, o), (c, ls) in sorted(rel_agg.items())]
    return entities, relations
