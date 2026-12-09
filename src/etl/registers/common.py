"""What every national-register ETL shares (Zucman Z2, gitops#767).

Caching, so a monthly run repeats as little as possible (the owner,
2026-11-24: "cache what we can to avoid re-repeating many requests"):

- **downloads**: one file per dataset version under ``cache_dir``; a run
  whose version was already loaded in this environment stops at once;
- **entities and links**: a content hash per record, stored with the id it
  resolved or was minted to. An unchanged record is neither resolved
  (no /resolve call) nor emitted again; a changed one is re-emitted under
  the id it already has.

The state lives in the environment's own events database
(``events.register_run``, ``events.register_record``), so every environment
keeps its own, although the download cache on the shared edgar-data export
is one for all.
"""
from __future__ import annotations

import hashlib
import json
import logging
import pathlib
from dataclasses import dataclass, field
from typing import Iterable, Iterator, Protocol

import psycopg

logger = logging.getLogger(__name__)

OPENSANCTIONS_INDEX = "https://data.opensanctions.org/datasets/latest/{name}/index.json"

#: FtM fields that change on every export without the record changing.
_VOLATILE = ("first_seen", "last_seen", "last_change", "datasets", "referents", "target")


def content_hash(record: dict) -> str:
    """A record's hash over what it says (schema and properties), not over
    when the export saw it; property values are order-free."""
    props = {k: sorted(map(str, v)) if isinstance(v, list) else v
             for k, v in (record.get("properties") or {}).items()}
    body = {"schema": record.get("schema"), "properties": props}
    for key in (k for k in record if k not in _VOLATILE and k not in body and k != "id"):
        body[key] = record[key]
    blob = json.dumps(body, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


# ── state ────────────────────────────────────────────────────────────


class State(Protocol):
    """Per-environment memory of what a register's last runs loaded."""

    def last_version(self, dataset: str) -> str | None: ...
    def set_version(self, dataset: str, version: str, summary: dict) -> None: ...
    def seen(self, dataset: str, kind: str, keys: list[str]) -> dict[str, tuple[str, str]]: ...
    def remember(self, dataset: str, kind: str, rows: list[tuple[str, str, str]]) -> None: ...
    def keys(self, dataset: str, kind: str) -> list[str]: ...
    def forget(self, dataset: str, kind: str, keys: list[str]) -> None: ...


@dataclass
class MemoryState:
    """State in memory: for tests and dry runs."""

    versions: dict[str, str] = field(default_factory=dict)
    summaries: dict[str, dict] = field(default_factory=dict)
    records: dict[tuple[str, str, str], tuple[str, str]] = field(default_factory=dict)

    def last_version(self, dataset: str) -> str | None:
        return self.versions.get(dataset)

    def set_version(self, dataset: str, version: str, summary: dict) -> None:
        self.versions[dataset] = version
        self.summaries[dataset] = summary

    def seen(self, dataset: str, kind: str, keys: list[str]) -> dict[str, tuple[str, str]]:
        return {k: self.records[(dataset, kind, k)] for k in keys
                if (dataset, kind, k) in self.records}

    def remember(self, dataset: str, kind: str, rows: list[tuple[str, str, str]]) -> None:
        for key, digest, gid in rows:
            self.records[(dataset, kind, key)] = (digest, gid)

    def keys(self, dataset: str, kind: str) -> list[str]:
        return sorted(k for d, t, k in self.records if (d, t) == (dataset, kind))

    def forget(self, dataset: str, kind: str, keys: list[str]) -> None:
        for key in keys:
            self.records.pop((dataset, kind, key), None)


_DDL = """
CREATE TABLE IF NOT EXISTS events.register_run (
    dataset    text PRIMARY KEY,
    version    text NOT NULL,
    loaded_at  timestamptz NOT NULL DEFAULT now(),
    summary    jsonb
);
CREATE TABLE IF NOT EXISTS events.register_record (
    dataset     text NOT NULL,
    kind        text NOT NULL,
    record_key  text NOT NULL,
    digest      text NOT NULL,
    gmr_id      text NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (dataset, kind, record_key)
);
"""


# psycopg types connect() as returning Self; pylint infers it as a bare
# value and loses every Connection method. One connection serves the whole
# run (a few thousand batched lookups), so it is kept, not reopened per call.
class PgState:  # pylint: disable=no-member
    """State in the environment's events database (self-bootstrapping, as
    events.dq_result and events.value_review are)."""

    def __init__(self, dsn: str):
        self._conn = psycopg.connect(dsn, autocommit=True)
        self._conn.execute(_DDL)

    def last_version(self, dataset: str) -> str | None:
        row = self._conn.execute(
            "SELECT version FROM events.register_run WHERE dataset = %s", (dataset,)).fetchone()
        return row[0] if row else None

    def set_version(self, dataset: str, version: str, summary: dict) -> None:
        self._conn.execute(
            "INSERT INTO events.register_run (dataset, version, summary) VALUES (%s, %s, %s) "
            "ON CONFLICT (dataset) DO UPDATE SET version = EXCLUDED.version, "
            "loaded_at = now(), summary = EXCLUDED.summary",
            (dataset, version, json.dumps(summary)))

    def seen(self, dataset: str, kind: str, keys: list[str]) -> dict[str, tuple[str, str]]:
        if not keys:
            return {}
        rows = self._conn.execute(
            "SELECT record_key, digest, gmr_id FROM events.register_record "
            "WHERE dataset = %s AND kind = %s AND record_key = ANY(%s)",
            (dataset, kind, keys)).fetchall()
        return {k: (d, g) for k, d, g in rows}

    def remember(self, dataset: str, kind: str, rows: list[tuple[str, str, str]]) -> None:
        if not rows:
            return
        with self._conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO events.register_record (dataset, kind, record_key, digest, gmr_id) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (dataset, kind, record_key) "
                "DO UPDATE SET digest = EXCLUDED.digest, gmr_id = EXCLUDED.gmr_id, "
                "updated_at = now()",
                [(dataset, kind, k, d, g) for k, d, g in rows])

    def keys(self, dataset: str, kind: str) -> list[str]:
        rows = self._conn.execute(
            "SELECT record_key FROM events.register_record WHERE dataset = %s AND kind = %s "
            "ORDER BY record_key", (dataset, kind)).fetchall()
        return [r[0] for r in rows]

    def forget(self, dataset: str, kind: str, keys: list[str]) -> None:
        if keys:
            self._conn.execute(
                "DELETE FROM events.register_record "
                "WHERE dataset = %s AND kind = %s AND record_key = ANY(%s)", (dataset, kind, keys))

    def close(self) -> None:
        self._conn.close()


