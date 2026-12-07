"""A notice's PDF as layout text: columns stay columns, so the concert tables
read row by row (pypdf's layout mode, close to poppler's ``pdftotext -layout``)."""
from __future__ import annotations

import io

from pypdf import PdfReader


#: Between two pages: each page has its own footnotes under its own rule.
PAGE_BREAK = "\f"


def pdf_text(data: bytes) -> tuple[str, int]:
    """The text of every page, in order, pages apart by a form feed; and
    the page count."""
    reader = PdfReader(io.BytesIO(data))
    pages = [page.extract_text(extraction_mode="layout") or "" for page in reader.pages]
    return f"\n{PAGE_BREAK}\n".join(pages), len(pages)
