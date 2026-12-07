"""Generic Eurostat → Postgres loader.

One class, parameterised by the dataset row from the catalog. Adding
a new dataset is *register the row + invoke sync(code)* — no per-
dataset code.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timezone
from dataclasses import dataclass

from .db import StatsDatabase
from .ecb_source import EcbSource
from .eurostat_source import DatasetMetadata, EurostatSource
from .oecd_source import OecdSource
from .taxobs_source import TaxObsSource
from .undp_source import UndpSource
from .wid_source import WidSource

logger = logging.getLogger(__name__)

#: Time units whose datasets the weekly sweep reloads only in part.
FREQUENT_UNITS = ("month", "week")
#: How many years back the weekly sweep (``sync --all --force``) reloads a
#: monthly or weekly dataset. The whole history of migr_asyappctzm is 105M
#: rows and took 6.8 of the sweep's 10.2 hours on 2026-11-01; on 11-08 the
#: 12-hour deadline killed it mid-load, and every dataset after it in the
#: alphabet missed its reload. Revisions to such series land in the recent
#: months, and the daily sync covers the newest ones; a full rebuild of one
#: dataset is still ``sync <code> --force``.
RECENT_YEARS = 3


@dataclass
class SyncResult:
    code: str
    status: str   # 'success' | 'failed' | 'skipped'
    rows_total: int = 0
    error: str | None = None


def _fallback_metadata(code: str, cat_date: "date | None") -> DatasetMetadata:
    """Minimal metadata for when the probe is unavailable.

    upstream_modified drives the freshness watermark, so it must not be
    invented as "now" — that would record a sync as covering data it
    never saw. Use the catalogue date when we have one; otherwise epoch,
    which simply means "no watermark advance" and leaves the dataset due
    again next run.
    """
    stamp = (datetime.combine(cat_date, time.min, tzinfo=timezone.utc)
             if cat_date is not None
             else datetime.fromtimestamp(0, tz=timezone.utc))
    return DatasetMetadata(
        code=code, label="", upstream_modified=stamp,
        dim_ids=[], dim_sizes=[], dim_labels={},
    )



class EurostatLoader:
    def __init__(
        self,
        source: EurostatSource,
        db: StatsDatabase,
    ) -> None:
        self._source = source
        self._db = db
        # Fetched at most once per Loader (i.e. once per sync run) and
        # reused for every dataset. None until the first lookup; an empty
        # dict after a failed fetch, so a catalogue outage degrades to the
        # old per-dataset probe rather than skipping everything.
        self._catalogue: dict[str, "date"] | None = None

    def _catalogue_date(self, code: str) -> "date | None":
        """Upstream 'last update of data' for `code`, from the cached
        catalogue. Returns None when unknown — callers must treat that as
        'no information', never as 'unchanged'."""
        if self._catalogue is None:
            try:
                self._catalogue = self._source.fetch_catalogue_updates()
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning(
                    "eurostat catalogue unavailable (%s); "
                    "falling back to per-dataset probes", exc,
                )
                self._catalogue = {}
        val = self._catalogue.get(code.lower())
        # Only a genuine date may short-circuit a sync. A malformed or
        # unparsed catalogue entry is missing information, and missing
        # information must never be read as "upstream unchanged".
        return val if isinstance(val, date) else None

    def _catalogue_says_unchanged(
        self, code: str, last_upstream: "datetime | None", *, force: bool,
    ) -> bool:
        """True only when the catalogue positively states upstream is older
        than our watermark. Day granularity vs a timestamp watermark means a
        same-day tie is ambiguous, so it returns False and lets the caller
        fall through to the authoritative probe."""
        if force or last_upstream is None:
            return False
        cat_date = self._catalogue_date(code)
        if cat_date is None or cat_date >= last_upstream.date():
            return False
        logger.info(
            "%s: upstream unchanged per catalogue (%s < %s); skipping",
            code, cat_date, last_upstream.date(),
        )
        return True

    def _metadata_or_fallback(self, code: str) -> DatasetMetadata:
        """Dimension labels are a nice-to-have; the data comes from the bulk
        TSV endpoint, which handles sizes this probe chokes on. Losing labels
        for one dataset beats failing it — that asymmetry is what turned a
        413 into a red nightly run. Existing labels are left in place rather
        than blanked."""
        try:
            meta = self._source.fetch_metadata(code)
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning(
                "%s: metadata probe failed (%s); syncing without refreshed "
                "dimension labels", code, exc,
            )
            return _fallback_metadata(code, self._catalogue_date(code))
        if meta.dim_ids:
            self._db.update_dataset_metadata(
                code, dim_ids=meta.dim_ids, dim_sizes=meta.dim_sizes,
                dim_labels=meta.dim_labels,
            )
        return meta

    def _start_period(self, ds, last_upstream: "datetime | None",  # pylint: disable=too-many-arguments
                      meta: DatasetMetadata, *, force: bool,
                      recent_years: int | None) -> int | None:
        """The first year to fetch; None for the whole history.

        An unforced sync of a dataset that holds data fetches from the year
        before its newest observation. A forced one rebuilds everything,
        except a monthly or weekly dataset in the weekly sweep
        (``recent_years``), which reloads only its last years."""
        if not force and last_upstream is not None:
            last_year = self._db.max_observed_year(ds.code)
            if last_year is None:
                return None
            logger.info("%s: incremental fetch from %d (upstream changed: "
                        "last=%s now=%s)", ds.code, last_year - 1,
                        last_upstream, meta.upstream_modified)
            return last_year - 1
        if (force and recent_years and ds.time_unit in FREQUENT_UNITS
                and self._db.max_observed_year(ds.code) is not None):
            start = date.today().year - recent_years
            logger.info("%s: forced reload of the years from %d", ds.code, start)
            return start
        return None

    # sync() carries the full Eurostat → Postgres pipeline state inline
    # (run row, observation iterator, batch counters, freshness probes,
    # error capture). Splitting it into 3 sub-methods would force shared
    # state into instance attributes, which is worse — the locals here
    # are the actual loop variables of one sequential pipeline.
    def sync(self, code: str, *, force: bool = False,  # pylint: disable=too-many-locals
             recent_years: int | None = None) -> SyncResult:
        ds = self._db.get_dataset(code)
        if ds is None:
            return SyncResult(
                code=code, status="failed",
                error=f"dataset {code} not in catalog",
            )
        if not ds.enabled and not force:
            return SyncResult(code=code, status="skipped")

        run_id = self._db.start_run(code)
        try:
            _, last_upstream = self._db.last_successful_run(code)

            # Cheap gate first. The catalogue answers "is upstream newer?"
            # for every dataset in one request; the per-dataset probe below
            # can cost megabytes for a wide dataset and 413s outright for
            # migr_asyappctzm, which used to fail the whole nightly run.
            #
            # Only a STRICTLY older catalogue date short-circuits: the
            # catalogue carries a date where our watermark is a timestamp,
            # so a same-day tie is ambiguous and falls through to the
            # authoritative probe rather than risking a missed update.
            if self._catalogue_says_unchanged(code, last_upstream, force=force):
                self._db.finish_run(
                    run_id, status="skipped",
                    upstream_modified=last_upstream,
                )
                return SyncResult(code=code, status="skipped")

            meta = self._metadata_or_fallback(code)
            if (not force and last_upstream is not None
                    and meta.upstream_modified <= last_upstream):
                self._db.finish_run(
                    run_id, status="skipped",
                    upstream_modified=meta.upstream_modified,
                )
                logger.info(
                    "%s: upstream unchanged (last=%s); skipping",
                    code, last_upstream,
                )
                return SyncResult(code=code, status="skipped")

            # Incremental fetch: when this dataset has been synced
            # before AND we're not in --force mode, restrict the bulk
            # TSV pull to the year before our most-recent observation
            # via Eurostat's `startPeriod=YYYY` filter. The
            # observation PK makes the overlap idempotent. First-ever
            # sync (no prior data → max_observed_year is None) and
            # --force runs still pull the full history; --force is
            # the weekly reconcile that catches pre-startPeriod
            # historical revisions. With ``recent_years`` (the weekly
            # sweep) a monthly or weekly dataset that already holds data
            # reloads only its last years: see RECENT_YEARS.
            start_period = self._start_period(
                ds, last_upstream, meta, force=force, recent_years=recent_years)

            total = 0
            for batch in self._source.iter_observations(
                code, start_period=start_period,
            ):
                inserted, _ = self._db.bulk_upsert_observations(code, batch)
                total += inserted
                if total % 50_000 == 0:
                    logger.info("%s: %d rows so far", code, total)

            self._db.finish_run(
                run_id, status="success",
                rows_inserted=total, rows_total=total,
                upstream_modified=meta.upstream_modified,
            )
            logger.info("%s: synced %d rows (upstream=%s)",
                        code, total, meta.upstream_modified)

            # Recompute slice stats so the Atlas legend + colour
            # scale stay in sync with the new observations. Cheap
            # enough to do on every successful sync (one aggregation
            # query per slice). Failures here don't unwind the sync —
            # the observations are already committed; stats can be
            # refilled out-of-band via `stats-etl recompute-stats`.
            try:
                self._db.migrate_slice_stats()
                slice_rows = self._db.recompute_slice_stats(code)
                logger.info("%s: recomputed stats for %d slice(s)",
                            code, slice_rows)
            except Exception as stats_exc:  # pylint: disable=broad-except
                logger.warning(
                    "%s: slice-stats recompute failed (%s); "
                    "sync itself succeeded — recompute via "
                    "`stats-etl recompute-stats %s`",
                    code, stats_exc, code,
                )

            # Recompute the dataset-level aggregate (one row per
            # dataset: value_min/max + percentiles + time_min/max
            # across every slice and every period). Used by the
            # Atlas catalog view + by "show this dataset over time"
            # to pin a stable colour scale. Cheap relative to slice
            # stats — one aggregation over `observation` filtered to
            # this dataset_code, the existing index on dataset_code
            # makes it fast. Same best-effort contract.
            try:
                self._db.migrate_dataset_stats()
                self._db.recompute_dataset_stats(code)
                logger.info("%s: recomputed dataset-level stats", code)
            except Exception as ds_exc:  # pylint: disable=broad-except
                logger.warning(
                    "%s: dataset-stats recompute failed (%s); "
                    "sync itself succeeded — recompute via "
                    "`stats-etl recompute-dataset-stats %s`",
                    code, ds_exc, code,
                )

            # Recompute per-year availability so the Atlas frontend
            # can hide low-coverage years (and low-coverage datasets)
            # without the user having to discover them mid-explore.
            # Same best-effort pattern as slice-stats — failure here
            # doesn't unwind the sync, and `stats-etl
            # recompute-availability` can patch up out-of-band.
            try:
                self._db.migrate_year_availability()
                # Only the years we actually fetched can have changed,
                # and bounding them lets TimescaleDB skip chunks. A full
                # pull (start_period None) rebuilds everything.
                avail_rows = self._db.recompute_year_availability(
                    code, since_year=start_period,
                )
                logger.info("%s: recomputed availability for %d (level,slice,year) row(s)",
                            code, avail_rows)
                # The catalog reads the best coverage from here rather
                # than taking MAX over the availability table per request.
                # (The dataset-stats step above migrated its table.)
                self._db.refresh_max_availability(code)
            except Exception as avail_exc:  # pylint: disable=broad-except
                logger.warning(
                    "%s: year-availability recompute failed (%s); "
                    "sync itself succeeded — recompute via "
                    "`stats-etl recompute-availability %s`",
                    code, avail_exc, code,
                )

            return SyncResult(
                code=code, status="success", rows_total=total,
            )
        except Exception as exc:  # pylint: disable=broad-except
            self._db.finish_run(
                run_id, status="failed",
                error_message=str(exc)[:1000],
            )
            logger.exception("%s: sync failed", code)
            return SyncResult(code=code, status="failed", error=str(exc))


def _new_source(name: str):
    """The client for a catalog row's `source`; None when there is none.
    Looked up at call time, so tests can replace a client class."""
    if name == "eurostat":
        return EurostatSource()
    if name == "wid":
        return WidSource()
    if name == "ecb":
        return EcbSource()
    if name == "oecd":
        return OecdSource()
    if name == "taxobs":
        return TaxObsSource()
    if name == "undp":
        return UndpSource()
    return None


class _Loaders:
    """One loader per source, built on first use, all on one database."""

    def __init__(self, db: StatsDatabase) -> None:
        self._db = db
        self._by_source: dict[str, EurostatLoader] = {}

    def sync(self, code: str, *, force: bool,
             recent_years: int | None = None) -> SyncResult:
        ds = self._db.get_dataset(code)
        name = ds.source if ds is not None else "eurostat"
        if name not in self._by_source:
            source = _new_source(name)
            if source is None:
                return SyncResult(code=code, status="failed",
                                  error=f"{code}: no client for source {name!r}")
            self._by_source[name] = EurostatLoader(source, self._db)
        return _sync_retrying_deadlock(self._by_source[name], code, force=force,
                                       recent_years=recent_years)


def sync_one(code: str, *, force: bool = False) -> SyncResult:
    """Convenience constructor + run, used by the CLI."""
    return _Loaders(StatsDatabase()).sync(code, force=force)


def sync_many(codes: list[str], *, force: bool = False,
              recent_years: int | None = None) -> list[SyncResult]:
    """Sequential — Eurostat rate-limits aggressively when parallel."""
    db = StatsDatabase()
    loaders = _Loaders(db)
    # Per-dataset `recompute_year_availability` reads from
    # `fontem_stats.level_universe` instead of recomputing the
    # level-wide region counts inline (a full-hypertable scan per
    # dataset; was the only non-trivial query in the schema at ~20s
    # mean). Refresh the cache once before the batch loop runs;
    # within-batch drift is fine — datasets refresh existing geo_codes
    # rather than introducing new ones. Failures are non-fatal:
    # stale denominators degrade availability_pct gracefully.
    try:
        db.migrate_year_availability()
        n = db.recompute_level_universe()
        logger.info("level_universe refreshed (%d level row(s))", n)
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("level_universe refresh failed (%s) — denominators"
                       " may be stale", exc)
    return [loaders.sync(c, force=force, recent_years=recent_years) for c in codes]


def _sync_retrying_deadlock(loader: "EurostatLoader", code: str, *,
                            force: bool, recent_years: int | None = None) -> SyncResult:
    """One more attempt when Postgres picked this sync as a deadlock victim.

    Postgres aborts one side of a deadlock and the other goes on, so a
    second attempt usually finds the lock gone; on 2026-10-25 the other
    side was TimescaleDB's compression job (the weekly now pauses it, see
    cron.py). Any other failure is reported as it is."""
    result = loader.sync(code, force=force, recent_years=recent_years)
    if result.status == "failed" and "deadlock detected" in (result.error or ""):
        logger.warning("%s: lost a deadlock; retrying once", code)
        result = loader.sync(code, force=force, recent_years=recent_years)
    return result
