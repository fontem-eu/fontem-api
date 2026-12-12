"""BASE (Portugal's public-procurement portal) bulk files, fetched once and cached.

IMPIC publishes BASE on dados.gov.pt as yearly bulk files, one dataset per
kind (contracts, contract modifications, notices) plus one entities dataset.
This module is how the BASE loaders get them:

1. the dataset API lists every file with its SHA-1 (one request per dataset);
2. a file whose SHA-1 is already cached -- on local disk, then in MinIO --
   is not requested from dados.gov.pt again;
3. otherwise it is downloaded once from the file's stable URL, its SHA-1
   checked against the catalogue, and stored in MinIO for every later run.

Bulk files only: the Base4 web endpoints sit behind a firewall that answers
automated clients with HTTP 999. dados.gov.pt has no BASE file before 2012.

MinIO: ``BASE_RAW_ENDPOINT`` / ``BASE_RAW_ACCESS_KEY`` / ``BASE_RAW_SECRET_KEY``
(falling back to the ``TED_RAW_*`` ones: the same in-cluster MinIO), bucket
``BASE_RAW_BUCKET`` (default ``base-pt-raw``). Without them the local
directory is the only cache.

usage: python -m src.etl.fetch_base_pt DEST_DIR [--datasets contratos,anuncios]
       [--from 2012] [--to 2026]
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

import httpx

from src.etl._http import with_headers
from src.etl._http_retry import call_with_retry, get_with_retry

log = logging.getLogger(__name__)

API = "https://dados.gov.pt/api/1/datasets/{id}/"
# IMPIC's BASE datasets on dados.gov.pt.
DATASETS = {
    "contratos": "66d72d488ca4b7cb2de28712",      # contracts, contratosYYYY.zip
    "modificacoes": "668d65dbcb1b953e80198435",   # contract modifications
    "anuncios": "66d72fbc58cd7a63dae28712",       # notices
    "entidades": "67d80b2c4750b888116940fb",      # contracting entities
}
DEFAULT_BUCKET = "base-pt-raw"
_YEAR = re.compile(r"(?<!\d)(20\d\d)(?!\d)")
_CHUNK = 1 << 20


@dataclass(frozen=True)
class BulkFile:
    """One file of a dataset, as the dataset API lists it."""
    dataset: str
    title: str
    url: str
    sha1: str
    size: int

    @property
    def key(self) -> str:
        return f"{self.dataset}/{self.title}"

    @property
    def year(self) -> int | None:
        found = _YEAR.search(self.title)
        return int(found.group(1)) if found else None


def list_files(dataset: str, *, get: Callable[..., httpx.Response] = get_with_retry,
               years: range | None = None) -> list[BulkFile]:
    """The dataset's bulk files with their SHA-1, one per year. The Excel
    copies of the same data are left out; a file without a year in its
    name (the entities list) is always kept."""
    resp = get(API.format(id=DATASETS[dataset]), timeout=60, follow_redirects=True)
    resp.raise_for_status()
    files = []
    for res in resp.json().get("resources") or []:
        title = res.get("title") or ""
        checksum = res.get("checksum") or {}
        if title.lower().endswith((".xlsx", ".xls")) or checksum.get("type") != "sha1":
            continue
        f = BulkFile(dataset, title, res.get("latest") or res["url"], checksum["value"],
                     int(res.get("filesize") or 0))
        if years is None or f.year is None or f.year in years:
            files.append(f)
    return sorted(files, key=lambda f: f.title)


def sha1_of(path: Path) -> str:
    h = hashlib.sha1()  # noqa: S324 -- the publisher's checksum, not a security use
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


class RawStore:
    """The MinIO copy of every file downloaded, keyed by dataset/title, with
    the publisher's SHA-1 in the object metadata."""

    def __init__(self, client, bucket: str) -> None:
        self._client = client
        self._bucket = bucket

    @classmethod
    def from_env(cls, prefix: str = "BASE_RAW",
                 default_bucket: str = DEFAULT_BUCKET) -> "RawStore | None":
        """The bucket ``<prefix>_*`` names (its endpoint and keys falling back
        to the ``TED_RAW_*`` ones)."""
        def env(name: str) -> str | None:
            return os.environ.get(f"{prefix}_{name}") or os.environ.get(f"TED_RAW_{name}")
        endpoint, access, secret = env("ENDPOINT"), env("ACCESS_KEY"), env("SECRET_KEY")
        if not (endpoint and access and secret):
            log.info("%s store not configured; the local directory is the only cache", prefix)
            return None
        from minio import Minio  # pylint: disable=import-outside-toplevel
        secure = (env("SECURE") or "").lower() in ("1", "true", "yes")
        client = Minio(endpoint, access_key=access, secret_key=secret, secure=secure)
        bucket = os.environ.get(f"{prefix}_BUCKET", default_bucket)
        if not client.bucket_exists(bucket):
            client.make_bucket(bucket)
        return cls(client, bucket)

    def sha1(self, key: str) -> str | None:
        """The SHA-1 the cached copy was stored with; None when there is none."""
        try:
            meta = self._client.stat_object(self._bucket, key).metadata or {}
        except Exception:  # noqa: BLE001  pylint: disable=broad-except
            return None
        return next((v for k, v in meta.items() if k.lower().endswith("sha1")), None)

    def fetch_to(self, key: str, dest: Path) -> None:
        self._client.fget_object(self._bucket, key, str(dest))

    def save(self, key: str, path: Path, sha1: str) -> None:
        self._client.fput_object(self._bucket, key, str(path), metadata={"sha1": sha1})


