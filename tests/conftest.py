"""Shared pytest configuration: make the repo root and ``evals`` importable (no installation needed)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT, ROOT / "evals"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
