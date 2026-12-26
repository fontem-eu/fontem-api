"""Read-path coverage for FontemStatsSource.

Every method here is the only place Atlas issues SQL against fontem_stats,
so the behaviour worth pinning is what happens when the store is *not*
pristine: a missing table mid-migration, a read-only role, a database that
will not answer. Each of those has a deliberate degradation, and each of
them used to be untested.

psycopg is mocked. The SQL is not the subject — the flow control around it
is. DSN normalisation lives in test_source_dsn.py and is not repeated here.
"""
from __future__ import annotations

# pylint: disable=missing-function-docstring,protected-access
# pylint: disable=unsupported-membership-test

import contextlib
import json
from unittest.mock import MagicMock, patch

import psycopg
import pytest

from src.atlas_api.sources.fontem_stats import FontemStatsSource

DSN = "postgresql://u:p@h/db"


def _source_with_cursor(cur):
    """A configured source whose connections (fresh or pooled) yield a
    scripted cursor."""
    src = FontemStatsSource(DSN)
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    ctx = MagicMock()
    ctx.__enter__.return_value = conn
    ctx.__exit__.return_value = False
    patched = contextlib.ExitStack()
    patched.enter_context(patch.object(src, "_connect", return_value=ctx))
    patched.enter_context(patch.object(src, "_read", return_value=ctx))
    return src, patched, conn


def _cursor(rows, cols=("a", "b")):
    cur = MagicMock()
    cur.fetchall.return_value = rows
    cur.description = [MagicMock(name=c) for c in cols]
    for m, c in zip(cur.description, cols):
        m.name = c
    return cur


# ── _connect ──────────────────────────────────────────────────

def test_connecting_without_a_dsn_is_an_explicit_error():
    src = FontemStatsSource(None)
    with pytest.raises(RuntimeError, match="STATS_DATABASE_URL"):
        with src._connect():
            pass


def test_the_connection_is_closed_even_when_the_body_raises():
    src = FontemStatsSource(DSN)
    conn = MagicMock()
    boom = ValueError("boom")
    with patch.object(psycopg, "connect", return_value=conn):
        with pytest.raises(ValueError):
            with src._connect():
                raise boom
    conn.close.assert_called_once()


# ── health ────────────────────────────────────────────────────

def test_health_is_ok_and_timed_when_the_database_answers():
    cur = _cursor([])
    src, patched, _ = _source_with_cursor(cur)
    with patched:
        h = src.health()
    assert h.status == "ok"
    assert h.latency_ms is not None
    assert h.latency_ms >= 0
    cur.execute.assert_called_once_with("SELECT 1")


def test_health_is_down_rather_than_raising_when_the_database_refuses():
    src = FontemStatsSource(DSN)
    with patch.object(src, "_connect", side_effect=psycopg.OperationalError("no route")):
        h = src.health()
    assert h.status == "down"
    assert "no route" in h.detail


def test_an_unsubstituted_env_var_is_diagnosed_not_just_reported_missing():
    # The failure mode this names was observed in prod: libpq otherwise
    # 28P01s with the literal, which reads as a wrong password.
    src = FontemStatsSource("postgresql://u:$(PW)@h/db")
    h = src.health()
    assert h.status == "unconfigured"
    assert "$(VAR)" in h.detail


# ── migrate ───────────────────────────────────────────────────

def test_migrate_is_a_no_op_when_unconfigured():
    src = FontemStatsSource(None)
    with patch.object(psycopg, "connect") as conn:
        src.migrate()
    conn.assert_not_called()


def test_migrate_runs_its_statements_when_configured():
    cur = _cursor([])
    src, patched, _ = _source_with_cursor(cur)
    with patched:
        src.migrate()
    assert cur.execute.called


def test_migrate_survives_a_read_only_role():
    # A role without CREATE must not take the API down: the dataset query
    # degrades to NULL availability and empty slice stats.
    src = FontemStatsSource(DSN)
    with patch.object(
        src, "_connect",
        side_effect=psycopg.errors.InsufficientPrivilege("no CREATE"),
    ):
        src.migrate()  # must not raise


# ── catalogue reads ───────────────────────────────────────────

