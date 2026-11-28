"""Idempotent SQLite checkpoint ledger keyed by ``doc_id`` (WAL mode) + JSONL audit mirror.

Guarantees for interrupted bulk runs:
  * ``claim`` is idempotent - a COMPLETE / QUARANTINED document is never claimed again;
  * ``sources`` maps ``SHA256(normalised URI || version token)`` -> ``doc_id`` so a resumed
    run skips a document *before* downloading it;
  * ``is_complete_verified`` re-hashes the on-disk artifact pair, so a deleted or tampered
    file is re-processed rather than trusted;
  * ``reset_stale_running`` returns rows left RUNNING by a dead process to PENDING.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Final, Iterator

from scripts.integrity import (
    canonical_json,
    json_companion_sha256,
    normalize_uri,
    sha256_bytes,
    state_fingerprint,
    verify_pair,
)
from tools.mcp_schemas import JobStatus

__all__ = ["StateError", "ClaimResult", "JobRow", "CheckpointLedger", "source_key", "canonical_json", "state_fingerprint", "STAGES"]

STAGES: Final = ("claimed", "fetched", "extracted", "verified", "emitted", "sunk")
_TERMINAL: Final = (JobStatus.COMPLETE.value, JobStatus.QUARANTINED.value)

_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS jobs (
    doc_id TEXT PRIMARY KEY,
    source_uri TEXT NOT NULL,
    status TEXT NOT NULL,
    stage TEXT NOT NULL,
    md_sha256 TEXT,
    json_sha256 TEXT,
    md_path TEXT,
    json_path TEXT,
    gate_failures TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sources (
    source_key TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
"""


class StateError(Exception):
    """Ledger misuse (unknown doc_id, invalid stage...)."""


def source_key(uri: str, version_token: str) -> str:
    return sha256_bytes(f"{normalize_uri(uri)}\x1f{version_token}".encode("utf-8"))


@dataclass(frozen=True)
class ClaimResult:
    acquired: bool
    status: JobStatus
    attempts: int


@dataclass(frozen=True)
class JobRow:
    doc_id: str
    source_uri: str
    status: JobStatus
    stage: str
    md_sha256: str | None
    json_sha256: str | None
    md_path: str | None
    json_path: str | None
    gate_failures: list[str]
    attempts: int
    error: str | None
    updated_at: float


