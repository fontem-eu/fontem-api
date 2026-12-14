"""Read methods against the fontem_stats Postgres store.

Owns every SQL string that Atlas issues against fontem_stats. Routers
call these methods; they don't write SQL themselves. That keeps the
schema-coupling concentrated here for the day we extract the service
(and want to vendor only the read DAL).
"""
# `_connect()` is @contextmanager-wrapped; pylint mis-infers the generator
# return as `Class 'value'` and flags `.close()` as a missing member. The
# call is valid against the real psycopg.Connection at runtime.
# pylint: disable=no-member,line-too-long
from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from src.api.ttl_cache import cached_by_args
from src.atlas_api.schemas import Observation, SourceHealth
from src.stats_etl.datasets import HEADLINES

#: How long an Atlas answer is reused, in seconds. The store changes when the
#: daily sync lands, and a map view asks for the same catalogue, slices and
#: series several times over; 0 turns caching off (the tests do).
CACHE_ENV = "ATLAS_CACHE_SECONDS"
DEFAULT_CACHE_SECONDS = 600.0

#: Connections each fontem-api process keeps to the stats store. Every Atlas
#: request used to open its own (TCP, auth, a fresh backend with cold
#: caches) and close it again; a map view fires five to ten at once.
POOL_MAX = 8

#: The largest series answer worth keeping. One slice of a regional dataset
#: (300 regions x 25 years) is ~7.5k rows; anything bigger is a whole-dataset
#: read, served but never held.
SERIES_CACHE_MAX_ROWS = 20_000

#: Hard ceilings on one sidecar answer. Unnarrowed, availability is up to
#: 1.27M rows per dataset and slice stats 46k; building that many rows in
#: Python takes a pod over a gigabyte per request, so a few anonymous calls
#: could OOM it (2026-10-14). The map asks for one level and slice (a few
#: dozen rows) and the top 500 slices; these caps only bind on old or
#: careless clients.
AVAILABILITY_MAX_ROWS = 20_000
SLICE_STATS_DEFAULT_LIMIT = 5_000

#: A query still running after this long is cancelled rather than holding a
#: pooled connection: no Atlas read takes more than a second or two when
#: healthy.
STATEMENT_TIMEOUT_MS = 30_000

#: Session settings for every Atlas read. JIT is off: these are short reads,
#: and Postgres compiles a plan whose estimated cost passes jit_above_cost
#: even when the costly branch never runs. The catalogue took 1186 ms with
#: JIT and 1.7 ms without on the shared stats store (2026-11-21), all of it
#: compiling a fallback scan that the one-time filter skipped; prod showed
#: 171 ms of the same. The sync keeps JIT for its big aggregates.
READ_SESSION_OPTIONS = f"-c statement_timeout={STATEMENT_TIMEOUT_MS} -c jit=off"


#: The condition every observation read starts from.
_OF_DATASET = "dataset_code = %s"


def _cache_seconds() -> float:
    try:
        return float(os.environ.get(CACHE_ENV, DEFAULT_CACHE_SECONDS))
    except ValueError:
        return DEFAULT_CACHE_SECONDS


