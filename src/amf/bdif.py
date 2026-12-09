"""The AMF's BDIF base: its index of publications and their documents, read
gently and kept once.

Two endpoints, found in the BDIF web app (2026-12-06):

``GET /back/api/v1/informations?TypesInformation=SPDE&DateDebut=…&DateFin=…&From=…&Size=…``
    the publications of a type in a window, as JSON: ``total`` and
    ``result`` (each with ``numero``, its dates, ``societes`` -- the company
    concerned, by the AMF's own ``jeton`` -- and ``documents[].path``). A
    query counts at most 10,000 results, so windows are a year or less
    (2006-2026: 800 to 1,600 threshold notices a year).
``GET /back/api/v1/documents/{year}/{numero}/{file}``
    a document (the notice is a PDF of about 100 KB).

The AMF's terms allow personal, educational, associative or professional
reuse, with credit ("©Autorité des marchés financiers – droits réservés")
and no misleading alteration; nothing addresses automated access. So:
one connection, a pause between requests, back-off when refused, and every
file kept in a cache that every environment reads (``Cache``), never
fetched twice.
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable, Iterator
from datetime import date, datetime, time as dtime, timezone
from pathlib import Path
from typing import Any

import requests

from src.etl._http import with_headers

logger = logging.getLogger(__name__)

BASE = "https://bdif.amf-france.org/back/api/v1"
#: The BDIF type of threshold-crossing notices (and the intents, exemptions,
#: pacts and corrections published with them).
SPDE = "SPDE"
#: The most a query counts; a window that reaches it is too wide.
CAP = 10_000
PAGE_SIZE = 100
#: Seconds between two requests, and the waits after a refusal.
PAUSE = 2.0
BACKOFF = (30, 60, 120, 240)


_NOTICES, _NUMERO, _UTF8 = "notices", "numero", "utf-8"


class WindowTooWide(RuntimeError):
    """A window holds more publications than one query counts."""


class Bdif:
    """One connection to BDIF, paced."""

    def __init__(self, *, pause: float = PAUSE, timeout: int = 60,
                 session: requests.Session | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._session = session or requests.Session()
        self._session.headers.update(with_headers({"Accept": "application/json, application/pdf"}))
        self._pause = pause
        self._timeout = timeout
        self._sleep = sleep
        self._last = 0.0
        self.requests = 0

    def _get(self, url: str, params: dict | None = None) -> requests.Response:
        """GET once the pause has passed; a timeout, a refused connection, a
        429 or a 5xx is retried after a growing wait, up to BACKOFF's length."""
        for attempt in range(len(BACKOFF) + 1):
            wait = self._pause - (time.monotonic() - self._last)
            if wait > 0:
                self._sleep(wait)
            self._last = time.monotonic()
            self.requests += 1
            try:
                resp = self._session.get(url, params=params, timeout=self._timeout)
            except (requests.ConnectionError, requests.Timeout) as exc:
                problem = str(exc)
            else:
                if resp.status_code == 429 or resp.status_code >= 500:
                    problem = f"HTTP {resp.status_code}"
                else:
                    resp.raise_for_status()
                    return resp
            if attempt == len(BACKOFF):
                raise RuntimeError(f"BDIF did not answer {url}: {problem}")
            logger.warning("BDIF %s: %s; retrying in %ss", url, problem, BACKOFF[attempt])
            self._sleep(BACKOFF[attempt])
        raise AssertionError("unreachable")

    def notices(self, start: date, end: date, kind: str = SPDE) -> Iterator[dict[str, Any]]:
        """Every publication of ``kind`` dated from ``start`` to ``end``."""
        params = {"TypesInformation": kind,
                  "DateDebut": _iso(datetime.combine(start, dtime.min)),
                  "DateFin": _iso(datetime.combine(end, dtime(23, 59, 59, 999000))),
                  "Size": PAGE_SIZE}
        offset = 0
        while True:
            page = self._get(f"{BASE}/informations", {**params, "From": offset}).json()
            total = int(page.get("total") or 0)
            if total >= CAP:
                raise WindowTooWide(f"{start}..{end} holds {total}+ publications")
            rows = page.get("result") or []
            yield from rows
            offset += len(rows)
            if not rows or offset >= total:
                return

    def document(self, path: str) -> bytes:
        """A document's bytes, by its ``documents[].path``."""
        return self._get(f"{BASE}/documents/{path}").content


def _iso(moment: datetime) -> str:
    return moment.replace(tzinfo=timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


class Cache:
    """Publications and their documents under ``root``, as BDIF gave them:
    ``notices/<year>/<numero>.json`` and ``notices/<year>/<numero>/<file>``.
    The root is on the edgar-data export, so every environment reads what
    one fetched. Writes are atomic (a temporary file, then a rename)."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    @staticmethod
    def year(record: dict[str, Any]) -> str:
        """The record's year: BDIF's indexYear, else its number's (2YYC...)."""
        if record.get("indexYear"):
            return str(record["indexYear"])
        numero = record.get(_NUMERO) or ""
        return f"20{numero[1:3]}" if len(numero) > 3 else "unknown"

    def record_path(self, record: dict[str, Any]) -> Path:
        """Where a publication's index record is kept."""
        return self.root / _NOTICES / self.year(record) / f"{record[_NUMERO]}.json"

    def document_path(self, record: dict[str, Any], doc: dict[str, Any]) -> Path:
        """Where one of a publication's documents is kept."""
        name = os.path.basename(doc.get("nomFichier") or doc["path"])
        return self.root / _NOTICES / self.year(record) / record[_NUMERO] / name

    def save_record(self, record: dict[str, Any]) -> bool:
        """Keep the index record; True when it is new or BDIF changed it."""
        path = self.record_path(record)
        text = json.dumps(record, ensure_ascii=False, sort_keys=True)
        if path.exists() and path.read_text(encoding=_UTF8) == text:
            return False
        _write(path, text.encode(_UTF8))
        return True

    def has_document(self, record: dict[str, Any], doc: dict[str, Any]) -> bool:
        """True when the document is already kept (never fetched again)."""
        path = self.document_path(record, doc)
        return path.exists() and path.stat().st_size > 0

    def save_document(self, record: dict[str, Any], doc: dict[str, Any], data: bytes) -> None:
        """Keep a document's bytes."""
        _write(self.document_path(record, doc), data)

    def read_document(self, record: dict[str, Any], doc: dict[str, Any]) -> bytes | None:
        """A kept document's bytes, or None."""
        path = self.document_path(record, doc)
        return path.read_bytes() if path.exists() else None

    def records(self, years: list[int] | None = None) -> Iterator[dict[str, Any]]:
        """The kept index records, by year then number."""
        base = self.root / _NOTICES
        if not base.is_dir():
            return
        dirs = sorted(base.iterdir()) if years is None else [base / str(y) for y in sorted(years)]
        for year_dir in dirs:
            if year_dir.is_dir():
                for path in sorted(year_dir.glob("*.json")):
                    yield json.loads(path.read_text(encoding=_UTF8))


def doc_format(doc: dict[str, Any]) -> str:
    """PDF, HTM...: BDIF's format, else the file's extension (a few
    records leave the format empty: 212C0884 lists an .htm and a .pdf)."""
    given = doc.get("format")
    if given:
        return str(given).upper()
    name = doc.get("nomFichier") or doc.get("path") or ""
    return os.path.splitext(name)[1].lstrip(".").upper()


def documents(record: dict[str, Any]) -> list[dict[str, Any]]:
    """The record's documents that can be fetched (accessible, with a path)."""
    return [d for d in record.get("documents") or []
            if d.get("path") and d.get("accessible", True)]


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)
