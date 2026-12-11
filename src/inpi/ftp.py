"""INPI's FTP, gently. The owner's rule: "let's not abuse their hospitality".

* One connection at a time: the listing's is closed before a transfer
  opens its own.
* At most ``RATE`` bytes a second, averaged over the transfer.
* Only outside INPI's working day (07:00-20:00, Paris time), unless asked
  with ``force_hours``; a run that reaches the working day stops before its
  next file.
* A broken transfer resumes where it stopped (REST), into ``<name>.part``,
  renamed when whole, with a manifest beside it (``<name>.json``: bytes,
  the server's modification time, sha256, when).
* A file already kept is never fetched again: INPI publishes a new stock
  under a new name, so the name is the version.

The files land under the edgar-data export every environment mounts, so
one fetch serves all of them. Credentials come from the environment
(``INPI_HOST``, ``INPI_USER``, ``INPI_PASSWORD``, the ``inpi-credentials``
Secret) and are never logged.
"""
from __future__ import annotations

import ftplib
import hashlib
import json
import logging
import os
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

PARIS = ZoneInfo("Europe/Paris")
#: INPI's working day, Paris time: the FTP is left to its other users.
BUSY_FROM, BUSY_UNTIL = 7, 20
#: Bytes a second, at most.
RATE = 4 * 1024 * 1024
BLOCK = 256 << 10
ATTEMPTS = 5
#: Seconds between two attempts at one file.
RETRY_PAUSE = 60.0
TIMEOUT = 180
#: The annual accounts stock: stock_RNE_comptes_annuels_NIVEAU1_<date>_<time>.zip
ACCOUNTS_STOCK = ("stock_RNE_comptes_annuels_", ".zip")


class BusyHours(RuntimeError):
    """Asked to fetch during INPI's working day."""


def off_peak(now: datetime | None = None) -> bool:
    """True outside 07:00-20:00, Paris time."""
    local = (now or datetime.now(timezone.utc)).astimezone(PARIS)
    return not BUSY_FROM <= local.hour < BUSY_UNTIL


def require_off_peak(force: bool = False, now: datetime | None = None) -> None:
    """Raise BusyHours during INPI's working day, unless forced."""
    if not force and not off_peak(now):
        raise BusyHours(f"INPI's FTP is left alone {BUSY_FROM:02d}:00-{BUSY_UNTIL:02d}:00 "
                        "Paris time; --force-hours fetches anyway")


