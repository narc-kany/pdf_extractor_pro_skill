"""Deterministic bijective artifact mapping.

    doc_id = UUIDv5(NAMESPACE_OID, SHA256(B) || Normalize(U) || tau)

where ``||`` is an unambiguous concatenation (fields joined by U+001F).

Cross-hash fixed point (resolves the md<->json circular reference):
    markdown_sha256       = SHA256(MD body)                (frontmatter excluded)
    json_companion_sha256 = SHA256(canonical_json(JSON))   (JSON embeds markdown_sha256)
The frontmatter carries ``json_companion_sha256``; the JSON carries ``markdown_sha256``.

Batch integrity uses a Merkle tree over sorted leaves ``doc_id || md_sha || json_sha``.
UUIDv5 has 122 random bits: collision probability for n documents is
p ~= n(n-1)/2 / 2**122 (``collision_probability``).
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, BinaryIO, Final, Sequence
from urllib.parse import unquote, urlsplit

NAMESPACE: Final = uuid.NAMESPACE_OID
_BLOCK: Final = 1 << 20
_SEP: Final = "\x1f"
FRONTMATTER_RE: Final = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
FRONTMATTER_TEMPLATE: Final = 'document_id: "{doc_id}"\njson_companion_sha256: "{sha}"'


class IntegrityError(Exception):
    """Raised when an artifact pair fails verification."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_stream(stream: BinaryIO) -> str:
    """Hash a binary stream in 1 MiB blocks (never materialises the whole file)."""
    h = hashlib.sha256()
    while True:
        block = stream.read(_BLOCK)
        if not block:
            break
        h.update(block)
    return h.hexdigest()


def normalize_uri(uri: str) -> str:
    """Canonical URI: lowercase scheme/host, percent-decoded POSIX path, no query/fragment."""
    if re.match(r"^[A-Za-z]:[\\/]", uri):
        return "file:///" + PureWindowsPath(uri).as_posix()
    parts = urlsplit(uri)
    scheme = (parts.scheme or "file").lower()
    host = (parts.netloc or "").lower()
    path = PurePosixPath("/" + unquote(parts.path).lstrip("/")).as_posix() if parts.path else ""
    path = re.sub(r"/{2,}", "/", path)
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    return f"{scheme}://{host}{path}"


def epoch_seconds(value: datetime | float | int | str) -> int:
    """Modification epoch tau as integer UTC seconds."""
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    if isinstance(value, str):
        return epoch_seconds(datetime.fromisoformat(value.replace("Z", "+00:00")))
    return int(value)


def compute_doc_id(sha256_hex: str, uri: str, tau: int) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", sha256_hex):
        raise ValueError("sha256_hex must be 64 lowercase hex chars")
    name = _SEP.join((sha256_hex, normalize_uri(uri), str(int(tau))))
    return str(uuid.uuid5(NAMESPACE, name))


def collision_probability(n: int) -> float:
    return (n * (n - 1) / 2.0) / float(2**122)


def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def state_fingerprint(obj: Any) -> str:
    return sha256_bytes(canonical_json(obj))


def split_frontmatter(md: str) -> tuple[dict[str, str], str]:
    m = FRONTMATTER_RE.match(md)
    if not m:
        return {}, md
    meta: dict[str, str] = {}
    for line in m.group(1).split("\n"):
        key, _, val = line.partition(":")
        meta[key.strip()] = val.strip().strip('"')
    return meta, md[m.end():]


def markdown_body_sha256(md: str) -> str:
    return sha256_bytes(split_frontmatter(md)[1].encode("utf-8"))


def json_companion_sha256(json_obj: Any) -> str:
    return sha256_bytes(canonical_json(json_obj))


def render_frontmatter(doc_id: str, json_sha: str) -> str:
    return "---\n" + FRONTMATTER_TEMPLATE.format(doc_id=doc_id, sha=json_sha) + "\n---\n"


FRONTMATTER_BYTES: Final = len(render_frontmatter("0" * 36, "0" * 64).encode("utf-8"))
FRONTMATTER_LINES: Final = render_frontmatter("0" * 36, "0" * 64).count("\n")


def verify_pair(md_text: str, json_obj: dict[str, Any], *, md_filename: str | None = None) -> list[str]:
    """Return a list of violations (empty list == bijection holds)."""
    errs: list[str] = []
    meta, body = split_frontmatter(md_text)
    doc_id = json_obj.get("document_id")
    if meta.get("document_id") != doc_id:
        errs.append("frontmatter document_id != json document_id")
    comp = json_obj.get("companion_markdown_file", {})
    if comp.get("filename") != f"{doc_id}.md":
        errs.append("companion_markdown_file.filename != {doc_id}.md")
    if md_filename is not None and md_filename != f"{doc_id}.md":
        errs.append("markdown filename != {doc_id}.md")
    body_sha = sha256_bytes(body.encode("utf-8"))
    if json_obj.get("markdown_sha256") != body_sha or comp.get("sha256") != body_sha:
        errs.append("markdown body sha256 mismatch")
    if comp.get("bytes") != len(body.encode("utf-8")):
        errs.append("markdown body byte size mismatch")
    if json_obj.get("markdown_companion_uri") != f"{doc_id}.md":
        errs.append("markdown_companion_uri != {doc_id}.md")
    if meta.get("json_companion_sha256") != json_companion_sha256(json_obj):
        errs.append("json_companion_sha256 mismatch")
    return errs


def _leaf(doc_id: str, md_sha: str, json_sha: str) -> bytes:
    return hashlib.sha256(b"\x00" + _SEP.join((doc_id, md_sha, json_sha)).encode()).digest()


def _node(a: bytes, b: bytes) -> bytes:
    return hashlib.sha256(b"\x01" + a + b).digest()


def merkle_root(entries: Sequence[tuple[str, str, str]]) -> str:
    """Merkle root over entries sorted by doc_id; odd levels duplicate the last node."""
    if not entries:
        return sha256_bytes(b"")
    level = [_leaf(*e) for e in sorted(entries)]
    while len(level) > 1:
        if len(level) % 2:
            level.append(level[-1])
        level = [_node(level[i], level[i + 1]) for i in range(0, len(level), 2)]
    return level[0].hex()


def merkle_proof(entries: Sequence[tuple[str, str, str]], doc_id: str) -> list[tuple[str, str]]:
    """Inclusion proof for doc_id: list of (side, hex) with side L or R."""
    ordered = sorted(entries)
    idx = next((i for i, e in enumerate(ordered) if e[0] == doc_id), -1)
    if idx < 0:
        raise KeyError(doc_id)
    level = [_leaf(*e) for e in ordered]
    proof: list[tuple[str, str]] = []
    while len(level) > 1:
        if len(level) % 2:
            level.append(level[-1])
        sib = idx ^ 1
        proof.append(("L" if sib < idx else "R", level[sib].hex()))
        level = [_node(level[i], level[i + 1]) for i in range(0, len(level), 2)]
        idx //= 2
    return proof


def verify_merkle_proof(entry: tuple[str, str, str], proof: Sequence[tuple[str, str]], root: str) -> bool:
    cur = _leaf(*entry)
    for side, hx in proof:
        sib = bytes.fromhex(hx)
        cur = _node(sib, cur) if side == "L" else _node(cur, sib)
    return cur.hex() == root
