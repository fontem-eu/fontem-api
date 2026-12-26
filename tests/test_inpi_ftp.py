"""INPI's FTP, gently (src/inpi/ftp.py): the off-peak guard, the pace, the
resume, the cache that is never fetched twice. A fake server stands in for
INPI's."""
from __future__ import annotations

# pylint: disable=redefined-outer-name

import ftplib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.inpi import ftp

PARIS = ftp.PARIS
STOCK = "stock_RNE_comptes_annuels_NIVEAU1_20260320_1400.zip"
CREDS = ftp.Credentials("ftp.example.test", "reader", "s3cret-pw")


def paris(hour: int, minute: int = 0, month: int = 12) -> datetime:
    """A moment in Paris, as UTC."""
    return datetime(2026, month, 11, hour, minute, tzinfo=PARIS).astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# The off-peak guard
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("hour, minute, free", [
    (6, 59, True), (7, 0, False), (12, 0, False), (19, 59, False), (20, 0, True),
    (2, 30, True), (23, 0, True)])
def test_off_peak_is_outside_7_to_20_paris(hour, minute, free):
    """In winter (UTC+1) and summer (UTC+2) alike: Paris time decides."""
    assert ftp.off_peak(paris(hour, minute)) is free
    assert ftp.off_peak(paris(hour, minute, month=7)) is free


def test_the_guard_refuses_the_working_day_unless_forced():
    ten = paris(10)
    with pytest.raises(ftp.BusyHours, match="--force-hours"):
        ftp.require_off_peak(False, ten)
    ftp.require_off_peak(True, paris(10))
    ftp.require_off_peak(False, paris(2))


def test_a_naive_utc_reading_would_be_wrong_at_06_30_utc():
    """06:30 UTC is 07:30 in Paris in winter: busy."""
    assert not ftp.off_peak(datetime(2026, 12, 11, 6, 30, tzinfo=timezone.utc))


# ---------------------------------------------------------------------------
# The account
# ---------------------------------------------------------------------------

def test_credentials_from_env_and_the_password_never_shows():
    creds = ftp.Credentials.from_env({"INPI_HOST": "h", "INPI_USER": "u",
                                      "INPI_PASSWORD": "pw-123"})
    assert (creds.host, creds.user, creds.password) == ("h", "u", "pw-123")
    assert "pw-123" not in repr(creds)
    with pytest.raises(KeyError, match="INPI_PASSWORD"):
        ftp.Credentials.from_env({"INPI_HOST": "h", "INPI_USER": "u"})


# ---------------------------------------------------------------------------
# The pace
# ---------------------------------------------------------------------------

