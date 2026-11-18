"""Fetch a Geofabrik extract and check it against Geofabrik's md5.

Geofabrik publishes ``<extract>.osm.pbf.md5`` next to every extract and
rebuilds them daily. The md5 is fetched first: it says whether the file
already on disk is current (a rerun after a failed load skips the
download) and whether there is anything new to load at all.
"""
from __future__ import annotations

import hashlib
import logging
import os
import pathlib

import httpx

logger = logging.getLogger(__name__)

CHUNK = 8 * 1024 * 1024


class ChecksumMismatch(RuntimeError):
    """The downloaded file does not match the published md5."""


def resolve(url: str, client: httpx.Client) -> str:
    """The file ``url`` points at today.

    ``*-latest.osm.pbf`` is a redirect: to a dated file for a small extract,
    to a mirror for a large one (Germany, Europe). The md5 sits next to that
    file, and for the large extracts only there, so resolve first and use
    the result for both the md5 and the download: they then describe one file.
    """
    resp = client.head(url, follow_redirects=True, timeout=60.0)
    resp.raise_for_status()
    return str(resp.url)


def remote_md5(url: str, client: httpx.Client) -> str:
    """The md5 published next to the (resolved) extract ``url``."""
    resp = client.get(url + ".md5", follow_redirects=True, timeout=60.0)
    resp.raise_for_status()
    return resp.text.split()[0].strip().lower()


def _md5_of(path: pathlib.Path) -> str:
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as f:
        while chunk := f.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def fetch(url: str, workdir: pathlib.Path, expected_md5: str,
          client: httpx.Client) -> pathlib.Path:
    """Download ``url`` into ``workdir`` unless a matching file is there.

    Writes to a ``.part`` file and renames it only once its md5 matches,
    so a file under the final name is always a whole, checked extract.
    """
    workdir.mkdir(parents=True, exist_ok=True)
    target = workdir / url.rstrip("/").rsplit("/", 1)[-1]
    if target.exists() and _md5_of(target) == expected_md5:
        logger.info("%s already downloaded and current", target.name)
        return target
    part = target.with_suffix(target.suffix + ".part")
    digest = hashlib.md5(usedforsecurity=False)
    size = 0
    # The read timeout applies between chunks; a whole European extract
    # takes hours at the egress rate, so there is no total deadline here
    # beyond the Job's own.
    with client.stream("GET", url, follow_redirects=True,
                       timeout=httpx.Timeout(60.0, read=300.0)) as resp:
        resp.raise_for_status()
        with part.open("wb") as f:
            for chunk in resp.iter_bytes(CHUNK):
                f.write(chunk)
                digest.update(chunk)
                size += len(chunk)
    got = digest.hexdigest()
    if got != expected_md5:
        part.unlink(missing_ok=True)
        raise ChecksumMismatch(f"{url}: md5 {got}, Geofabrik publishes {expected_md5}")
    os.replace(part, target)
    logger.info("downloaded %s (%.1f GiB)", target.name, size / 2**30)
    return target
