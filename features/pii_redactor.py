"""Opt-in PII detection / redaction for compliance-tier Markdown output.

Detectors: EMAIL, PHONE, US_SSN, CREDIT_CARD (Luhn), IN_AADHAAR (Verhoeff), IN_PAN, IPV4.
Findings never store the raw value - only the type, the 1-based line and the first 12 hex
chars of SHA-256(value). Redaction replaces the value with ``[REDACTED:TYPE]``. The judge
applies the *same* redactor to the PDF reference text so eta is computed on equal footing.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Callable, Final

__all__ = ["PIIFinding", "redact_text", "luhn_valid", "verhoeff_valid"]


@dataclass(frozen=True)
class PIIFinding:
    pii_type: str
    line: int
    sha256_prefix: str


def luhn_valid(digits: str) -> bool:
    s = [int(c) for c in digits if c.isdigit()]
    if not 13 <= len(s) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(s)):
        if i % 2:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


_D: Final = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5], [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
    [3, 4, 0, 1, 2, 8, 9, 5, 6, 7], [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
    [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3], [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
    [9, 8, 7, 6, 5, 4, 3, 2, 1, 0],
]
_P: Final = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4], [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
    [8, 9, 1, 6, 0, 4, 3, 5, 2, 7], [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
    [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8],
]


def verhoeff_valid(num: str) -> bool:
    digits = [int(c) for c in num if c.isdigit()]
    if len(digits) != 12:
        return False
    c = 0
    for i, d in enumerate(reversed(digits)):
        c = _D[c][_P[i % 8][d]]
    return c == 0


def _always(_: str) -> bool:
    return True


_DETECTORS: Final[list[tuple[str, re.Pattern[str], Callable[[str], bool]]]] = [
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"), _always),
    ("CREDIT_CARD", re.compile(r"\b(?:\d[ \-]?){13,19}\b"), luhn_valid),
    ("IN_AADHAAR", re.compile(r"\b\d{4}\s?\d{4}\s?\d{4}\b"), verhoeff_valid),
    ("US_SSN", re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b"), _always),
    ("IN_PAN", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b"), _always),
    ("PHONE", re.compile(r"(?<!\w)(?:\+\d{1,3}[ \-]?)?(?:\(\d{2,4}\)[ \-]?)?\d{3,4}[ \-]\d{3,4}(?:[ \-]\d{2,4})?(?!\w)"), lambda s: 9 <= sum(c.isdigit() for c in s) <= 15),
    ("IPV4", re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b"), _always),
]


def redact_text(text: str) -> tuple[str, list[PIIFinding]]:
    """Redact PII in ``text``; returns (redacted_text, findings) with 1-based line numbers."""
    findings: list[PIIFinding] = []
    out_lines: list[str] = []
    for lineno, line in enumerate(text.split("\n"), start=1):
        taken: list[tuple[int, int]] = []
        repl: list[tuple[int, int, str]] = []
        for kind, pat, ok in _DETECTORS:
            for m in pat.finditer(line):
                s, e = m.span()
                if any(s < te and e > ts for ts, te in taken) or not ok(m.group(0)):
                    continue
                taken.append((s, e))
                repl.append((s, e, kind))
                findings.append(PIIFinding(kind, lineno, hashlib.sha256(m.group(0).encode("utf-8")).hexdigest()[:12]))
        for s, e, kind in sorted(repl, reverse=True):
            line = line[:s] + f"[REDACTED:{kind}]" + line[e:]
        out_lines.append(line)
    return "\n".join(out_lines), findings