class CheckpointLedger:
    def __init__(self, path: str | Path, *, jsonl_mirror: str | Path | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.path = str(path)
        self._clock = clock
        self._lock = threading.RLock()
        self._active: set[str] = set()
        self._mirror = Path(jsonl_mirror) if jsonl_mirror else None
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def __enter__(self) -> "CheckpointLedger":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _mirror_event(self, doc_id: str, event: str, **fields: Any) -> None:
        if self._mirror is None:
            return
        rec = {"ts": self._clock(), "doc_id": doc_id, "event": event, **fields}
        with self._lock, self._mirror.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True, default=str) + "\n")

    @staticmethod
    def _row(r: sqlite3.Row) -> JobRow:
        return JobRow(r["doc_id"], r["source_uri"], JobStatus(r["status"]), r["stage"], r["md_sha256"], r["json_sha256"],
                      r["md_path"], r["json_path"], json.loads(r["gate_failures"] or "[]"), r["attempts"], r["error"], r["updated_at"])

    def get(self, doc_id: str) -> JobRow | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM jobs WHERE doc_id=?", (doc_id,)).fetchone()
        return self._row(r) if r else None

    def claim(self, doc_id: str, source_uri: str, *, force: bool = False) -> ClaimResult:
        """Claim a document. ``force`` re-claims a terminal row whose artifacts failed verification."""
        with self._lock:
            if doc_id in self._active:
                return ClaimResult(False, JobStatus.RUNNING, 0)
            self._db.execute("BEGIN IMMEDIATE")
            try:
                r = self._db.execute("SELECT status, attempts FROM jobs WHERE doc_id=?", (doc_id,)).fetchone()
                if r is not None and r["status"] in _TERMINAL and not force:
                    self._db.execute("COMMIT")
                    return ClaimResult(False, JobStatus(r["status"]), r["attempts"])
                attempts = (r["attempts"] if r else 0) + 1
                self._db.execute(
                    "INSERT INTO jobs(doc_id, source_uri, status, stage, attempts, updated_at) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(doc_id) DO UPDATE SET status=excluded.status, stage=excluded.stage, "
                    "attempts=excluded.attempts, error=NULL, updated_at=excluded.updated_at",
                    (doc_id, source_uri, JobStatus.RUNNING.value, "claimed", attempts, self._clock()),
                )
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._active.add(doc_id)
        self._mirror_event(doc_id, "claim", attempts=attempts, source_uri=source_uri)
        return ClaimResult(True, JobStatus.RUNNING, attempts)

    def advance(self, doc_id: str, stage: str) -> None:
        if stage not in STAGES:
            raise StateError(f"unknown stage {stage!r}")
        with self._lock:
            cur = self._db.execute("UPDATE jobs SET stage=?, updated_at=? WHERE doc_id=?", (stage, self._clock(), doc_id))
            if cur.rowcount == 0:
                raise StateError(f"unknown doc_id {doc_id}")
        self._mirror_event(doc_id, "advance", stage=stage)

    def complete(self, doc_id: str, *, status: JobStatus, md_sha256: str, json_sha256: str, md_path: str,
                 json_path: str, gate_failures: list[str] | None = None) -> None:
        if status not in (JobStatus.COMPLETE, JobStatus.QUARANTINED):
            raise StateError("complete() requires COMPLETE or QUARANTINED")
        with self._lock:
            cur = self._db.execute(
                "UPDATE jobs SET status=?, stage=?, md_sha256=?, json_sha256=?, md_path=?, json_path=?, "
                "gate_failures=?, error=NULL, updated_at=? WHERE doc_id=?",
                (status.value, "sunk", md_sha256, json_sha256, md_path, json_path,
                 json.dumps(gate_failures or []), self._clock(), doc_id),
            )
            if cur.rowcount == 0:
                raise StateError(f"unknown doc_id {doc_id}")
            self._active.discard(doc_id)
        self._mirror_event(doc_id, "complete", status=status.value, md_sha256=md_sha256, json_sha256=json_sha256)

    def fail(self, doc_id: str, error: str) -> None:
        with self._lock:
            self._db.execute("UPDATE jobs SET status=?, error=?, updated_at=? WHERE doc_id=?",
                             (JobStatus.FAILED.value, error[:2000], self._clock(), doc_id))
            self._active.discard(doc_id)
        self._mirror_event(doc_id, "fail", error=error[:500])

    def release(self, doc_id: str) -> None:
        with self._lock:
            self._active.discard(doc_id)

    def register_source(self, key: str, doc_id: str) -> None:
        with self._lock:
            self._db.execute("INSERT INTO sources(source_key, doc_id) VALUES(?,?) "
                             "ON CONFLICT(source_key) DO UPDATE SET doc_id=excluded.doc_id", (key, doc_id))

    def lookup_source(self, key: str) -> str | None:
        with self._lock:
            r = self._db.execute("SELECT doc_id FROM sources WHERE source_key=?", (key,)).fetchone()
        return r["doc_id"] if r else None

    def reset_stale_running(self) -> int:
        """Rows RUNNING with no live claimant in this process -> PENDING (call at resume start)."""
        with self._lock:
            keep = tuple(self._active)
            q = "UPDATE jobs SET status=?, updated_at=? WHERE status=?"
            args: list[Any] = [JobStatus.PENDING.value, self._clock(), JobStatus.RUNNING.value]
            if keep:
                q += f" AND doc_id NOT IN ({','.join('?' * len(keep))})"
                args.extend(keep)
            return self._db.execute(q, args).rowcount

    def pending(self) -> list[JobRow]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM jobs WHERE status NOT IN (?,?) ORDER BY doc_id", _TERMINAL).fetchall()
        return [self._row(r) for r in rows]

    def counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._db.execute("SELECT status, COUNT(*) c FROM jobs GROUP BY status").fetchall()
        return {r["status"]: r["c"] for r in rows}

    def terminal_entries(self) -> list[tuple[str, str, str]]:
        """(doc_id, md_sha256, json_sha256) of every finished document (Merkle leaves)."""
        with self._lock:
            rows = self._db.execute("SELECT doc_id, md_sha256, json_sha256 FROM jobs WHERE status IN (?,?) ORDER BY doc_id",
                                    _TERMINAL).fetchall()
        return [(r["doc_id"], r["md_sha256"], r["json_sha256"]) for r in rows]

    def iter_rows(self) -> Iterator[JobRow]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM jobs ORDER BY doc_id").fetchall()
        for r in rows:
            yield self._row(r)

    def is_complete_verified(self, doc_id: str, out_dir: str | Path) -> bool:
        """True iff the job is terminal AND the on-disk pair still verifies (bijection + hashes)."""
        row = self.get(doc_id)
        if row is None or row.status.value not in _TERMINAL:
            return False
        out = Path(out_dir)
        md_p, js_p = out / f"{doc_id}.md", out / f"{doc_id}.json"
        if not md_p.is_file() or not js_p.is_file():
            return False
        try:
            md_text = md_p.read_text(encoding="utf-8")
            obj = json.loads(js_p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if verify_pair(md_text, obj, md_filename=md_p.name):
            return False
        return json_companion_sha256(obj) == row.json_sha256
