"""Fetch DB-IP's IP to City Lite database for the image, checked by checksum.

The database (CC BY 4.0, https://db-ip.com) is 127 MB, too big to keep in the
repository like the 8 MB country database. DB-IP publishes a file a month and
deletes the old ones after a few months, so the build pins one month and its
SHA-256 and fetches it through Nexus's dbip-releases proxy, which keeps what it
has fetched (infra nexus-provision.yaml, contentMaxAge -1).

To move to a newer month: download it, take the SHA-256 of the .gz, and change
DBIP_CITY_MONTH and DBIP_CITY_SHA256 in the Dockerfile.

Usage (the Dockerfile's build stage):
    python fetch_dbip_city.py <month> <sha256-of-gz> <out.mmdb>
"""
from __future__ import annotations

import gzip
import hashlib
import shutil
import sys
import tempfile
import urllib.request

MIRROR = "https://nexus.void42.internal/repository/dbip-releases/free/dbip-city-lite-{month}.mmdb.gz"


def fetch(month: str, sha256: str, out: str) -> None:
    url = MIRROR.format(month=month)
    digest = hashlib.sha256()
    with tempfile.NamedTemporaryFile(suffix=".mmdb.gz") as tmp:
        with urllib.request.urlopen(url, timeout=600) as resp:  # noqa: S310
            while chunk := resp.read(1 << 20):
                digest.update(chunk)
                tmp.write(chunk)
        if digest.hexdigest() != sha256:
            raise SystemExit(f"{url}: sha256 {digest.hexdigest()}, expected {sha256}")
        tmp.flush()
        with gzip.open(tmp.name, "rb") as src, open(out, "wb") as dst:
            shutil.copyfileobj(src, dst)
    print(f"{url} -> {out}")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    fetch(*sys.argv[1:])