@dataclass
class Plan:
    """What a batch of records needs: ``new`` keys to resolve or mint,
    ``changed`` ones to re-emit under the id they have, ``unchanged`` ones
    to leave alone (key -> id for both known groups)."""

    new: list[str] = field(default_factory=list)
    changed: dict[str, str] = field(default_factory=dict)
    unchanged: dict[str, str] = field(default_factory=dict)


def plan(state: State, dataset: str, kind: str, batch: list[tuple[str, str]]) -> Plan:
    """Sort a batch of (key, digest) by what the state remembers."""
    known = state.seen(dataset, kind, [k for k, _ in batch])
    out = Plan()
    for key, digest in batch:
        if key not in known:
            out.new.append(key)
        elif known[key][0] == digest:
            out.unchanged[key] = known[key][1]
        else:
            out.changed[key] = known[key][1]
    return out


# ── reading ──────────────────────────────────────────────────────────


def read_entities(path: pathlib.Path) -> Iterator[dict]:
    """Every entity in a FollowTheMoney JSON-lines file."""
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                yield json.loads(line)


def batched(items: Iterable, size: int) -> Iterator[list]:
    """Consecutive lists of at most ``size`` items."""
    chunk: list = []
    for item in items:
        chunk.append(item)
        if len(chunk) == size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


@dataclass(frozen=True)
class Export:
    """One OpenSanctions export of a dataset."""

    name: str
    version: str
    url: str
    size: int | None = None


def dataset_version(name: str, client) -> Export:
    """The current export (entities.ftm.json) of an OpenSanctions dataset."""
    resp = client.get(OPENSANCTIONS_INDEX.format(name=name), follow_redirects=True)
    resp.raise_for_status()
    index = resp.json()
    for res in index.get("resources") or ():
        if res.get("name") == "entities.ftm.json":
            return Export(name, str(index.get("version") or ""), res["url"], res.get("size"))
    raise RuntimeError(f"{name}: no entities.ftm.json in the dataset index")


def fetch(export: Export, cache_dir: pathlib.Path, client) -> pathlib.Path:
    """The export's file, downloaded once into the cache; older versions of
    the dataset are removed after a complete download."""
    target = cache_dir / export.name / export.version / "entities.ftm.json"
    if target.exists() and (export.size is None or target.stat().st_size == export.size):
        logger.info("%s %s: cached (%s)", export.name, export.version, target)
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".part")
    with client.stream("GET", export.url, follow_redirects=True) as resp:
        resp.raise_for_status()
        with open(partial, "wb") as out:
            for chunk in resp.iter_bytes(1 << 20):
                out.write(chunk)
    partial.rename(target)
    logger.info("%s %s: downloaded %.0f MB", export.name, export.version,
                target.stat().st_size / 1e6)
    for old in (cache_dir / export.name).iterdir():
        if old.is_dir() and old.name != export.version:
            for f in old.iterdir():
                f.unlink()
            old.rmdir()
    return target