class FontemStatsSource:
    """Read-only repository over the fontem_stats Postgres schema."""

    name = "fontem-stats-postgres"

    def __init__(self, dsn: str | None) -> None:
        # Strip the asyncpg dialect — psycopg3 (sync) doesn't speak it.
        normalised = (
            dsn.replace("postgresql+asyncpg://", "postgresql://") if dsn else None
        )
        # `$(VAR)` survives untouched if the Kubernetes env-var ordering
        # puts the URL before the variable it references — once observed
        # in prod (fontem-api with STATS_DATABASE_URL declared before
        # STATS_POSTGRES_PASSWORD). Detect and fail clean rather than
        # passing the literal to libpq, which 28P01s with the actual
        # username and a useless detail.
        if normalised and "$(" in normalised:
            self._dsn = None
            self._unsubstituted = True
        else:
            self._dsn = normalised
            self._unsubstituted = False
        self._pool: ConnectionPool | None = None
        self._pool_lock = threading.Lock()

    @property
    def configured(self) -> bool:
        """True when the DSN is set and free of unsubstituted `$(VAR)`s."""
        return self._dsn is not None

    def migrate(self) -> None:
        """Idempotent forward-migrations the API depends on.

        Today: `dataset_slice_stats` (per-dimension-slice value
        distribution) + `dataset_year_availability` (per-(level,
        slice, year) coverage). The init SQL declares both, but
        init scripts only run on fresh data directories — calling
        this from `_attach_state` brings already-deployed clusters
        forward without an out-of-band manual ALTER.

        Best-effort: if the user lacks CREATE on the schema (e.g.
        a read-only role), log and skip — the dataset query
        falls back gracefully (max_availability_pct = NULL,
        slice_stats = []).
        """
        if not self.configured:
            return
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS fontem_stats.dataset_slice_stats (
                        dataset_code      text     NOT NULL REFERENCES fontem_stats.dataset(code) ON DELETE CASCADE,
                        slice_key         text     NOT NULL,
                        dimensions        jsonb    NOT NULL DEFAULT '{}'::jsonb,
                        value_min         double precision,
                        value_max         double precision,
                        value_p02         double precision,
                        value_p50         double precision,
                        value_p98         double precision,
                        observation_count bigint   NOT NULL DEFAULT 0,
                        value_kind        text     NOT NULL DEFAULT 'sequential'
                                           CHECK (value_kind IN ('sequential','diverging')),
                        skew_ratio        double precision,
                        computed_at       timestamptz NOT NULL DEFAULT now(),
                        PRIMARY KEY (dataset_code, slice_key)
                    )
                    """,
                )
                cur.execute(
                    """
                    CREATE INDEX IF NOT EXISTS dataset_slice_stats_dataset_idx
                        ON fontem_stats.dataset_slice_stats (dataset_code)
                    """,
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS fontem_stats.dataset_stats (
                        dataset_code      text     PRIMARY KEY
                            REFERENCES fontem_stats.dataset(code) ON DELETE CASCADE,
                        value_min         double precision,
                        value_max         double precision,
                        value_p02         double precision,
                        value_p50         double precision,
                        value_p98         double precision,
                        observation_count bigint   NOT NULL DEFAULT 0,
                        time_min          timestamptz,
                        time_max          timestamptz,
                        value_kind        text     NOT NULL DEFAULT 'sequential'
                                           CHECK (value_kind IN ('sequential','diverging')),
                        computed_at       timestamptz NOT NULL DEFAULT now()
                    )
                    """,
                )
                # The best year coverage, kept per dataset by the sync
                # (stats_etl refresh_max_availability) so the catalog does
                # not take MAX over the 10M-row availability table on every
                # request. Rows still NULL fall back to that scan, one
                # dataset at a time, until their next sync fills them.
                cur.execute(
                    """
                    ALTER TABLE fontem_stats.dataset_stats
                        ADD COLUMN IF NOT EXISTS max_availability_pct double precision
                    """,
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS fontem_stats.dataset_year_availability (
                        dataset_code        text     NOT NULL
                            REFERENCES fontem_stats.dataset(code) ON DELETE CASCADE,
                        nuts_level          smallint NOT NULL,
                        slice_key           text     NOT NULL,
                        dimensions          jsonb    NOT NULL DEFAULT '{}'::jsonb,
                        year                smallint NOT NULL,
                        regions_with_value  int      NOT NULL DEFAULT 0,
                        regions_total       int,
                        availability_pct    double precision,
                        computed_at         timestamptz NOT NULL DEFAULT now(),
                        PRIMARY KEY (dataset_code, nuts_level, slice_key, year)
                    )
                    """,
                )
                cur.execute(
                    """
                    CREATE INDEX IF NOT EXISTS dataset_year_availability_dataset_idx
                        ON fontem_stats.dataset_year_availability (dataset_code)
                    """,
                )
                conn.commit()
        except psycopg.Error:
            # Don't unwind app boot. list_datasets handles missing
            # tables: slice_stats defaults to [], max_availability_pct
            # to NULL when the join target doesn't exist.
            pass

    @contextmanager
    def _connect(self):
        """Yield a fresh psycopg connection with a 5s connect timeout.

        For boot-time migrations and the health probe, which want a real
        connect. Reads go through `_read()`.
        """
        if not self._dsn:
            raise RuntimeError("STATS_DATABASE_URL not set")
        conn = psycopg.connect(self._dsn, connect_timeout=5)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _read(self):
        """Yield a pooled connection for a read.

        Autocommit, so no transaction is left open between requests; each
        connection is checked on the way out of the pool, so a restarted
        store costs one reconnect rather than a failed request.
        """
        if not self._dsn:
            raise RuntimeError("STATS_DATABASE_URL not set")
        with self._pool_lock:
            if self._pool is None:
                self._pool = ConnectionPool(
                    self._dsn, min_size=1, max_size=POOL_MAX, timeout=30,
                    kwargs={
                        "connect_timeout": 5, "autocommit": True,
                        "options": READ_SESSION_OPTIONS,
                    },
                    check=ConnectionPool.check_connection,
                    name="fontem-stats", open=True,
                )
        with self._pool.connection() as conn:
            yield conn

    def read_rows(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """One read-only query's rows as dicts, on the pooled connection.

        For readers of a source's own schema (``amf`` …) that have no typed
        method here; the role is read-only and autocommit, so nothing a query
        does can stay open."""
        with self._read() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(sql, params or {})
            return list(cur.fetchall())

    # ── Health ───────────────────────────────────────────────────────

    def health(self) -> SourceHealth:
        if not self.configured:
            if self._unsubstituted:
                return SourceHealth(
                    name=self.name,
                    status="unconfigured",
                    detail=(
                        "STATS_DATABASE_URL contains an unsubstituted "
                        "$(VAR) reference — the env-var that the URL "
                        "references is declared after it in the pod "
                        "spec. Reorder the env list so the password "
                        "var comes first."
                    ),
                )
            return SourceHealth(
                name=self.name,
                status="unconfigured",
                detail="STATS_DATABASE_URL is not set on this pod",
            )
        started = time.perf_counter()
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        except psycopg.OperationalError as exc:
            return SourceHealth(
                name=self.name, status="down", detail=str(exc)[:200],
            )
        return SourceHealth(
            name=self.name, status="ok",
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
        )

    # ── Catalog ──────────────────────────────────────────────────────

    _DATASETS_CORE_SQL = """
        SELECT d.code, d.label, d.theme, d.source, d.nuts_levels, d.time_unit,
               d.update_freq::text AS update_freq, d.enabled,
               d.notes, d.dim_ids,
               -- Without the region names: 81% of the catalog on prod
               -- (1.07 of 1.32 MB), and the picker never reads them.
               -- The map names regions from the boundaries it draws.
               d.dim_labels - 'geo' AS dim_labels,
               r.started_at         AS last_sync_started_at,
               r.upstream_modified  AS last_upstream_modified,
               r.rows_total         AS last_sync_rows,
               '[]'::jsonb          AS slice_stats,
               -- The max year-coverage for this dataset across every
               -- (level, slice, year) — feeds the Atlas "hide
               -- low-coverage datasets" toggle. Kept per dataset by the
               -- sync; NULL when no availability rows exist yet (pre-
               -- backfill cluster); the frontend treats NULL as
               -- "show everything" so the toggle no-ops gracefully.
               COALESCE(s.max_availability_pct, a.max_availability_pct)
                   AS max_availability_pct,
               -- Per-dataset aggregate value range + observed time
               -- window. Drives the catalog "X spans 0–125 across
               -- 2000–2024" line and the stable colour scale used
               -- when "view this dataset over time" pins to the
               -- dataset-wide range. NULLs when no observations or
               -- pre-backfill cluster; frontend falls back to
               -- per-data bounds when missing.
               s.value_min, s.value_max,
               s.value_p02, s.value_p50, s.value_p98,
               s.observation_count, s.time_min, s.time_max,
               s.value_kind
        FROM fontem_stats.dataset d
        LEFT JOIN LATERAL (
            SELECT started_at, upstream_modified, rows_total
            FROM fontem_stats.sync_run
            WHERE dataset_code = d.code AND status = 'success'
            ORDER BY started_at DESC LIMIT 1
        ) r ON true
        LEFT JOIN fontem_stats.dataset_stats s ON s.dataset_code = d.code
        -- Only for a dataset the sync has not stored it for yet: the
        -- outer test is a one-time filter, so a stored value skips the
        -- scan. Taking MAX here for every dataset read 417k pages (3.3
        -- GB) per request on prod, about a minute from a cold disk.
        LEFT JOIN LATERAL (
            SELECT MAX(availability_pct) AS max_availability_pct
            FROM fontem_stats.dataset_year_availability
            WHERE dataset_code = d.code AND s.max_availability_pct IS NULL
        ) a ON true
        WHERE d.enabled
        ORDER BY d.theme, d.code
    """

    @cached_by_args(_cache_seconds, maxsize=4)
    def list_datasets(self) -> list[dict[str, Any]]:
        # Slice stats are NOT embedded here — migration datasets
        # carry tens of thousands of dimension combinations (45k for
        # migr_imm1ctz alone, 230k+ across the catalog). Embedding
        # would push /datasets to 57MB. Frontend fetches per-dataset
        # via fetch_slice_stats() once a dataset is selected.
        # `max_availability_pct` IS embedded — it's a single float per
        # row, cheap to compute, and feeds the dataset-picker filter
        # which has to apply before any dataset is selected.
        with self._read() as conn, conn.cursor() as cur:
            cur.execute(self._DATASETS_CORE_SQL)
            cols = [c.name for c in cur.description]
            rows = [dict(zip(cols, row)) for row in cur.fetchall()]
        for row in rows:
            row["headline"] = HEADLINES.get(row["code"])
        return rows

    @cached_by_args(_cache_seconds, maxsize=64,
                    keep=lambda rows: len(rows) <= SERIES_CACHE_MAX_ROWS)
    def fetch_year_availability(
        self, dataset: str, nuts_level: int | None = None,
        dimensions: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Per-(nuts_level, slice, year) coverage rows for one dataset.

        Drives the Atlas "hide low-coverage years/datasets" toggles.
        ``nuts_level`` and ``dimensions`` (one slice, exactly) narrow it
        through the primary key; the map asks for one slice at one level
        (a few dozen rows). Unfiltered, a migration cube is over a million
        rows, so only small answers are cached.

        Returns an empty list when the table is missing (e.g.
        mid-migration on a read-only role) — frontend treats absent
        availability as "show everything" and the toggle simply
        no-ops, which is safer than 500-ing the dataset selector.
        """
        where, params = self._sidecar_filter(dataset, nuts_level, dimensions)
        try:
            with self._read() as conn, conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT nuts_level, dimensions, year,
                           regions_with_value, regions_total,
                           availability_pct
                    FROM fontem_stats.dataset_year_availability
                    WHERE {where}
                    ORDER BY nuts_level, slice_key, year
                    LIMIT {AVAILABILITY_MAX_ROWS}
                    """,
                    params,
                )
                cols = [c.name for c in cur.description]
                return [dict(zip(cols, row)) for row in cur.fetchall()]
        except psycopg.errors.UndefinedTable:
            return []

    @staticmethod
    def _sidecar_filter(dataset: str, nuts_level: int | None,
                        dimensions: dict[str, Any] | None) -> tuple[str, list]:
        """WHERE clause over the availability primary key
        (dataset_code, nuts_level, slice_key, year). ``slice_key`` is
        ``md5(dimensions::text)``, and jsonb normalises key order, so the
        caller's dict finds its slice whatever order it lists the keys in."""
        where, params = [_OF_DATASET], [dataset]
        if nuts_level is not None:
            where.append("nuts_level = %s")
            params.append(nuts_level)
        if dimensions is not None:
            where.append("slice_key = md5(%s::jsonb::text)")
            params.append(json.dumps(dimensions))
        return " AND ".join(where), params

    @cached_by_args(_cache_seconds, maxsize=64,
                    keep=lambda rows: len(rows) <= SERIES_CACHE_MAX_ROWS)
    def fetch_slice_stats(
        self, dataset: str, nuts_level: int | None = None,
        dimensions: dict[str, Any] | None = None, limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Slice stats for a single dataset, richest slice first.

        Catalog-time aggregation; nothing is recomputed here. Optional
        narrowing: ``nuts_level`` keeps the slices the dataset has at that
        level, ``dimensions`` keeps exactly one slice, ``limit`` the first
        N. The migration cubes carry 20-46k slices; the map asks for the
        top few hundred at its level (~50 ms on prod). Returns an empty list
        when the table is missing — frontend falls back to per-data bounds.
        """
        where, params = ["s.dataset_code = %s"], [dataset]
        if dimensions is not None:
            where.append("s.slice_key = md5(%s::jsonb::text)")
            params.append(json.dumps(dimensions))
        if nuts_level is not None:
            where.append(
                "EXISTS (SELECT 1 FROM fontem_stats.dataset_year_availability a "
                "WHERE a.dataset_code = s.dataset_code AND a.nuts_level = %s "
                "AND a.slice_key = s.slice_key)")
            params.append(nuts_level)
        limit_sql = "LIMIT %s"
        params.append(limit if limit is not None else SLICE_STATS_DEFAULT_LIMIT)
        try:
            with self._read() as conn, conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT s.dimensions, s.value_min, s.value_max,
                           s.value_p02, s.value_p50, s.value_p98,
                           s.observation_count, s.value_kind, s.skew_ratio
                    FROM fontem_stats.dataset_slice_stats s
                    WHERE {' AND '.join(where)}
                    ORDER BY s.observation_count DESC, s.slice_key
                    {limit_sql}
                    """,
                    params,
                )
                cols = [c.name for c in cur.description]
                return [dict(zip(cols, row)) for row in cur.fetchall()]
        except psycopg.errors.UndefinedTable:
            return []

    # ── Series ───────────────────────────────────────────────────────

    # Only small answers are kept. The map asks for one slice at a time
    # (hundreds to a few thousand rows), but anyone can ask for a whole
    # dataset, up to the 100k-row cap: hundreds of MB of Python objects.
    # Holding 16 of those OOM-killed prod fontem-api on 2026-10-14.
    @cached_by_args(_cache_seconds, maxsize=16,
                    keep=lambda rows: len(rows) <= SERIES_CACHE_MAX_ROWS)
    def fetch_series(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
        self,
        *,
        dataset: str,
        geo: list[str] | None,
        nuts_level: int | None,
        start: int | None,
        end: int | None,
        dim_filter: dict[str, Any] | None,
        row_limit: int,
    ) -> list[Observation]:
        where: list[str] = [_OF_DATASET]
        params: list[Any] = [dataset]
        if geo:
            where.append("geo_code = ANY(%s)")
            params.append(geo)
        if nuts_level is not None:
            where.append("char_length(geo_code) = %s")
            params.append(nuts_level + 2)
        if start is not None:
            where.append("time >= make_date(%s, 1, 1)")
            params.append(start)
        if end is not None:
            where.append("time <= make_date(%s, 12, 31)")
            params.append(end)
        if dim_filter:
            where.append("dimensions @> %s::jsonb")
            params.append(json.dumps(dim_filter))

        sql_query = f"""
            SELECT geo_code,
                   EXTRACT(YEAR FROM time)::int AS year,
                   time,
                   dimensions,
                   value,
                   flags
            FROM fontem_stats.observation
            WHERE {' AND '.join(where)}
            ORDER BY geo_code, time, dimensions
            LIMIT %s
        """
        params.append(row_limit)
        with self._read() as conn, conn.cursor() as cur:
            cur.execute(sql_query, params)
            return [
                Observation(
                    geo_code=r[0], year=r[1], time=r[2],
                    dimensions=r[3], value=r[4], flags=r[5],
                )
                for r in cur.fetchall()
            ]

    @cached_by_args(_cache_seconds, maxsize=128,
                    keep=lambda rows: len(rows) <= SERIES_CACHE_MAX_ROWS)
    def fetch_points(
        self,
        dataset: str,
        *,
        dims: dict[str, tuple[str, ...]],
        geo: tuple[str, ...] | None = None,
        since: int | None = None,
    ) -> list[dict[str, Any]]:
        """Observations of one dataset whose dimensions take one of the
        listed values each: ``{"series": ("shweal",), "percentile":
        ("p90p100", "p99p100")}``. ``fetch_series`` matches one exact slice;
        a profile that wants several groups of several series in one read
        needs a set per dimension. ``since`` is a first year; ``geo`` store
        codes. Capped like a series read."""
        where = [_OF_DATASET]
        params: list[Any] = [dataset]
        if geo:
            where.append("geo_code = ANY(%s)")
            params.append(list(geo))
        if since is not None:
            where.append("time >= make_date(%s, 1, 1)")
            params.append(since)
        for key, values in sorted(dims.items()):
            where.append("dimensions ->> %s = ANY(%s)")
            params.extend([key, list(values)])
        params.append(SERIES_CACHE_MAX_ROWS)
        with self._read() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT geo_code, time, dimensions, value
                FROM fontem_stats.observation
                WHERE {' AND '.join(where)}
                ORDER BY geo_code, time
                LIMIT %s
                """,
                params,
            )
            return [{"geo": r[0], "time": r[1], "dimensions": r[2], "value": r[3]}
                    for r in cur.fetchall()]
