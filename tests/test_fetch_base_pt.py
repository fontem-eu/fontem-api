"""fetch_base_pt: dados.gov.pt is asked only for files neither cache holds.

No network: the catalogue response, the MinIO client and the download are
all doubles.
"""

import hashlib

import pytest

from src.etl import fetch_base_pt as f

PAYLOAD = b"contratos de 2025"
SHA1 = hashlib.sha1(PAYLOAD).hexdigest()  # noqa: S324


class _Resp:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self._body


def _catalogue(*resources):
    def get(url, **_):
        assert url == f.API.format(id=f.DATASETS["contratos"])
        return _Resp({"resources": list(resources)})
    return get


def _res(title, sha1=SHA1):
    return {"title": title, "url": f"https://dados.gov.pt/s/{title}",
            "latest": f"https://dados.gov.pt/api/1/datasets/r/{title}",
            "checksum": {"type": "sha1", "value": sha1}, "filesize": len(PAYLOAD)}


class _Stat:
    def __init__(self, metadata):
        self.metadata = metadata


class _FakeMinio:
    def __init__(self):
        self.objects = {}

    def stat_object(self, bucket, key):
        if (bucket, key) not in self.objects:
            raise KeyError(key)
        return _Stat({"X-Amz-Meta-Sha1": self.objects[(bucket, key)][1]})

    def fget_object(self, bucket, key, path):
        with open(path, "wb") as fh:
            fh.write(self.objects[(bucket, key)][0])

    def fput_object(self, bucket, key, path, metadata=None):
        with open(path, "rb") as fh:
            self.objects[(bucket, key)] = (fh.read(), metadata["sha1"])


class _Fetch:
    def __init__(self, body=PAYLOAD):
        self.calls, self._body = [], body

    def __call__(self, url, dest):
        self.calls.append(url)
        dest.write_bytes(self._body)


def _file(title="contratos2025.zip"):
    return f.BulkFile("contratos", title, f"https://dados.gov.pt/api/1/datasets/r/{title}",
                      SHA1, len(PAYLOAD))


def test_lists_the_bulk_files_of_the_years_asked_and_never_the_excel_copies():
    files = f.list_files("contratos", years=range(2024, 2026), get=_catalogue(
        _res("contratos2023.zip"), _res("contratos2024.zip"), _res("contratos2024.xlsx"),
        _res("contratos2025.zip")))
    assert [x.title for x in files] == ["contratos2024.zip", "contratos2025.zip"]
    assert files[0].url.endswith("/r/contratos2024.zip")
    assert files[0].sha1 == SHA1


def test_a_file_without_a_year_is_always_listed():
    files = f.list_files("contratos", years=range(2025, 2026),
                         get=_catalogue(_res("entidades.zip")))
    assert [x.title for x in files] == ["entidades.zip"]


def test_download_then_store_then_local(tmp_path):
    store, fetch = f.RawStore(_FakeMinio(), "base-pt-raw"), _Fetch()
    path, source = f.ensure(_file(), tmp_path, store, fetch)
    assert source == "download"
    assert path.read_bytes() == PAYLOAD
    assert store.sha1("contratos/contratos2025.zip") == SHA1
    assert f.ensure(_file(), tmp_path, store, fetch)[1] == "local"
    path.unlink()  # a fresh pod: only MinIO has it
    assert f.ensure(_file(), tmp_path, store, fetch)[1] == "store"
    assert len(fetch.calls) == 1  # dados.gov.pt was asked once


def test_a_changed_file_is_downloaded_again(tmp_path):
    store, fetch = f.RawStore(_FakeMinio(), "base-pt-raw"), _Fetch()
    f.ensure(_file(), tmp_path, store, fetch)
    newer = PAYLOAD + b" (late registrations)"
    changed = f.BulkFile("contratos", "contratos2025.zip", "https://x/r/contratos2025.zip",
                         hashlib.sha1(newer).hexdigest(), len(newer))  # noqa: S324
    path, source = f.ensure(changed, tmp_path, store, _Fetch(newer))
    assert source == "download"
    assert path.read_bytes() == newer


def test_bytes_that_do_not_match_the_catalogue_are_not_kept(tmp_path):
    store = f.RawStore(_FakeMinio(), "base-pt-raw")
    bulk, fetch = _file(), _Fetch(b"truncated")
    with pytest.raises(ValueError, match="SHA-1"):
        f.ensure(bulk, tmp_path, store, fetch)
    assert store.sha1("contratos/contratos2025.zip") is None
    assert not list((tmp_path / "contratos").iterdir())


def test_without_minio_the_local_directory_is_the_cache(tmp_path):
    fetch = _Fetch()
    assert f.ensure(_file(), tmp_path, None, fetch)[1] == "download"
    assert f.ensure(_file(), tmp_path, None, fetch)[1] == "local"
    assert len(fetch.calls) == 1
