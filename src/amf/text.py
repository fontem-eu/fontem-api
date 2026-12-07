"""A notice's PDF as layout text: columns stay columns, so the concert tables
read row by row (pypdf's layout mode, close to poppler's ``pdftotext -layout``)."""
from __future__ import annotations

import io

from pypdf import PdfReader


def pdf_text(data: bytes) -> tuple[str, int]:
    """The text of every page, in order, and the page count."""
    reader = PdfReader(io.BytesIO(data))
    pages = [page.extract_text(extraction_mode="layout") or "" for page in reader.pages]
    return "\n".join(pages), len(pages)
