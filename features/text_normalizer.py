"""Text normalisation shared by the Markdown emitter and the evaluation judges.

Pipeline (applied symmetrically to the PDF layer and to the emitted Markdown):

    NFKC -> ligature expansion -> soft-hyphen removal -> line-end de-hyphenation
         -> whitespace removal -> Unicode grapheme-cluster segmentation (``\\X``)

``eta`` and ``D_KL`` in ``evals/judges.py`` are computed over these grapheme
sequences, so both sides of every comparison go through exactly one code path.
"""
from __future__ import annotations

import html
import re
import unicodedata
from typing import Final

import regex

__all__ = [
    "UNICODE_TO_LATEX",
    "normalize_text",
    "graphemes",
    "strip_markdown",
    "latex_to_plain",
    "md_escape_inline",
    "md_unescape",
    "FRONTMATTER_RE",
]

LIGATURES: Final[dict[str, str]] = {
    "ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl",
    "ﬅ": "st", "ﬆ": "st", "Ĳ": "IJ", "ĳ": "ij", "Œ": "OE", "œ": "oe",
    "Æ": "AE", "æ": "ae",
}
_DEHYPHEN: Final = re.compile(r"(?<=[A-Za-z])-\s+(?=[a-z])")
_WS: Final = re.compile(r"\s+")
_GRAPHEME: Final = regex.compile(r"\X")
FRONTMATTER_RE: Final = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)

UNICODE_TO_LATEX: Final[dict[str, str]] = {
    "α": r"\alpha", "β": r"\beta", "γ": r"\gamma", "δ": r"\delta", "ε": r"\epsilon",
    "θ": r"\theta", "λ": r"\lambda", "μ": r"\mu", "π": r"\pi", "σ": r"\sigma",
    "τ": r"\tau", "φ": r"\phi", "ω": r"\omega", "Δ": r"\Delta", "Σ": r"\Sigma",
    "Ω": r"\Omega", "Π": r"\Pi", "Γ": r"\Gamma", "Θ": r"\Theta",
    "∑": r"\sum", "∏": r"\prod", "∫": r"\int", "√": r"\sqrt", "∞": r"\infty",
    "∂": r"\partial", "∇": r"\nabla", "≤": r"\leq", "≥": r"\geq", "≠": r"\neq",
    "≈": r"\approx", "≡": r"\equiv", "±": r"\pm", "×": r"\times", "÷": r"\div",
    "·": r"\cdot", "∈": r"\in", "∉": r"\notin", "⊂": r"\subset", "⊆": r"\subseteq",
    "∪": r"\cup", "∩": r"\cap", "→": r"\rightarrow", "←": r"\leftarrow",
    "⇒": r"\Rightarrow", "∀": r"\forall", "∃": r"\exists", "∅": r"\emptyset",
    "∝": r"\propto",
}
_LATEX_TO_UNICODE: Final[dict[str, str]] = {v: k for k, v in UNICODE_TO_LATEX.items()}


def normalize_text(text: str) -> str:
    """NFKC + ligatures + de-hyphenation + whitespace collapse (single spaces)."""
    for src, dst in LIGATURES.items():
        text = text.replace(src, dst)
    text = unicodedata.normalize("NFKC", text).replace("­", "")
    text = _DEHYPHEN.sub("", text)
    return _WS.sub(" ", text).strip()


def graphemes(text: str) -> list[str]:
    """Normalised non-whitespace grapheme clusters of ``text``."""
    return [g for g in _GRAPHEME.findall(normalize_text(text)) if not g.isspace()]


def latex_to_plain(latex: str) -> str:
    """Map emitted LaTeX back to the plain symbol stream the PDF layer carries."""
    out = re.sub(r"\\[A-Za-z]+ ?", lambda m: _LATEX_TO_UNICODE.get(m.group(0).rstrip(), m.group(0).rstrip()[1:]), latex)
    out = re.sub(r"\\([%#&$])", r"\1", out)
    return re.sub(r"[\^_{}]", "", out)


_ESC_CHARS: Final = re.compile(r"\\(.)", re.DOTALL)
_LINE_START: Final = re.compile(r"^(#{1,6}(\s|$)|[-*+](\s|$)|>|\d+[.)](\s|$)|\||\$\$|<!--|---)")


def md_escape_inline(text: str) -> str:
    """Escape backslashes and neutralise line-start Markdown constructs (reversible)."""
    text = text.replace("\\", "\\\\")
    if _LINE_START.match(text):
        text = "\\" + text
    return text


def md_unescape(text: str) -> str:
    return _ESC_CHARS.sub(lambda m: m.group(1), text)


_HTML_TAG: Final = re.compile(r"</?(?:table|thead|tbody|tr|td|th|br)(?:\s+(?:colspan|rowspan)=\"\d+\")*\s*/?>")
_SEP_ROW: Final = re.compile(r"^\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-*:?\s*$")


def strip_markdown(md: str) -> str:
    """Remove Markdown/HTML syntax emitted by :mod:`features.markdown_emitter`.

    Returns the text content only (headings, table pipes/separators, quote markers,
    comments, YAML frontmatter and ``$$`` equation fences removed; LaTeX mapped back
    to plain symbols).
    """
    md = FRONTMATTER_RE.sub("", md, count=1)
    md = re.sub(r"<!--.*?-->", "", md, flags=re.DOTALL)
    out: list[str] = []
    in_eq = False
    eq_buf: list[str] = []
    for raw in md.split("\n"):
        line = raw
        if line.strip() == "$$":
            if in_eq:
                out.append(latex_to_plain(" ".join(eq_buf)))
                eq_buf = []
            in_eq = not in_eq
            continue
        if in_eq:
            eq_buf.append(line)
            continue
        if _SEP_ROW.match(line.strip()) and "|" in line:
            continue
        if line.startswith("|"):
            cells = _split_row(line)
            out.append(" ".join(md_unescape(c) for c in cells))
            continue
        if line.lstrip().startswith("<") and _HTML_TAG.search(line):
            cleaned = _HTML_TAG.sub(" ", line)
            out.append(html.unescape(cleaned))
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            line = m.group(2)
        elif line.startswith("> "):
            line = line[2:]
        out.append(md_unescape(line))
    return "\n".join(out)


def _split_row(line: str) -> list[str]:
    inner = line.strip()
    if inner.startswith("|"):
        inner = inner[1:]
    if inner.endswith("|") and not inner.endswith("\\|"):
        inner = inner[:-1]
    parts: list[str] = []
    cur: list[str] = []
    i = 0
    while i < len(inner):
        ch = inner[i]
        if ch == "\\" and i + 1 < len(inner):
            cur.append(ch + inner[i + 1])
            i += 2
            continue
        if ch == "|":
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    parts.append("".join(cur))
    return parts
