"""The consolidated DECP file on data.gouv.fr, fetched once and cached.

One Parquet file (~280 MB), republished about daily. The dataset API gives
its SHA-1, and fetch_base_pt's cache does the rest: a file already held, on
disk or in MinIO, is not downloaded again.

MinIO: ``DECP_RAW_ENDPOINT`` / ``_ACCESS_KEY`` / ``_SECRET_KEY`` / ``_BUCKET``
(default ``decp-fr-raw``); without them the local directory is the cache.

usage: python -m src.etl.fetch_decp_fr DEST_DIR
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Callable

import httpx

from src.etl._http_retry import get_with_retry
from src.etl.fetch_base_pt import BulkFile, RawStore, ensure

log = logging.getLogger(__name__)

API = "https://www.data.gouv.fr/api/1/datasets/608c055b35eb4e6ee20eb325/"
TITLE = "decp.parquet"
DEFAULT_BUCKET = "decp-fr-raw"


def store_from_env() -> RawStore | None:
    """The MinIO bucket DECP's file and the loader's state live in."""
    return RawStore.from_env("DECP_RAW", DEFAULT_BUCKET)


def published(get: Callable[..., httpx.Response] = get_with_retry) -> BulkFile:
    """The file as the dataset lists it now, with its SHA-1."""
    resp = get(API, timeout=60, follow_redirects=True)
    resp.raise_for_status()
    for res in resp.json().get("resources") or []:
        checksum = res.get("checksum") or {}
        if res.get("title") == TITLE and checksum.get("type") == "sha1":
            return BulkFile("decp", TITLE, res.get("latest") or res["url"], checksum["value"],
                            int(res.get("filesize") or 0))
    raise LookupError(f"{API} lists no {TITLE} with a SHA-1")


def latest(dest_dir: Path, store: RawStore | None) -> Path:
    """The published file, from a cache when one holds it."""
    file = published()
    path, came_from = ensure(file, dest_dir, store)
    log.info("%s %s (%s, %.0f MB)", came_from, path, file.sha1[:10], file.size / 1e6)
    return path


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("dest", type=Path)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    print(latest(args.dest, store_from_env()), file=sys.stderr)


if __name__ == "__main__":
    main()