@dataclass(frozen=True)
class Credentials:
    """The FTP account. The password never shows in a repr."""
    host: str
    user: str
    password: str = field(repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Credentials:
        """From INPI_HOST, INPI_USER and INPI_PASSWORD."""
        env = os.environ if env is None else env
        keys = ("INPI_HOST", "INPI_USER", "INPI_PASSWORD")
        missing = [k for k in keys if not env.get(k)]
        if missing:
            raise KeyError(f"INPI FTP account not set: {', '.join(missing)}")
        return cls(*(env[k] for k in keys))


class Pace:  # pylint: disable=too-few-public-methods
    """A ``retrbinary`` callback: writes each block, then sleeps so the
    average stays under ``rate`` bytes a second."""

    def __init__(self, fh: BinaryIO, rate: float = RATE,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.fh, self.rate, self.clock, self.sleep = fh, rate, clock, sleep
        self.sent = 0
        self.start = clock()
        self._next_log = 256 << 20

    def __call__(self, block: bytes) -> None:
        self.fh.write(block)
        self.sent += len(block)
        ahead = self.sent / self.rate - (self.clock() - self.start)
        if ahead > 0:
            self.sleep(ahead)
        if self.sent >= self._next_log:
            logger.info("  +%d MiB", self.sent >> 20)
            self._next_log += 256 << 20


def wanted(prefix: str, suffix: str) -> Callable[[str], bool]:
    """A file-name filter: a plain name (no folder) with this prefix and suffix."""
    def _want(name: str) -> bool:
        return (name == Path(name).name and name.startswith(prefix)
                and name.endswith(suffix))
    return _want


def kept(dest: Path, want: Callable[[str], bool]) -> list[Path]:
    """The wanted files already kept under ``dest``, oldest name first."""
    if not dest.is_dir():
        return []
    return sorted(p for p in dest.iterdir() if p.is_file() and want(p.name))


def read_manifest(path: Path) -> dict[str, Any] | None:
    """The manifest kept beside ``path``, if any."""
    side = path.with_name(path.name + ".json")
    if not side.exists():
        return None
    return json.loads(side.read_text(encoding="utf-8"))


def sha256(path: Path) -> str:
    """The file's sha256, read in 8 MiB blocks."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(8 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


Connect = Callable[..., ftplib.FTP]


def _open(creds: Credentials, connect: Connect) -> ftplib.FTP:
    ftp = connect(creds.host, timeout=TIMEOUT)
    ftp.login(creds.user, creds.password)
    ftp.voidcmd("TYPE I")
    return ftp


def _close(ftp: ftplib.FTP) -> None:
    try:
        ftp.quit()
    except ftplib.all_errors:
        ftp.close()


def listing(creds: Credentials, want: Callable[[str], bool],
            connect: Connect = ftplib.FTP) -> list[str]:
    """The wanted names in the FTP's root, on a connection of their own."""
    ftp = _open(creds, connect)
    try:
        return sorted(n for n in ftp.nlst() if want(n))
    finally:
        _close(ftp)


def _mdtm(ftp: ftplib.FTP, name: str) -> str | None:
    try:
        return ftp.voidcmd(f"MDTM {name}").split()[-1]
    except ftplib.error_perm:
        return None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Transfer:  # pylint: disable=too-few-public-methods
    """How to transfer: the pace, the clocks and the sleep (tests fake them)."""
    rate: float = RATE
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    connect: Connect = ftplib.FTP
    attempts: int = ATTEMPTS
    retry_pause: float = RETRY_PAUSE
    #: The time of day, for the off-peak guard.
    now: Callable[[], datetime] = _utcnow


def download(creds: Credentials, dest: Path, name: str,
             transfer: Transfer | None = None) -> dict[str, Any]:
    """Keep one file under ``dest``: resume its ``.part``, rename it when
    whole, write its manifest. Returns the manifest."""
    transfer = transfer or Transfer()
    final, part = dest / name, dest / f"{name}.part"
    total = mdtm = None
    for attempt in range(1, transfer.attempts + 1):
        try:
            ftp = _open(creds, transfer.connect)
            try:
                total, mdtm = ftp.size(name), _mdtm(ftp, name)
                have = part.stat().st_size if part.exists() else 0
                logger.info("%s: %d MiB on the server, %d MiB kept, attempt %d",
                            name, (total or 0) >> 20, have >> 20, attempt)
                if total is None or have < total:
                    with part.open("ab") as fh:
                        ftp.retrbinary(f"RETR {name}",
                                       Pace(fh, transfer.rate, transfer.clock, transfer.sleep),
                                       blocksize=BLOCK, rest=have or None)
            finally:
                _close(ftp)
            break
        except ftplib.all_errors as exc:
            logger.warning("%s: attempt %d broke off (%s); resuming in %.0f s", name, attempt,
                           type(exc).__name__, transfer.retry_pause)
            transfer.sleep(transfer.retry_pause)
    size = part.stat().st_size if part.exists() else 0
    if total is None or size != total:
        raise RuntimeError(f"{name}: {size} of {total} bytes after {transfer.attempts} "
                           "attempts; the .part is kept for the next run")
    record = {"file": name, "bytes": total, "server_mdtm": mdtm, "sha256": sha256(part),
              "downloaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "source": f"ftp://{creds.host}/{name}"}
    part.rename(final)
    final.with_name(name + ".json").write_text(json.dumps(record, indent=1), encoding="utf-8")
    logger.info("kept %s: %d MiB, sha256 %s", name, total >> 20, record["sha256"][:16])
    return record


def fetch(creds: Credentials, dest: Path, want: Callable[[str], bool], *,
          transfer: Transfer | None = None, force_hours: bool = False) -> Counter:
    """List the root and keep every wanted file not kept yet. Returns
    counts: listed, cached (kept already, not fetched), fetched, deferred
    (the working day began), bytes."""
    transfer = transfer or Transfer()
    now = transfer.now
    require_off_peak(force_hours, now())
    dest.mkdir(parents=True, exist_ok=True)
    outcome: Counter = Counter()
    names = listing(creds, want, transfer.connect)
    outcome["listed"] = len(names)
    for name in names:
        if (dest / name).exists():
            outcome["cached"] += 1
            continue
        if not force_hours and not off_peak(now()):
            logger.info("%s: INPI's working day began; left for the next run", name)
            outcome["deferred"] += 1
            continue
        outcome["bytes"] += download(creds, dest, name, transfer)["bytes"]
        outcome["fetched"] += 1
    return outcome
