"""The thin search table against a real Postgres with pgvector.

Runs only with SEARCH_PG_TEST_DSN pointing at a disposable database (it
drops and recreates the ``search`` schema), e.g.:

    docker run -d -p 55432:5432 -e POSTGRES_PASSWORD=t -e POSTGRES_DB=t \\
        contribute.void42.internal/fontem/postgres-fontem:16.15-pgv0.8.1-r1
    SEARCH_PG_TEST_DSN=postgresql://postgres:t@localhost:55432/t pytest tests/test_search_lex_pg.py

Covers what the unit tests cannot: the migration (deployment/sql/
search_lex.sql) and its trigger, the rank job's backfill, indexes and apply
SQL, and the router's ranked queries — run, not just built.
"""
# pylint: disable=redefined-outer-name,protected-access,line-too-long,too-many-arguments,too-many-positional-arguments
from __future__ import annotations

import json
import os
import textwrap
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from src.api import search_lex
from src.api.routers import search as search_router
from src.etl import country_contracts
from src.etl import search_figures
from src.etl import search_rank as sr

DSN = os.environ.get("SEARCH_PG_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="SEARCH_PG_TEST_DSN not set")

MIGRATION = Path(__file__).resolve().parents[1] / "deployment" / "sql" / "search_lex.sql"

# The big table as the embedding sink and the search-migrate hook leave it
# (fontem-embedding-sink migrations 001-003 + name_lex_i18n + parts), with
# three-dimensional vectors so the tests can write them by hand.
_SINK_DDL = """
DROP SCHEMA IF EXISTS search CASCADE;
CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA search;
CREATE TABLE search.entity_embeddings (
  entity_type text NOT NULL, entity_id text NOT NULL, encoder_id text NOT NULL,
  embed_text text NOT NULL, embedding vector(3) NOT NULL, name_lex tsvector NOT NULL,
  name_lex_i18n tsvector, country text, event_date date, nuts text, sector text,
  meta jsonb, parts jsonb, last_seq bigint NOT NULL DEFAULT 0,
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (entity_type, entity_id)
);
"""

ENC = "test@1"


def _put(conn, etype, eid, name, country="DEU", vec=(1, 0, 0), meta=None, i18n=None, nuts=None):
    conn.execute(
        """INSERT INTO search.entity_embeddings
             (entity_type, entity_id, encoder_id, embed_text, embedding, name_lex,
              name_lex_i18n, country, nuts, meta)
           VALUES (%s, %s, %s, %s, %s::vector, to_tsvector('simple', %s),
                   to_tsvector('simple', %s), %s, %s, %s)
           ON CONFLICT (entity_type, entity_id) DO UPDATE SET
             embed_text = EXCLUDED.embed_text, name_lex = EXCLUDED.name_lex,
             country = EXCLUDED.country, nuts = EXCLUDED.nuts, meta = EXCLUDED.meta""",
        (etype, eid, ENC, f"{name} — {country}", "[" + ",".join(map(str, vec)) + "]",
         name, i18n, country, nuts, json.dumps(meta) if meta else None),
    )


def _migrate(conn):
    conn.execute(MIGRATION.read_text())


@pytest.fixture
def db():
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(_SINK_DDL)
    search_lex.reset_ready_cache()
    yield DSN
    search_lex.reset_ready_cache()


def _lex(conn, etype, eid):
    return conn.execute(
        "SELECT name_lex::text, country, value_eur, importance FROM search.entity_lex "
        "WHERE entity_type = %s AND entity_id = %s", (etype, eid)).fetchone()


def test_migration_is_idempotent_and_waits_for_the_sink(db):
    with psycopg.connect(db, autocommit=True) as conn:
        conn.execute("DROP SCHEMA search CASCADE")
        _migrate(conn)  # no big table yet: nothing created, no error
        assert conn.execute("SELECT to_regclass('search.entity_lex')").fetchone()[0] is None
        conn.execute(_SINK_DDL)
        _migrate(conn)
        _migrate(conn)
        n = conn.execute("SELECT count(*) FROM pg_trigger WHERE tgname = 'entity_lex_sync'").fetchone()[0]
        assert n == 1
        # room on every page for in-place (HOT) rank updates
        opts = conn.execute("SELECT reloptions FROM pg_class WHERE oid = 'search.entity_lex'::regclass").fetchone()[0]
        assert "fillfactor=70" in opts


def test_trigger_follows_every_write_path(db):
    with psycopg.connect(db, autocommit=True) as conn:
        _migrate(conn)
        _put(conn, "company", "c1", "Deutsche Bank AG")
        assert "deutsche" in _lex(conn, "company", "c1")[0]
        # the sink's upsert
        _put(conn, "company", "c1", "Deutsche Bank AG Frankfurt", country="DEU")
        assert "frankfurt" in _lex(conn, "company", "c1")[0]
        # the i18n update
        conn.execute("UPDATE search.entity_embeddings SET name_lex_i18n = to_tsvector('simple', 'banca')"
                     " WHERE entity_id = 'c1'")
        assert conn.execute("SELECT name_lex_i18n::text FROM search.entity_lex WHERE entity_id = 'c1'"
                            ).fetchone()[0] == "'banca':1"
        # the metadata touch — a contract's value lands in value_eur
        _put(conn, "contract", "k1", "Banking services", meta={"value_eur": 2_500_000})
        conn.execute("UPDATE search.entity_embeddings SET meta = '{\"value_eur\": 9000000}'::jsonb"
                     " WHERE entity_id = 'k1'")
        assert _lex(conn, "contract", "k1")[2] == 9_000_000
        # and deletes
        conn.execute("DELETE FROM search.entity_embeddings WHERE entity_id = 'c1'")
        assert _lex(conn, "company", "c1") is None


def test_backfill_copies_what_predates_the_trigger_then_marks_ready(db):
    with psycopg.connect(db, autocommit=True) as conn:
        for i in range(250):
            _put(conn, "company", f"old{i:03d}", f"Old Group {i}")
        _migrate(conn)
        _put(conn, "company", "new1", "New Group")  # via the trigger
        conn.execute("UPDATE search.entity_lex SET importance = 7 WHERE entity_id = 'new1'")
    assert search_lex.ready(db) is False
    # small chunks: several resumable transactions
    assert sr.backfill(db, chunk_blocks=2, max_minutes=5) is True
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM search.entity_lex").fetchone()[0] == 251
        # the trigger's row was not overwritten
        assert _lex(conn, "company", "new1")[3] == 7
        valid = conn.execute(
            "SELECT count(*) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid"
            " WHERE c.relname IN ('entity_lex_name', 'entity_lex_name_i18n') AND i.indisvalid"
        ).fetchone()[0]
        assert valid == 2
    search_lex.reset_ready_cache()
    # Complete, but not ranked yet: still the old query.
    assert search_lex.ready(db) is False
    with psycopg.connect(db, autocommit=True) as conn:
        sr._set_state(conn, "ranks", {"computed_at": sr._now_iso()})
    search_lex.reset_ready_cache()
    assert search_lex.ready(db) is True
    # A second run is a no-op.
    assert sr.backfill(db, chunk_blocks=2, max_minutes=5) is True


def test_prewarm_reads_the_table_and_its_indexes(db):
    with psycopg.connect(db, autocommit=True) as conn:
        for i in range(50):
            _put(conn, "company", f"c{i:03d}", f"Company {i}")
        _migrate(conn)
    sr.backfill(db, chunk_blocks=10, max_minutes=5)
    assert sr.prewarm(db) > 0


def test_backfill_stops_on_its_budget_and_resumes(db):
    with psycopg.connect(db, autocommit=True) as conn:
        for i in range(200):
            _put(conn, "company", f"c{i:03d}", f"Company {i}")
        _migrate(conn)
    assert sr.backfill(db, chunk_blocks=1, max_minutes=0) is False
    assert sr.backfill(db, chunk_blocks=1, max_minutes=5) is True
    with psycopg.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM search.entity_lex").fetchone()[0] == 200


class _FakeSession:
    def __init__(self, pages):
        self._pages = pages

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def run(self, query, after, page):
        label = query.split("(n:")[1].split(")")[0]
        system = None
        if "n.system = '" in query:
            system = query.split("n.system = '")[1].split("'")[0]
        rows = [r for r in self._pages.get((label, system), []) if r["id"] > after]
        return rows[:page]


class _FakeDriver:
    def __init__(self, pages):
        self._pages = pages

    def session(self, **_):
        return _FakeSession(self._pages)


def _rec(eid, counts=None, same_as=(), cx=0, nuts=None, linked=()):
    counts = counts or {}
    rec = {f"c{i}": counts.get(t, 0) for i, t in enumerate(sr.RANK_TYPES)}
    rec.update(id=eid, same_as=list(same_as), cx=cx, nuts=nuts, linked=list(linked))
    return rec


def _rank_with(db, pages):
    """The ranks step with the graph replaced by ``pages``."""
    with psycopg.connect(db) as conn:
        sr._stage(conn, _FakeDriver(pages), page=2)
        sr._apply(conn)
        conn.commit()


@pytest.fixture
def ranked_db(db):
    """A small world: three banks (one recorded twice), a contract, noise."""
    with psycopg.connect(db, autocommit=True) as conn:
        _migrate(conn)
        _put(conn, "company", "dz", "DZ Bank AG", vec=(0, 1, 0))
        _put(conn, "company", "erste1", "Erste Group Bank AG", country="AUT", vec=(0, 1, 0))
        _put(conn, "company", "erste2", "ERSTE GROUP BANK AG", country="AUT", vec=(0, 1, 0))
        _put(conn, "company", "tiny", "Bank Tiny Ltd", vec=(0, 1, 0))
        _put(conn, "authority", "nbp", "Narodowy Bank Polski", country="POL", vec=(0, 1, 0))
        _put(conn, "contract", "k1", "Bank services",
             meta={"value_eur": 50_000_000, "authority_id": "a1"}, vec=(0, 1, 0))
        # The same tender published again by the same buyer: one result.
        _put(conn, "contract", "k1b", "Bank services",
             meta={"value_eur": 50_000_000, "authority_id": "a1"}, vec=(0, 1, 0))
        _put(conn, "company", "noise", "Energoice", vec=(1, 0, 0))
    sr.backfill(db, chunk_blocks=100, max_minutes=5)
    pages = {
        ("Company", None): [
            _rec("dz", {"LISTED_AS": 47_000}),
            _rec("erste1", {"LISTED_AS": 926, "SUBSIDIARY_OF": 136, "HAS_WIKI": 1},
                 same_as=["company:erste2"]),
            _rec("erste2", {"REPORTED": 4}, same_as=["company:erste1"]),
            _rec("tiny"),
        ],
        ("Authority", None): [_rec("nbp", {"AWARDED": 858, "HAS_WIKI": 1})],
    }
    _rank_with(db, pages)
    return db


def test_ranks_breadth_clusters_and_contract_values(ranked_db):
    with psycopg.connect(ranked_db) as conn:
        imp = dict(conn.execute(
            "SELECT entity_id, importance FROM search.entity_lex").fetchall())
        cluster = dict(conn.execute(
            "SELECT entity_id, cluster_id FROM search.entity_lex WHERE cluster_id IS NOT NULL").fetchall())
    assert imp["erste1"] > imp["dz"] > imp["tiny"] == 0
    # Both Erste records carry the cluster's importance, counts summed.
    assert imp["erste1"] == imp["erste2"]
    assert cluster == {"erste1": "company:erste1", "erste2": "company:erste1"}
    assert imp["k1"] == pytest.approx(3.93, abs=0.01)  # ln(1 + 50 [€M])


def test_ranks_reset_what_lost_its_links(ranked_db):
    _rank_with(ranked_db, {("Company", None): [_rec("dz", {"LISTED_AS": 3})]})
    with psycopg.connect(ranked_db) as conn:
        imp = dict(conn.execute("SELECT entity_id, importance FROM search.entity_lex").fetchall())
        clusters = conn.execute(
            "SELECT count(*) FROM search.entity_lex WHERE cluster_id IS NOT NULL").fetchone()[0]
    assert imp["erste1"] == imp["nbp"] == 0
    assert clusters == 0
    assert imp["k1"] > 0  # contracts are ranked by value, not reset


def test_ranks_survive_the_sink_writing_the_same_rows(ranked_db, caplog):
    """The two deadlocks of 2026-12-12: the sink holds a late row and asks for
    an early one while the ranks hold the early one and ask for the late one."""
    pages = {("Company", None): [_rec("dz", {"LISTED_AS": 3}), _rec("tiny", {"LISTED_AS": 5})]}
    result = {}

    def rank():
        try:
            with psycopg.connect(ranked_db) as conn:
                # Rows in key order, so the one the sink holds comes last.
                for join in ("seqscan", "hashjoin", "mergejoin"):
                    conn.execute(f"SET enable_{join} = off")
                sr._stage(conn, _FakeDriver(pages), page=2)
                result["changed"] = sr._apply(conn)
        except psycopg.Error as exc:
            result["error"] = exc

    write = "UPDATE search.entity_embeddings SET sector = 's' WHERE entity_type = 'company' AND entity_id = %s"
    with psycopg.connect(ranked_db) as sink:
        sink.execute("SET deadlock_timeout = '30s'")  # so the ranks are the ones killed
        sink.execute(write, ("tiny",))
        worker = threading.Thread(target=rank)
        worker.start()
        with psycopg.connect(ranked_db, autocommit=True) as watch:
            for _ in range(200):
                if watch.execute("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
                                 " AND query LIKE '%rank_change c%'").fetchone()[0]:
                    break
                time.sleep(0.02)
            else:
                pytest.fail("the ranks never waited for the sink")
        sink.execute(write, ("dz",))
        sink.commit()
    worker.join(30)
    assert "error" not in result and result["changed"] > 0
    assert "deadlocked with another writer" in caplog.text
    with psycopg.connect(ranked_db) as conn:
        rows = dict(conn.execute("SELECT entity_id, (importance, sector)::text FROM search.entity_lex"
                                 " WHERE entity_id IN ('dz', 'tiny')").fetchall())
    assert rows == {"dz": "(1.3862944,s)", "tiny": "(1.7917595,s)"}


class _FigureGraph:
    """The graph as the figures step reads it: each record's contracts as
    (key, value), every contract canonical and trusted. Answers the
    page-of-records query and the cluster recount, each counting a
    contract once however many of the records it reaches."""

    def __init__(self, contracts):
        self.contracts = contracts  # {(label, id): [(key, value), ...]}

    def session(self, **_):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    @staticmethod
    def _count(found):
        unique = dict(found)
        return {"contracts": len(unique), "value_eur": float(sum(unique.values()))}

    def run(self, query, after=None, page=None, clusters=None):
        label = query.split("(n:")[1].split(")")[0].split(" ")[0]
        if clusters is not None:
            return [{"k": cl["k"], **self._count(
                [c for i in cl["ids"] for c in self.contracts.get((label, i), [])])}
                for cl in clusters]
        ids = sorted(i for (lab, i) in self.contracts if lab == label and i > after)[:page]
        return [{"id": i, **self._count(self.contracts[(label, i)])} for i in ids]


def _figures_with(db, contracts):
    """The figures step with the graph replaced by ``contracts``."""
    with psycopg.connect(db) as conn:
        return search_figures.count_figures(conn, _FigureGraph(contracts), page=2)


def _figures(db):
    with psycopg.connect(db) as conn:
        return {(t, i): (n, v) for t, i, n, v in conn.execute(
            "SELECT entity_type, entity_id, contracts, value_eur FROM search.entity_figures")}


def test_figures_are_the_clusters_and_only_changes_are_written(ranked_db):
    graph = {
        ("Company", "dz"): [("d1", 1_000_000.004), ("d2", 0.0), ("d3", 0.0)],
        # Erste is recorded twice (one cluster), and one contract names
        # both records: the card counts it once, as Erste's page does.
        ("Company", "erste1"): [("e1", 1e6), ("e2", 1.5e6), ("shared", 5e5)],
        ("Company", "erste2"): [("shared", 5e5), ("e3", 1e6)],
        ("Company", "tiny"): [],
        ("Authority", "nbp"): [("n1", 7.2e8)],
    }
    state = _figures_with(ranked_db, graph)
    assert _figures(ranked_db) == {
        ("company", "dz"): (3, 1_000_000.0),  # to the cent
        ("company", "erste1"): (4, 4e6),
        ("company", "erste2"): (4, 4e6),
        ("authority", "nbp"): (1, 7.2e8),
    }
    # A company with no contracts has no row at all; only Erste was recounted.
    assert state["entities"] == 4 and state["rows_changed"] == 4
    assert state["clusters_recounted"] == 1
    with psycopg.connect(ranked_db) as conn:
        assert conn.execute("SELECT to_regclass('search.figure_stage')").fetchone()[0] is None
        recorded = conn.execute(
            "SELECT value FROM search.lex_state WHERE key = 'figures'").fetchone()[0]
    assert recorded["entities"] == 4

    # Run again: nothing moved, nothing written.
    assert _figures_with(ranked_db, graph)["rows_changed"] == 0

    # DZ lost its contracts and NBP awarded one more: one row goes, one changes.
    graph[("Company", "dz")] = []
    graph[("Authority", "nbp")].append(("n2", 1e7))
    assert _figures_with(ranked_db, graph)["rows_changed"] == 2
    got = _figures(ranked_db)
    assert ("company", "dz") not in got and got[("authority", "nbp")] == (2, 7.3e8)


def test_a_cluster_member_without_contracts_shows_the_cluster(ranked_db):
    # Only one Erste record has contracts; the other's page totals them too.
    state = _figures_with(ranked_db, {("Company", "erste1"): [("e1", 2.5e6)]})
    got = _figures(ranked_db)
    assert got[("company", "erste2")] == got[("company", "erste1")] == (1, 2.5e6)
    assert state["clusters_recounted"] == 0


def test_the_migration_makes_the_figures_table(db):
    with psycopg.connect(db, autocommit=True) as conn:
        _migrate(conn)
        assert conn.execute("SELECT to_regclass('search.entity_figures')").fetchone()[0]


def _params(q, **kw):
    base = {"q": q, "country": None, "types": None, "date_from": None, "date_to": None,
            "nuts": None, "nuts_country_iso3": None, "sector": None,
            "limit_plus_one": 21, "cand": 100, "qvec": "[0,1,0]", "enc": ENC,
            **search_lex.ranking_params(kw.pop("near", None))}
    base.update(kw)
    return base


def _search(dsn, sql, **kw):
    with psycopg.connect(dsn) as conn:
        return [(r[0], r[1]) for r in conn.execute(sql, _params(**kw)).fetchall()]


def test_ranked_search_puts_the_connected_first_and_shows_a_cluster_once(ranked_db):
    got = _search(ranked_db, search_lex.SQL_LEXICAL_ONLY, q="bank")
    ids = [i for _, i in got]
    assert ids[0] == "erste1"          # broadest, as a cluster
    assert "erste2" not in ids         # the cluster's other record
    assert ids.index("dz") < ids.index("tiny")
    assert ids.index("nbp") < ids.index("tiny")
    assert ("k1" in ids) != ("k1b" in ids)


def test_hybrid_keeps_unconnected_semantic_neighbours_down(ranked_db):
    got = _search(ranked_db, search_lex.SQL_HYBRID, q="bank", qvec="[1,0,0]")
    ids = [i for _, i in got]
    # "Energoice" is the nearest vector but matches no name and links to
    # nothing: it stays below every connected bank.
    assert ids.index("noise") > ids.index("dz")
    assert ids[0] == "erste1"


def test_filters_and_counts(ranked_db):
    got = _search(ranked_db, search_lex.SQL_LEXICAL_ONLY, q="bank", country="AUT")
    assert [i for _, i in got] == ["erste1"]
    got = _search(ranked_db, search_lex.SQL_LEXICAL_ONLY, q="bank", types=["authority"])
    assert [i for _, i in got] == ["nbp"]
    with psycopg.connect(ranked_db) as conn:
        counts = dict(conn.execute(search_lex.SQL_COUNTS, _params("bank", types=["authority"])).fetchall())
    # every type, the type filter ignored, the Erste cluster once
    assert counts == {"company": 3, "authority": 1, "contract": 1}


def test_paging_past_the_first_page(ranked_db):
    first = _search(ranked_db, search_lex.SQL_LEXICAL_ONLY, q="bank", limit_plus_one=2)
    everything = _search(ranked_db, search_lex.SQL_LEXICAL_ONLY, q="bank", limit_plus_one=50)
    assert first == everything[:2]


def test_the_endpoint_end_to_end(ranked_db, monkeypatch):
    from tests.dishka_fixtures import cleanup_dishka, make_test_client  # pylint: disable=import-outside-toplevel
    with psycopg.connect(ranked_db, autocommit=True) as conn:
        sr._set_state(conn, "ranks", {"computed_at": sr._now_iso()})
    _figures_with(ranked_db, {("Company", "erste1"): [("e1", 1e6), ("shared", 5e5)],
                              ("Company", "erste2"): [("shared", 5e5), ("e2", 1.5e6)]})
    monkeypatch.setenv("SEARCH_DATABASE_URL", ranked_db)
    client = make_test_client()
    try:
        health = client.get("/search/health").json()
        assert health["lex_ready"] is True and health["ranks_age_hours"] < 0.1
        body = client.get("/search/results?q=bank").json()
        assert body["ranked"] is True
        assert body["results"][0]["id"] == "erste1"
        assert body["results"][0]["figures"] == {"contracts": 3, "value_eur": 3e6}
        assert body["counts"]["company"] == 3
    finally:
        cleanup_dishka()


# ── The reader's region, exact names, the new kinds ───────────────────────


@pytest.fixture
def regional_db(db):
    """Hospitals in Lisbon (one coded in NUTS 2021), Porto, Madrid; an exact
    petition name among connected companies that contain its words."""
    with psycopg.connect(db, autocommit=True) as conn:
        _migrate(conn)
        _put(conn, "authority", "lis", "Hospital de Santa Maria", country="PRT", nuts="PT1A0", vec=(0, 1, 0))
        _put(conn, "authority", "lis21", "Hospital de Sao Jose", country="PRT", nuts="PT170", vec=(0, 1, 0))
        _put(conn, "authority", "opo", "Hospital de Sao Joao", country="PRT", nuts="PT11A", vec=(0, 1, 0))
        _put(conn, "authority", "mad", "Hospital Universitario La Paz", country="ESP", nuts="ES300", vec=(0, 1, 0))
        _put(conn, "petition", "fur", "Fur Free Europe", country="BEL", vec=(0, 0, 1))
        _put(conn, "company", "eurofur", "Europe Fur Free Trading Europe Group", vec=(0, 0, 1))
        _put(conn, "company", "acme", "Acme Lisboa", country="PRT", vec=(1, 0, 0))
    sr.backfill(db, chunk_blocks=100, max_minutes=5)
    # Moderately connected, as a regional hospital or a trading company is
    # (importance about 3): enough to lead when nobody is near or exact.
    _rank_with(db, {
        ("Authority", None): [_rec("mad", {"AWARDED": 30})],
        ("Company", None): [_rec("acme", nuts="PT1A0"), _rec("eurofur", {"AWARDED_TO": 20})],
    })
    return db


def test_results_near_the_reader_rise_in_any_nuts_version(regional_db):
    plain = [i for _, i in _search(regional_db, search_lex.SQL_LEXICAL_ONLY, q="hospital")]
    assert plain[0] == "mad"  # the connected one, wherever the reader is
    near = [i for _, i in _search(regional_db, search_lex.SQL_LEXICAL_ONLY, q="hospital",
                                  near="PT1A0")]
    # Lisbon, in its 2024 and its 2021 codes, before the connected hospital
    # in Madrid; Porto shares only mainland Portugal (NUTS 1) with Lisbon.
    assert set(near[:2]) == {"lis", "lis21"}
    # Nothing is filtered out by the region.
    assert set(near) == set(plain)


def test_an_exact_name_beats_connected_names_that_contain_its_words(regional_db):
    got = [i for _, i in _search(regional_db, search_lex.SQL_HYBRID, q="fur free europe",
                                 qvec="[0,0,1]")]
    assert got[0] == "fur"


def test_the_rank_job_gives_companies_their_region_and_the_sink_keeps_it(regional_db):
    with psycopg.connect(regional_db, autocommit=True) as conn:
        assert _region(conn, "company", "acme") == "PT1A0"
        # The sink rewrites the company with no region of its own.
        _put(conn, "company", "acme", "Acme Lisboa SA", country="PRT", vec=(1, 0, 0))
        assert _region(conn, "company", "acme") == "PT1A0"


def _region(conn, etype, eid):
    return conn.execute("SELECT nuts FROM search.entity_lex WHERE entity_type = %s"
                        " AND entity_id = %s", (etype, eid)).fetchone()[0]


def test_a_wikidata_item_is_one_result_with_its_entity_and_ranks_with_it(db):
    with psycopg.connect(db, autocommit=True) as conn:
        _migrate(conn)
        _put(conn, "company", "db", "DB Fernverkehr AG", vec=(0, 1, 0))
        _put(conn, "wikidata", "Q9322", "Deutsche Bahn", vec=(0, 1, 0))
        _put(conn, "petition", "big", "Save the trains", vec=(0, 1, 0))
        _put(conn, "petition", "small", "Save the trains now", vec=(0, 1, 0))
    sr.backfill(db, chunk_blocks=100, max_minutes=5)
    _rank_with(db, {
        ("Company", None): [_rec("db", {"AWARDED_TO": 500, "HAS_WIKI": 1})],
        ("WikidataItem", None): [_rec("Q9322", {"HAS_WIKI": 1}, linked=["company:db"])],
        ("Petition", None): [_rec("big", cx=100), _rec("small", cx=0)],
    })
    with psycopg.connect(db) as conn:
        rows = dict((i, (c, imp)) for i, c, imp in conn.execute(
            "SELECT entity_id, cluster_id, importance FROM search.entity_lex").fetchall())
    assert rows["Q9322"][0] == rows["db"][0] == "company:db"
    assert rows["Q9322"][1] == rows["db"][1] > 0
    # Searching the Wikidata name finds the company's cluster, once.
    got = _search(db, search_lex.SQL_LEXICAL_ONLY, q="deutsche bahn")
    assert [i for _, i in got] == ["Q9322"]
    # A million supporters outrank a petition nobody signed.
    got = [i for _, i in _search(db, search_lex.SQL_LEXICAL_ONLY, q="save the trains")]
    assert got.index("big") < got.index("small")


def test_a_public_body_under_two_labels_is_one_result_shown_as_the_authority(db):
    """The Recovery Fund lists a region as a :Company recipient; TED holds
    it as an :Authority; the consolidator asserts them SAME_AS
    (fontem/gitops#765). One result, and it is the authority even when the
    company record scores higher."""
    with psycopg.connect(db, autocommit=True) as conn:
        _migrate(conn)
        _put(conn, "company", "reg-c", "Region Auvergne-Rhone-Alpes", country="FRA",
             vec=(0, 1, 0))
        _put(conn, "authority", "reg-a", "Region Auvergne-Rhone-Alpes (Conseil)",
             country="FRA", vec=(0, 1, 0))
        _put(conn, "company", "solo", "Rhone Logistics", country="FRA", vec=(0, 1, 0))
    sr.backfill(db, chunk_blocks=100, max_minutes=5)
    _rank_with(db, {
        ("Company", None): [
            _rec("reg-c", {"FILED_BY": 1, "AWARDED_TO": 40}, same_as=["authority:reg-a"]),
            _rec("solo", {"AWARDED_TO": 1}),
        ],
        ("Authority", None): [_rec("reg-a", {"AWARDED": 900}, same_as=["company:reg-c"])],
    })
    got = [i for _, i in _search(db, search_lex.SQL_LEXICAL_ONLY, q="auvergne rhone alpes")]
    assert "reg-a" in got and "reg-c" not in got
    # A cluster without an authority is unchanged: its best record.
    got = [i for _, i in _search(db, search_lex.SQL_LEXICAL_ONLY, q="rhone")]
    assert "solo" in got and got.index("reg-a") < got.index("solo")


# ── A vector index per type ──────────────────────────────────────────


def _typed_db(db, counts):
    with psycopg.connect(db, autocommit=True) as conn:
        for etype, n in counts.items():
            for i in range(n):
                _put(conn, etype, f"{etype}{i}", f"{etype} {i}", vec=(1, i % 7, i % 3))
        _migrate(conn)
    sr.backfill(db, chunk_blocks=50, max_minutes=5)


def _search_indexes(conn):
    return {r[0]: r[1] for r in conn.execute(
        "SELECT c.relname, i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        "JOIN pg_namespace s ON s.oid = c.relnamespace WHERE s.nspname = 'search'")}


def test_small_types_get_a_vector_index_the_one_type_search_takes(db):
    _typed_db(db, {"company": 400, "legislation": 30, "sanction": 5})
    state = sr.ensure_type_indexes(db)
    assert state["types"] == ["legislation", "sanction"] and not state["waiting"]
    assert [b["type"] for b in state["built"]] == ["legislation", "sanction"]
    with psycopg.connect(db) as conn:
        names = _search_indexes(conn)
        assert names["entity_embeddings_hnsw_legislation"]
        assert names["entity_embeddings_hnsw_sanction"]
        assert "entity_embeddings_hnsw_company" not in names
        # The router's query, unchanged, filtered to one type: with sorting
        # off the only ordered path is an HNSW scan, and the planner proves
        # `entity_type = ANY('{legislation}')` implies the type's index.
        conn.execute("SET enable_sort = off")
        plan = "\n".join(r[0] for r in conn.execute(
            "EXPLAIN " + search_lex.SQL_HYBRID, _params("legislation", types=["legislation"])))
        assert "entity_embeddings_hnsw_legislation" in plan
        got = conn.execute(search_lex.SQL_HYBRID,
                           _params("legislation", types=["legislation"])).fetchall()
        assert got and {r[0] for r in got} == {"legislation"}
        recorded = sr._get_state(conn, "type_indexes")  # pylint: disable=protected-access
        assert recorded["types"] == ["legislation", "sanction"]
    # Nothing left to build.
    assert not sr.ensure_type_indexes(db)["built"]


def test_each_run_tells_the_planner_how_big_each_type_is(db):
    _typed_db(db, {"company": 300, "legislation": 40})
    with psycopg.connect(db, autocommit=True) as conn:
        conn.execute("ANALYZE search.entity_embeddings")
        # A bulk load the statistics have not seen (autovacuum waits for 10%).
        for i in range(40, 140):
            _put(conn, "legislation", f"legislation{i}", f"act {i}")
    sr.ensure_type_indexes(db)
    with psycopg.connect(db) as conn:
        for table in ("entity_embeddings", "entity_lex"):
            vals, freqs = conn.execute(
                "SELECT most_common_vals::text::text[], most_common_freqs FROM pg_stats "
                "WHERE schemaname = 'search' AND tablename = %s AND attname = 'entity_type'",
                (table,)).fetchone()
            share = dict(zip(vals, freqs))["legislation"]
            assert abs(share - 140 / 440) < 0.01, (table, share)


def test_a_build_past_the_budget_waits_and_an_invalid_index_is_built_again(db):
    _typed_db(db, {"company": 200, "legislation": 10, "sanction": 5})
    state = sr.ensure_type_indexes(db, budget_min=-1)
    assert not state["built"] and state["waiting"] == ["legislation", "sanction"]
    assert [b["type"] for b in sr.ensure_type_indexes(db)["built"]] == ["legislation", "sanction"]
    # What a build killed halfway leaves behind.
    with psycopg.connect(db, autocommit=True) as conn:
        conn.execute("UPDATE pg_index SET indisvalid = false "
                     "WHERE indexrelid = 'search.entity_embeddings_hnsw_sanction'::regclass")
    assert [b["type"] for b in sr.ensure_type_indexes(db)["built"]] == ["sanction"]
    with psycopg.connect(db) as conn:
        assert _search_indexes(conn)["entity_embeddings_hnsw_sanction"] is True


_HOOK = Path(__file__).resolve().parents[1] / "deployment" / "templates" / "search-migrate-job.yaml"


def _allow_vectorless(conn):
    """The search-migrate hook's DROP NOT NULLs, run as the hook writes them."""
    statements = [line.strip() for line in _HOOK.read_text(encoding="utf-8").splitlines()
                  if "ALTER COLUMN" in line and "DROP NOT NULL" in line]
    assert len(statements) == 2
    for stmt in statements:
        conn.execute(stmt)


def test_a_register_contract_without_a_vector_is_found_by_its_words(db):
    """Portugal's BASE contracts carry no vector (fontem-embedding-sink
    words_only). The lexical branch finds them; the vector branch, which
    filters on the query's encoder, never returns them; the big-table query
    the router falls back to takes them; a vector index still builds."""
    with psycopg.connect(db, autocommit=True) as conn:
        _migrate(conn)
        _allow_vectorless(conn)
        _allow_vectorless(conn)  # a no-op once done
        _put(conn, "contract", "ted-1", "Construção de escola", country="PRT", vec=(0, 1, 0))
        conn.execute(
            "INSERT INTO search.entity_embeddings (entity_type, entity_id, encoder_id, "
            "embed_text, embedding, name_lex, country, meta) VALUES ('contract', 'base-pt:1', "
            "NULL, 'Construção de pavilhão — PRT', NULL, "
            "to_tsvector('simple', 'Construção de pavilhão — PRT'), 'PRT', %s)",
            (json.dumps({"value_eur": 73000}),))
        conn.execute("CREATE INDEX ON search.entity_embeddings USING hnsw "
                     "(embedding vector_cosine_ops) WHERE entity_type = 'contract'")
    sr.backfill(db, chunk_blocks=100, max_minutes=5)
    assert _search(db, search_lex.SQL_LEXICAL_ONLY, q="pavilhão") == [("contract", "base-pt:1")]
    assert _search(db, search_lex.SQL_HYBRID, q="pavilhão")[0] == ("contract", "base-pt:1")
    # The big-table query (before the thin table is ready) fuses unweighted:
    # the word match and the nearest vector tie, and both are shown.
    assert ("contract", "base-pt:1") in _search(db, search_router._SQL_HYBRID, q="pavilhão")
    with psycopg.connect(db) as conn:
        row = conn.execute(search_lex.SQL_HYBRID, _params("pavilhão")).fetchone()
    assert (row[1], row[8] is not None, row[9]) == ("base-pt:1", True, None)  # lex, no vec
    # A query no name matches reaches only the vector branch: the row with
    # a vector, never the one without.
    assert _search(db, search_lex.SQL_HYBRID, q="zzzz", qvec="[0,1,0]") == [("contract", "ted-1")]
    both = _search(db, search_lex.SQL_HYBRID, q="construção")
    assert sorted(i for _, i in both) == ["base-pt:1", "ted-1"]


# ── Locks an autovacuum would lose to ────────────────────────────────────
#
# Postgres cancels an autovacuum as soon as another session waits for a lock
# that conflicts with it. The schema steps below run on every release (the
# hook, search_lex.sql) and every night (the rank job); vacuuming the big
# table takes hours. On fontem-shared, 2026-12-05/06, every autovacuum of
# search.entity_embeddings was cancelled by them, 1.72M dead rows stayed,
# and cold searches ran into the 5 s timeout (staging attests failed on
# SEARCH-NEAR-02). A run with nothing to do must ask for no such lock.

def _hook_sql(lock_timeout: str | None = None) -> str:
    """The SQL the search-migrate hook pipes to psql, as the hook holds it."""
    lines = _HOOK.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if "<<'SQL'" in line) + 1
    end = next(i for i in range(start, len(lines)) if lines[i].strip() == "SQL")
    text = textwrap.dedent("\n".join(lines[start:end]))
    return _with_lock_timeout(text, "30s", lock_timeout)


def _with_lock_timeout(text: str, written: str, wanted: str | None) -> str:
    stmt = f"SET lock_timeout = '{written}';"
    assert stmt in text
    return text if wanted is None else text.replace(stmt, f"SET lock_timeout = '{wanted}';")


@contextmanager
def _vacuum_running_on(dsn, *tables):
    """Hold the lock an autovacuum holds on the table it is vacuuming."""
    with psycopg.connect(dsn) as conn:
        for table in tables:
            conn.execute(f"LOCK TABLE {table} IN SHARE UPDATE EXCLUSIVE MODE")
        yield
        conn.rollback()


def test_the_hook_makes_what_is_missing_then_never_waits_on_a_vacuum(db):
    with psycopg.connect(db, autocommit=True) as conn:
        # The table as the sink's migration 001 makes it.
        conn.execute("ALTER TABLE search.entity_embeddings DROP COLUMN name_lex_i18n, DROP COLUMN parts")
        conn.execute(_hook_sql())
        cols = dict(conn.execute(
            "SELECT attname, attnotnull FROM pg_attribute WHERE attrelid = "
            "'search.entity_embeddings'::regclass AND attnum > 0 AND NOT attisdropped").fetchall())
        assert "name_lex_i18n" in cols and "parts" in cols
        assert (cols["embedding"], cols["encoder_id"]) == (False, False)
        assert conn.execute("SELECT to_regclass('search.entity_embeddings_lex_i18n')").fetchone()[0]
    # Done once: run again while a vacuum holds the table. Asking for a lock
    # that conflicts with it fails after 1 s here; in production it would
    # cancel the vacuum.
    with _vacuum_running_on(db, "search.entity_embeddings"), \
            psycopg.connect(db, autocommit=True) as conn:
        conn.execute(_hook_sql(lock_timeout="1s"))


def test_the_lex_migration_run_again_never_waits_on_a_vacuum(db):
    with psycopg.connect(db, autocommit=True) as conn:
        _migrate(conn)
    with _vacuum_running_on(db, "search.entity_embeddings", "search.entity_lex"), \
            psycopg.connect(db, autocommit=True) as conn:
        conn.execute(_with_lock_timeout(MIGRATION.read_text(), "60s", "1s"))
        opts = conn.execute("SELECT reloptions FROM pg_class WHERE oid = 'search.entity_lex'::regclass").fetchone()[0]
        assert "fillfactor=70" in opts


def test_the_rank_jobs_statistics_never_wait_on_a_vacuum(db):
    """Skipped, the statistics come from the vacuum when it also analyzes,
    or from the next run."""
    _typed_db(db, {"company": 50})
    with _vacuum_running_on(db, "search.entity_embeddings", "search.entity_lex"):
        state = sr.ensure_type_indexes(make_conninfo(db, options="-c lock_timeout=1000"))
    assert state["types"] == [] and not state["built"]


def test_a_countrys_contracts_are_stored_with_its_largest_buyers(ranked_db, monkeypatch):
    """The profile's own SQL: one row per buyer identity by its figures, a
    supplier's records found by cluster, and a second run replaces the first."""
    asked = {}

    def read(_driver, query, **params):
        if query == country_contracts._BUYERS:
            return [{"id": "nbp"}] if params["code"] == "POL" else []
        if query == country_contracts._YEARS:
            return [{"year": 2024, "published": "ted", "source": None, "no_call": False,
                     "framework": False, "contracts": 858, "eur": 5.0}]
        if query == country_contracts._WINNERS:
            return [{"id": "erste1", "eur": 5.0}]
        if query == country_contracts._RECOUNT:
            asked["clusters"] = params["clusters"]
            return [{"k": c["k"], "contracts": 2, "eur": 5.0} for c in params["clusters"]]
        return [{"id": i, "name": i, "country": "POL"} for i in params["ids"]]

    monkeypatch.setattr(country_contracts, "_read", read)
    with psycopg.connect(ranked_db) as conn:
        conn.execute("INSERT INTO search.entity_figures (entity_type, entity_id, contracts, value_eur)"
                     " VALUES ('authority', 'nbp', 858, 5.0)")
        for _ in range(2):
            state = country_contracts.rebuild(conn, None, codes=("POL", "MLT"))
        stored = conn.execute("SELECT country, profile FROM search.country_contracts").fetchall()
    assert state["contracts"] == {"POL": 858}
    ((country, profile),) = stored
    assert country == "POL"
    assert [(b["id"], b["contracts"]) for b in profile["top_buyers"]] == [("nbp", 858)]
    assert [s["id"] for s in profile["top_suppliers"]] == ["erste1"]
    assert asked["clusters"] == [{"k": "company:erste1", "ids": ["erste1", "erste2"]}]