def test_list_datasets_maps_rows_onto_column_names():
    cur = _cursor([("nama_10_gdp", "GDP")], cols=("code", "label"))
    src, patched, _ = _source_with_cursor(cur)
    with patched:
        rows = src.list_datasets()
    assert rows == [{"code": "nama_10_gdp", "label": "GDP", "headline": None}]


def test_list_datasets_names_the_slice_a_dataset_opens_on():
    # Children's poverty opens on children in %, not on its richest slice.
    cur = _cursor([("ilc_peps01n", "Children at risk")], cols=("code", "label"))
    src, patched, _ = _source_with_cursor(cur)
    with patched:
        rows = src.list_datasets()
    assert rows[0]["headline"] == {"age": "Y_LT18", "sex": "T", "unit": "PC"}


def test_the_catalogue_reads_the_stored_coverage_and_no_region_names():
    """The catalogue read 417k pages (3.3 GB) per request on prod taking
    MAX over dataset_year_availability, about a minute from a cold disk.
    It reads the value the sync stores, scanning only for a dataset not
    stored yet; and leaves out the region names (81% of the payload),
    which the picker never reads. The real plan was checked on Postgres:
    the scan sits under a one-time filter and runs only where needed."""
    sql = " ".join(FontemStatsSource._DATASETS_CORE_SQL.split())
    assert "d.dim_labels - 'geo' AS dim_labels" in sql
    assert ("COALESCE(s.max_availability_pct, a.max_availability_pct) "
            "AS max_availability_pct") in sql
    assert "WHERE dataset_code = d.code AND s.max_availability_pct IS NULL" in sql
    # the stored value has to be joined before the lateral that tests it
    assert sql.index("LEFT JOIN fontem_stats.dataset_stats s") < sql.index(
        "FROM fontem_stats.dataset_year_availability")


def test_migrate_adds_the_stored_coverage_column():
    cur = _cursor([])
    src, patched, _ = _source_with_cursor(cur)
    with patched:
        src.migrate()
    statements = [" ".join(c.args[0].split()) for c in cur.execute.call_args_list]
    assert any("ADD COLUMN IF NOT EXISTS max_availability_pct" in s for s in statements)


def test_year_availability_is_scoped_to_the_dataset():
    cur = _cursor([(2, "{}", 2020, 5, 10, 50.0)],
                  cols=("nuts_level", "dimensions", "year",
                        "regions_with_value", "regions_total", "availability_pct"))
    src, patched, _ = _source_with_cursor(cur)
    with patched:
        rows = src.fetch_year_availability("nama_10_gdp")
    assert rows[0]["availability_pct"] == 50.0
    assert list(cur.execute.call_args[0][1]) == ["nama_10_gdp"]


def test_year_availability_is_empty_when_the_table_is_missing():
    # Mid-migration, or a role that cannot see it. Absent availability means
    # "show everything" to the frontend, which beats 500-ing the selector.
    src = FontemStatsSource(DSN)
    with patch.object(src, "_read", side_effect=psycopg.errors.UndefinedTable("nope")):
        assert src.fetch_year_availability("x") == []


def test_slice_stats_are_scoped_to_the_dataset():
    cur = _cursor([("{}", 1.0, 9.0)], cols=("dimensions", "value_min", "value_max"))
    src, patched, _ = _source_with_cursor(cur)
    with patched:
        rows = src.fetch_slice_stats("nama_10_gdp")
    assert rows[0]["value_max"] == 9.0
    assert list(cur.execute.call_args[0][1])[0] == "nama_10_gdp"


def test_slice_stats_are_empty_when_the_table_is_missing():
    src = FontemStatsSource(DSN)
    with patch.object(src, "_read", side_effect=psycopg.errors.UndefinedTable("nope")):
        assert src.fetch_slice_stats("x") == []


# ── narrowing the sidecars (the map asks for one level, one slice) ──────

def test_availability_narrows_to_one_level_and_one_slice_through_the_key():
    cur = _cursor([], cols=("nuts_level", "dimensions", "year",
                            "regions_with_value", "regions_total", "availability_pct"))
    src, patched, _ = _source_with_cursor(cur)
    with patched:
        src.fetch_year_availability("migr_imm1ctz", nuts_level=0,
                                    dimensions={"sex": "T", "age": "TOTAL"})
    sql, params = cur.execute.call_args[0]
    assert "nuts_level = %s" in sql
    # slice_key is md5(dimensions::text); jsonb normalises the key order.
    assert "slice_key = md5(%s::jsonb::text)" in sql
    assert params[0] == "migr_imm1ctz"
    assert params[1] == 0
    assert json.loads(params[2]) == {"sex": "T", "age": "TOTAL"}


