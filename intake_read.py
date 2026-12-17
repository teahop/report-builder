"""Local text extraction for real-case files (SPEC-real-case-intake §4).

PDF via pdfminer.six, Word via python-docx, plain text as-is. No model call and
no network: the text never leaves this process here. A file that cannot be
read is *flagged*, never raised — one bad file must not stop a case.

Tables keep row order as text (cells joined with `` | ``); no structure is
attempted. ``Source.content`` is the exact string later checks compare quotes
against, so whatever this returns is what the ledger is validated against.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

SUPPORTED_SUFFIXES = (".pdf", ".docx", ".txt")
MAX_BYTES = 25 * 1024 * 1024
# A page with fewer readable characters than this is treated as an image (scan).
MIN_CHARS_PER_PAGE = 40
MIN_CHARS_TOTAL = 40

# Warning codes → plain-language reason. Codes are stable for tooling.
WARNINGS: dict[str, str] = {
    "no_readable_text": "This looks like a scan or image; no readable text was found.",
    "little_readable_text": "Some pages have almost no readable text (possibly scanned pages).",
    "password_protected": "The file is password-protected.",
    "unreadable_file": "The file could not be opened; it may be damaged.",
    "unsupported_type": "This file type is not supported (use PDF, Word .docx, or .txt).",
    "too_large": "The file is larger than the 25 MB limit.",
    "empty_file": "The file is empty.",
}
# A file with any of these has no usable text and needs attention.
BLOCKING_WARNINGS = frozenset(
    {
        "no_readable_text",
        "password_protected",
        "unreadable_file",
        "unsupported_type",
        "too_large",
        "empty_file",
    }
)


@dataclass
class ReadResult:
    text: str
    kind: str
    page_count: int | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def char_count(self) -> int:
        return len(self.text)

    @property
    def needs_attention(self) -> bool:
        return any(code in BLOCKING_WARNINGS for code in self.warnings)

    def reasons(self) -> list[str]:
        return [WARNINGS.get(code, code) for code in self.warnings]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x0c", "\n\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _readable_chars(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def read_txt(path: Path) -> ReadResult:
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    return ReadResult(text=_normalize(text), kind="txt")


def read_docx(path: Path) -> ReadResult:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    try:
        document = Document(str(path))
    except Exception:  # python-docx raises several types for a damaged package
        return ReadResult(text="", kind="docx", warnings=["unreadable_file"])

    lines: list[str] = []
    for child in document.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            lines.append(Paragraph(child, document).text)
        elif tag == "tbl":
            for row in Table(child, document).rows:
                cells: list[str] = []
                for cell in row.cells:
                    value = " ".join(cell.text.split())
                    # Merged cells repeat; keep one copy so row text stays honest.
                    if not cells or cells[-1] != value:
                        cells.append(value)
                if any(cells):
                    lines.append(" | ".join(cells))
            lines.append("")
    return ReadResult(text=_normalize("\n".join(lines)), kind="docx")


def read_pdf(path: Path) -> ReadResult:
    from pdfminer.high_level import extract_text
    from pdfminer.pdfdocument import PDFEncryptionError, PDFPasswordIncorrect
    from pdfminer.pdfpage import PDFPage

    try:
        with path.open("rb") as handle:
            page_count = sum(1 for _ in PDFPage.get_pages(handle))
        # pdfminer ends every page with a form feed; one parse, split per page.
        pages = extract_text(str(path)).split("\x0c")[:page_count] if page_count else []
    except (PDFPasswordIncorrect, PDFEncryptionError):
        return ReadResult(text="", kind="pdf", warnings=["password_protected"])
    except Exception as exc:  # pdfminer raises PSException / PDFSyntaxError / ValueError
        if "encrypt" in type(exc).__name__.lower() or "password" in str(exc).lower():
            return ReadResult(text="", kind="pdf", warnings=["password_protected"])
        return ReadResult(text="", kind="pdf", warnings=["unreadable_file"])

    warnings: list[str] = []
    text = _normalize("\n\n".join(pages))
    if page_count == 0:
        warnings.append("unreadable_file")
    elif _readable_chars(text) < max(MIN_CHARS_TOTAL, page_count * MIN_CHARS_PER_PAGE // 4):
        warnings.append("no_readable_text")
    else:
        thin = sum(1 for page in pages if _readable_chars(page) < MIN_CHARS_PER_PAGE)
        if thin:
            warnings.append("little_readable_text")
    return ReadResult(text=text, kind="pdf", page_count=page_count, warnings=warnings)


def read_document(path: Path) -> ReadResult:
    """Read one case file. Never raises for a bad file; returns warnings instead."""

    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        return ReadResult(text="", kind=suffix.lstrip(".") or "unknown", warnings=["unsupported_type"])
    size = path.stat().st_size
    if size == 0:
        return ReadResult(text="", kind=suffix.lstrip("."), warnings=["empty_file"])
    if size > MAX_BYTES:
        return ReadResult(text="", kind=suffix.lstrip("."), warnings=["too_large"])
    if suffix == ".pdf":
        result = read_pdf(path)
    elif suffix == ".docx":
        result = read_docx(path)
    else:
        result = read_txt(path)
    if not result.warnings and _readable_chars(result.text) == 0:
        result.warnings.append("empty_file" if result.kind != "pdf" else "no_readable_text")
    return result
