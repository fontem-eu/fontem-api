"""The content files of France's regulated information, each fetched once.

DILA serves one file per information unit (a PDF mostly; an ESEF zip for an
annual financial report since 2021) under
https://echanges.dila.gouv.fr/OPENDATA/AMF/<agent>/<yyyy>/<mm>/<name>, and no
archive of them in bulk. So each file is fetched once, on one connection,
paced, and kept in the object store under the same path; ``infofin.file``
records what was fetched, its size and hash, or the status DILA answered.
A file already kept is never fetched again; one DILA does not have (404) is
not asked for again either.

Configuration, from the environment; without it nothing is kept or fetched:
``INFOFIN_CACHE_ENDPOINT`` (host:port), ``INFOFIN_CACHE_ACCESS_KEY``,
``INFOFIN_CACHE_SECRET_KEY``, ``INFOFIN_CACHE_BUCKET`` (default
``info-financiere``), ``INFOFIN_CACHE_SECURE`` ("1" for TLS).
"""
from __future__ import annotations

import hashlib
import io
import logging
import os
import time
from collections import Counter
from typing import Callable, Iterable

import psycopg

from src.infofin.index import FILES

logger = logging.getLogger(__name__)

DEFAULT_BUCKET = "info-financiere"
#: Seconds between two requests to DILA: one connection, gently.
PAUSE = 0.35
#: The waits after a refused or failed request before giving the file up for this run.
RETRY_WAITS = (10, 60, 300)

FILE_SQL = """
CREATE TABLE IF NOT EXISTS infofin.file (
    file        text PRIMARY KEY,
    status      integer NOT NULL,
    bytes       bigint,
    sha256      text,
    fetched_at  timestamptz NOT NULL DEFAULT now()
);
"""

#: What to fetch first: the ESEF reports (structured accounts), then the rest,
#: newest first.
_MISSING = """
SELECT u.file FROM infofin.unit u
LEFT JOIN infofin.file f ON f.file = u.file
WHERE u.file IS NOT NULL AND f.file IS NULL
  AND (%(formats)s::text[] IS NULL OR u.format = ANY(%(formats)s::text[]))
GROUP BY u.file
ORDER BY bool_or(u.format IN ('zip', 'xhtml')) DESC, max(u.sent_to_amf) DESC NULLS LAST
LIMIT %(limit)s
"""

_CONTENT_TYPES = {"pdf": "application/pdf", "zip": "application/zip",
                  "xhtml": "application/xhtml+xml", "html": "text/html", "htm": "text/html",
                  "txt": "text/plain", "doc": "application/msword",
                  "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}


def ensure_schema(conn: psycopg.Connection) -> None:
    """Create ``infofin.file`` (idempotent; the schema exists)."""
    with conn.transaction():
        conn.execute(FILE_SQL)


def missing(conn: psycopg.Connection, *, formats: list[str] | None = None,
            limit: int = 1000) -> list[str]:
    """Files the index names that were never fetched, ESEF first."""
    return [r[0] for r in conn.execute(_MISSING, {"formats": formats, "limit": limit})]


class Cache:
    """The object store bucket holding the files."""

    def __init__(self, client, bucket: str) -> None:
        self._client = client
        self._bucket = bucket

    @classmethod
    def from_env(cls) -> "Cache | None":
        """The configured bucket, created if absent; None without configuration."""
        endpoint = os.environ.get("INFOFIN_CACHE_ENDPOINT")
        access = os.environ.get("INFOFIN_CACHE_ACCESS_KEY")
        secret = os.environ.get("INFOFIN_CACHE_SECRET_KEY")
        if not (endpoint and access and secret):
            return None
        from minio import Minio  # pylint: disable=import-outside-toplevel
        bucket = os.environ.get("INFOFIN_CACHE_BUCKET", DEFAULT_BUCKET)
        secure = os.environ.get("INFOFIN_CACHE_SECURE", "").lower() in ("1", "true", "yes")
        client = Minio(endpoint, access_key=access, secret_key=secret, secure=secure)
        if not client.bucket_exists(bucket):
            client.make_bucket(bucket)
        return cls(client, bucket)

    def put(self, path: str, data: bytes) -> None:
        """Keep a file under its DILA path."""
        ext = path.rsplit(".", 1)[-1].lower()
        self._client.put_object(self._bucket, path, io.BytesIO(data), length=len(data),
                                content_type=_CONTENT_TYPES.get(ext, "application/octet-stream"))

    def get(self, path: str) -> bytes | None:
        """A kept file, or None."""
        resp = None
        try:
            resp = self._client.get_object(self._bucket, path)
            return resp.read()
        except Exception:  # noqa: BLE001  pylint: disable=broad-except
            return None
        finally:
            if resp is not None:
                resp.close()
                resp.release_conn()


def download(session, path: str, *, sleep: Callable[[float], None] = time.sleep,
             timeout: int = 120) -> tuple[int, bytes | None]:
    """(status, bytes) of one file from DILA; refused or failed requests are
    retried after RETRY_WAITS, then given up with their status (0: no answer)."""
    status = 0
    for wait in (*RETRY_WAITS, None):
        try:
            resp = session.get(FILES + path, timeout=timeout)
            status = resp.status_code
            if status == 200:
                return status, resp.content
            if status == 404 or status < 429 or 429 < status < 500:
                return status, None
        except Exception as exc:  # noqa: BLE001  pylint: disable=broad-except
            logger.warning("info-financière: %s failed: %s", path, exc)
            status = 0
        if wait is None:
            break
        sleep(wait)
    return status, None


def _record(conn: psycopg.Connection, path: str, status: int, data: bytes | None) -> None:
    conn.execute(
        "INSERT INTO infofin.file (file, status, bytes, sha256) VALUES (%s, %s, %s, %s) "
        "ON CONFLICT (file) DO UPDATE SET status = excluded.status, bytes = excluded.bytes, "
        "sha256 = excluded.sha256, fetched_at = now()",
        (path, status, len(data) if data else None,
         hashlib.sha256(data).hexdigest() if data else None))


def fetch(  # pylint: disable=too-many-arguments
        conn: psycopg.Connection, cache: Cache, session, paths: Iterable[str], *,
          pause: float = PAUSE, sleep: Callable[[float], None] = time.sleep) -> Counter:
    """Fetch and keep files; returns counts by outcome. A file DILA did not
    give (other than 404) is not recorded, so a later run asks again."""
    counts: Counter = Counter()
    for path in paths:
        status, data = download(session, path, sleep=sleep)
        if data is not None:
            cache.put(path, data)
            _record(conn, path, status, data)
            counts["kept"] += 1
            counts["bytes"] += len(data)
        elif status == 404:
            _record(conn, path, status, None)
            counts["absent"] += 1
        else:
            counts[f"failed_{status}"] += 1
        sleep(pause)
    return counts