def test_slice_stats_keep_the_slices_present_at_a_level_richest_first():
    cur = _cursor([], cols=("dimensions",))
    src, patched, _ = _source_with_cursor(cur)
    with patched:
        src.fetch_slice_stats("migr_imm1ctz", nuts_level=0, limit=500)
    sql, params = cur.execute.call_args[0]
    assert "EXISTS (SELECT 1 FROM fontem_stats.dataset_year_availability a" in sql
    assert "ORDER BY s.observation_count DESC" in sql
    assert "LIMIT %s" in sql
    assert list(params) == ["migr_imm1ctz", 0, 500]


def test_slice_stats_for_exactly_one_slice():
    cur = _cursor([], cols=("dimensions",))
    src, patched, _ = _source_with_cursor(cur)
    with patched:
        src.fetch_slice_stats("crim_off_cat", dimensions={"iccs": "ICCS0401", "unit": "NR"})
    sql, params = cur.execute.call_args[0]
    assert "s.slice_key = md5(%s::jsonb::text)" in sql
    assert "EXISTS" not in sql
    assert json.loads(params[1]) == {"iccs": "ICCS0401", "unit": "NR"}


def test_unnarrowed_sidecars_are_capped():
    """A migration cube's availability is 1.27M rows; built in Python that is
    over a gigabyte per request. Unnarrowed answers stop at a ceiling."""
    from src.atlas_api.sources import fontem_stats  # pylint: disable=import-outside-toplevel
    cur = _cursor([], cols=("nuts_level",))
    src, patched, _ = _source_with_cursor(cur)
    with patched:
        src.fetch_year_availability("migr_asydcfsta")
    assert f"LIMIT {fontem_stats.AVAILABILITY_MAX_ROWS}" in cur.execute.call_args[0][0]
    cur = _cursor([], cols=("dimensions",))
    src, patched, _ = _source_with_cursor(cur)
    with patched:
        src.fetch_slice_stats("migr_imm1ctz")
    assert list(cur.execute.call_args[0][1]) == [
        "migr_imm1ctz", fontem_stats.SLICE_STATS_DEFAULT_LIMIT]


def test_points_take_a_set_of_values_per_dimension():
    """A wealth profile reads several groups of several series at once; each
    dimension is matched against its own list, keys passed as parameters."""
    import datetime  # pylint: disable=import-outside-toplevel
    day = datetime.date(2024, 1, 1)
    cur = _cursor([("FR", day, {"series": "shweal"}, 0.28)])
    src, patched, _ = _source_with_cursor(cur)
    with patched, patch.dict("os.environ", {"ATLAS_CACHE_SECONDS": "0"}):
        rows = src.fetch_points("wid_hweal_dist", geo=("FR",), since=2015,
                                dims={"series": ("shweal",), "percentile": ("p99p100", "p0p50")})
    assert rows == [{"geo": "FR", "time": day, "dimensions": {"series": "shweal"}, "value": 0.28}]
    sql, params = cur.execute.call_args[0]
    assert sql.count("dimensions ->> %s = ANY(%s)") == 2
    assert params == ["wid_hweal_dist", ["FR"], 2015, "percentile", ["p99p100", "p0p50"],
                      "series", ["shweal"], 20_000]


def test_reads_run_without_jit_and_with_a_statement_timeout():
    """JIT compiled a never-run fallback scan for a second on every
    catalogue read (1186 ms against 1.7 ms without, shared, 2026-11-21)."""
    src = FontemStatsSource(DSN)
    with patch("src.atlas_api.sources.fontem_stats.ConnectionPool") as pool:
        pool.return_value.connection.return_value.__enter__.return_value = MagicMock()
        with src._read():
            pass
    options = pool.call_args.kwargs["kwargs"]["options"]
    assert "-c jit=off" in options
    assert "-c statement_timeout=30000" in options