class Clock:
    """A clock that moves only when slept."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class Sink:  # pylint: disable=too-few-public-methods
    """A file that keeps what it is given."""

    def __init__(self) -> None:
        self.data = b""

    def write(self, block: bytes) -> None:
        self.data += block


def test_the_pace_keeps_the_average_under_the_rate():
    clock = Clock()
    sink = Sink()
    pace = ftp.Pace(sink, rate=1000, clock=clock, sleep=clock.sleep)
    for _ in range(10):
        pace(b"x" * 500)
    assert sink.data == b"x" * 5000
    assert clock.now == pytest.approx(5.0)  # 5000 bytes at 1000 a second


# ---------------------------------------------------------------------------
# The fetch, against a fake server
# ---------------------------------------------------------------------------

class FakeServer:
    """INPI's FTP as the tests need it: files by name, a log of commands,
    and an optional break after some bytes."""

    def __init__(self, files: dict[str, bytes], break_after: int | None = None) -> None:
        self.files = files
        self.break_after = break_after
        self.connections = 0
        self.open_now = 0
        self.max_open = 0
        self.commands: list[str] = []
        self.logins: list[tuple[str, str]] = []

    def connect(self, host: str, timeout: int = 0) -> FakeFtp:
        assert host == CREDS.host
        assert timeout
        self.connections += 1
        self.open_now += 1
        self.max_open = max(self.max_open, self.open_now)
        return FakeFtp(self)


class FakeFtp:
    """One connection."""

    def __init__(self, server: FakeServer) -> None:
        self.server = server

    def login(self, user: str, password: str) -> None:
        self.server.logins.append((user, password))

    def voidcmd(self, cmd: str) -> str:
        self.server.commands.append(cmd)
        if cmd.startswith("MDTM"):
            return "213 20260320140000"
        return "200 OK"

    def nlst(self) -> list[str]:
        self.server.commands.append("NLST")
        return [*self.server.files, "readme.txt", "flux"]

    def size(self, name: str) -> int:
        return len(self.server.files[name])

    def retrbinary(self, cmd: str, callback, blocksize: int, rest=None) -> None:
        self.server.commands.append(f"{cmd} rest={rest}")
        data = self.server.files[cmd.split(" ", 1)[1]][rest or 0:]
        if self.server.break_after is not None:
            limit, self.server.break_after = self.server.break_after, None
            callback(data[:limit])
            raise ftplib.error_temp("426 connection closed")
        for i in range(0, len(data), blocksize):
            callback(data[i:i + blocksize])

    def quit(self) -> None:
        self.server.open_now -= 1

    def close(self) -> None:
        self.server.open_now -= 1


def transfer(server: FakeServer, clock: Clock, now=lambda: paris(2)) -> ftp.Transfer:
    """Fast, with the fake server and clocks (02:00 in Paris unless told)."""
    return ftp.Transfer(rate=10 ** 9, clock=clock, sleep=clock.sleep, connect=server.connect,
                        retry_pause=60, now=now)


def test_fetch_keeps_a_new_stock_once_with_its_manifest(tmp_path: Path):
    data = bytes(range(256)) * 4000
    server = FakeServer({STOCK: data})
    clock = Clock()
    want = ftp.wanted(*ftp.ACCOUNTS_STOCK)
    got = ftp.fetch(CREDS, tmp_path, want, transfer=transfer(server, clock))
    assert dict(got) == {"listed": 1, "fetched": 1, "bytes": len(data)}
    assert (tmp_path / STOCK).read_bytes() == data
    assert not (tmp_path / f"{STOCK}.part").exists()
    manifest = ftp.read_manifest(tmp_path / STOCK)
    assert manifest["bytes"] == len(data)
    assert manifest["server_mdtm"] == "20260320140000"
    assert manifest["sha256"] == ftp.sha256(tmp_path / STOCK)
    assert "s3cret-pw" not in json.dumps(manifest)
    assert server.max_open == 1  # the listing's connection closed before the transfer's
    # Again: listed, kept already, nothing transferred.
    again = ftp.fetch(CREDS, tmp_path, want, transfer=transfer(server, clock))
    assert dict(again) == {"listed": 1, "cached": 1}
    assert sum(c.startswith("RETR") for c in server.commands) == 1
    assert ftp.kept(tmp_path, want) == [tmp_path / STOCK]


def test_a_broken_transfer_resumes_where_it_stopped(tmp_path: Path, caplog):
    data = b"0123456789" * 50_000
    server = FakeServer({STOCK: data}, break_after=123_456)
    clock = Clock()
    with caplog.at_level(logging.INFO):
        record = ftp.download(CREDS, tmp_path, STOCK, transfer(server, clock))
    assert (tmp_path / STOCK).read_bytes() == data
    assert record["bytes"] == len(data)
    retrs = [c for c in server.commands if c.startswith("RETR")]
    assert retrs == [f"RETR {STOCK} rest=None", f"RETR {STOCK} rest=123456"]
    assert 60 in clock.slept  # waited before resuming
    assert "s3cret-pw" not in caplog.text


def test_a_partial_file_from_an_earlier_run_is_resumed(tmp_path: Path):
    data = b"abcdefghij" * 1000
    (tmp_path / f"{STOCK}.part").write_bytes(data[:4000])
    server = FakeServer({STOCK: data})
    ftp.download(CREDS, tmp_path, STOCK, transfer(server, Clock()))
    assert (tmp_path / STOCK).read_bytes() == data
    assert f"RETR {STOCK} rest=4000" in server.commands


def test_the_guard_runs_before_any_connection(tmp_path: Path):
    server = FakeServer({STOCK: b"x"})
    wanted = ftp.wanted(*ftp.ACCOUNTS_STOCK)
    at_nine = transfer(server, Clock(), lambda: paris(9))
    with pytest.raises(ftp.BusyHours):
        ftp.fetch(CREDS, tmp_path, wanted, transfer=at_nine)
    assert server.connections == 0
    got = ftp.fetch(CREDS, tmp_path, ftp.wanted(*ftp.ACCOUNTS_STOCK),
                    transfer=transfer(server, Clock(), lambda: paris(9)), force_hours=True)
    assert got["fetched"] == 1


def test_a_run_that_reaches_the_working_day_leaves_the_rest(tmp_path: Path):
    other = STOCK.replace("20260320", "20270320")
    server = FakeServer({STOCK: b"a" * 10, other: b"b" * 10})
    moments = iter([paris(6, 50), paris(6, 55), paris(7, 5)])
    got = ftp.fetch(CREDS, tmp_path, ftp.wanted(*ftp.ACCOUNTS_STOCK),
                    transfer=transfer(server, Clock(), lambda: next(moments)))
    assert (got["fetched"], got["deferred"]) == (1, 1)
    assert (tmp_path / STOCK).exists()
    assert not (tmp_path / other).exists()


def test_only_plain_names_with_the_prefix_and_suffix_are_wanted():
    want = ftp.wanted(*ftp.ACCOUNTS_STOCK)
    assert want(STOCK)
    assert not want("stock_RNE_formalites_NIVEAU1_20260304_1400.zip")
    assert not want(f"../{STOCK}")
    assert not want(f"sub/{STOCK}")
    assert not want(STOCK + ".part")