def download(url: str, dest: Path) -> None:
    """Stream ``url`` to ``dest`` (redirects followed, the ETL's headers sent)."""
    def once() -> None:
        with httpx.stream("GET", url, headers=with_headers(), timeout=300,
                          follow_redirects=True) as resp:
            resp.raise_for_status()
            with open(dest, "wb") as fh:
                for chunk in resp.iter_bytes(_CHUNK):
                    fh.write(chunk)
    once.__name__ = f"download {url}"
    call_with_retry(once)


def ensure(file: BulkFile, dest_dir: Path, store: RawStore | None,
           fetch: Callable[[str, Path], None] = download) -> tuple[Path, str]:
    """``dest_dir/<dataset>/<title>`` holding exactly the catalogued bytes, and
    where they came from: "local", "store" or "download". dados.gov.pt is only
    asked when neither cache holds this SHA-1."""
    dest = dest_dir / file.dataset / file.title
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and sha1_of(dest) == file.sha1:
        return dest, "local"
    if store is not None and store.sha1(file.key) == file.sha1:
        store.fetch_to(file.key, dest)
        if sha1_of(dest) == file.sha1:
            return dest, "store"
        log.warning("cached copy of %s does not match its SHA-1; downloading", file.key)
    with tempfile.NamedTemporaryFile(dir=dest.parent, suffix=".part", delete=False) as tmp:
        part = Path(tmp.name)
    try:
        fetch(file.url, part)
        got = sha1_of(part)
        if got != file.sha1:
            raise ValueError(f"{file.key}: SHA-1 {got} does not match the catalogue's {file.sha1}")
        if store is not None:
            store.save(file.key, part, file.sha1)
        shutil.move(part, dest)
    finally:
        part.unlink(missing_ok=True)
    return dest, "download"


def run(dest_dir: Path, datasets: Iterable[str], years: range,
        store: RawStore | None) -> dict[str, int]:
    """Bring every listed file up to date; returns how many came from where."""
    counts = {"local": 0, "store": 0, "download": 0}
    for dataset in datasets:
        for file in list_files(dataset, years=years):
            path, source = ensure(file, dest_dir, store)
            counts[source] += 1
            log.info("%s %s (%s, %.1f MB)", source, path, file.sha1[:10], file.size / 1e6)
    return counts


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("dest", type=Path)
    parser.add_argument("--datasets", default="contratos",
                        help=f"comma-separated, of {', '.join(DATASETS)}")
    parser.add_argument("--from", dest="first", type=int, default=2012)
    parser.add_argument("--to", dest="last", type=int, default=2100)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    counts = run(args.dest, args.datasets.split(","), range(args.first, args.last + 1),
                 RawStore.from_env())
    print(counts, file=sys.stderr)


if __name__ == "__main__":
    main()
