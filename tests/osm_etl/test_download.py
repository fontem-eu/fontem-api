"""Fetching an extract and checking it against the published md5."""
from __future__ import annotations

# pylint: disable=missing-function-docstring

import hashlib

import httpx
import pytest

from src.osm_etl import download

URL = "https://download.example/europe/x-latest.osm.pbf"
BODY = b"not really a pbf, but bytes all the same" * 1000
MD5 = hashlib.md5(BODY, usedforsecurity=False).hexdigest()


def _client(body: bytes = BODY, md5: str = MD5, calls: list | None = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request.url.path)
        if request.url.path.endswith(".md5"):
            return httpx.Response(200, text=f"{md5}  x-latest.osm.pbf\n")
        return httpx.Response(200, content=body)
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_remote_md5_reads_geofabriks_md5_file():
    assert download.remote_md5(URL, _client()) == MD5


def test_fetch_writes_the_extract_when_it_matches(tmp_path):
    path = download.fetch(URL, tmp_path, MD5, _client())
    assert path.name == "x-latest.osm.pbf"
    assert path.read_bytes() == BODY
    assert not list(tmp_path.glob("*.part"))


def test_fetch_refuses_a_corrupt_download_and_leaves_nothing(tmp_path):
    client = _client(body=BODY[:-1])
    with pytest.raises(download.ChecksumMismatch):
        download.fetch(URL, tmp_path, MD5, client)
    assert not list(tmp_path.iterdir())


def test_fetch_skips_the_download_when_the_file_on_disk_is_current(tmp_path):
    (tmp_path / "x-latest.osm.pbf").write_bytes(BODY)
    calls: list = []
    download.fetch(URL, tmp_path, MD5, _client(calls=calls))
    assert not calls


def test_a_large_extract_is_resolved_to_the_mirror_that_holds_its_md5(tmp_path):
    """Geofabrik redirects Germany and Europe to a mirror and answers 404 for
    their .md5 itself, as it did for the first production run."""
    mirror = "https://mirror.example/geofabrik/x-latest.osm.pbf"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == URL:
            return httpx.Response(307, headers={"location": mirror})
        if url == URL + ".md5":
            return httpx.Response(404)
        if url == mirror + ".md5":
            return httpx.Response(200, text=f"{MD5}  x-261117.osm.pbf\n")
        assert url == mirror
        return httpx.Response(200, content=BODY)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    resolved = download.resolve(URL, client)
    assert resolved == mirror
    md5 = download.remote_md5(resolved, client)
    assert download.fetch(resolved, tmp_path, md5, client).read_bytes() == BODY
