"""/search/results on the thin, ranked table, and /search/health.

The SQL runs for real in tests/test_search_lex_pg.py; here, which query the
router picks, what it does with the answers, and the health envelope.
"""
# pylint: disable=redefined-outer-name,unused-argument
from __future__ import annotations

from contextlib import nullcontext

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import psycopg
import pytest

from src.api import search_lex
from tests.dishka_fixtures import cleanup_dishka, make_test_client

ROW_COLS = ["entity_type", "entity_id", "embed_text", "country", "event_date",
            "nuts", "sector", "meta", "lex_rank", "vec_rank", "rrf_score", "importance"]


class _Cursor:
    """Answers each statement by what it is, and records what ran."""

    def __init__(self, script, log):
        self._script = script
        self._log = log
        self._rows = []
        self.description = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def execute(self, sql, params=None):
        self._log.append(sql)
        for marker, (cols, rows) in self._script.items():
            if marker in sql:
                self._rows = rows
                self.description = [MagicMock() for _ in cols]
                for m, c in zip(self.description, cols):
                    m.name = c
                return
        self._rows, self.description = [], None

    def fetchall(self):
        return self._rows


class _Conn:
    read_only = False

    def __init__(self, script, log):
        self._script, self._log = script, log

    def transaction(self):
        return nullcontext()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def cursor(self):
        return _Cursor(self._script, self._log)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("SEARCH_DATABASE_URL", "postgresql://x:x@localhost:5432/x")
    monkeypatch.delenv("LINGUISTICS_URL", raising=False)
    search_lex.reset_ready_cache()
    yield make_test_client()
    search_lex.reset_ready_cache()
    cleanup_dishka()


def _script(monkeypatch, script):
    log: list[str] = []
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: _Conn(script, log))
    return log


def _row(etype, eid, title, score, importance=0.0):
    return (etype, eid, f"{title} — ctx", "DEU", None, None, None, None, 1, None, score, importance)


def test_ranked_path_when_the_thin_table_is_ready(client, monkeypatch):
    monkeypatch.setattr(search_lex, "ready", lambda dsn: True)
    log = _script(monkeypatch, {
        "search.entity_lex l\n  WHERE": (ROW_COLS, [
            _row("company", "c1", "Deutsche Bank AG", 0.07, 10.6),
            _row("company", "c2", "Bank Ltd", 0.02, 0.0),
        ]),
        "GROUP BY l.entity_type": (["entity_type", "n"], [("company", 812), ("authority", 40)]),
    })
    r = client.get("/search/results?q=bank")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ranked"] is True
    assert [x["title"] for x in body["results"]] == ["Deutsche Bank AG", "Bank Ltd"]
    # Facets count every name match, not just the page.
    assert body["counts"] == {"company": 812, "authority": 40}
    ran = "\n".join(log)
    assert "FROM search.entity_lex l" in ran and "one_per_cluster" in ran


def test_a_company_and_a_public_body_carry_their_contract_figures(client, monkeypatch):
    monkeypatch.setattr(search_lex, "ready", lambda dsn: True)
    log = _script(monkeypatch, {
        "search.entity_lex l\n  WHERE": (ROW_COLS, [
            _row("company", "c1", "Siemens AG", 0.07, 10.6),
            _row("authority", "a1", "DB Netz AG", 0.05, 8.0),
            _row("contract", "k1", "Cable link", 0.04, 6.9),
            _row("company", "c2", "Siemens Ltd", 0.02, 0.0),
        ]),
        "FROM search.entity_figures": (["entity_type", "entity_id", "contracts", "value_eur"], [
            ("company", "c1", 34, 12_300_000.0),
            ("authority", "a1", 8350, 7.56e10),
        ]),
    })
    results = client.get("/search/results?q=siemens").json()["results"]
    by_id = {r["id"]: r for r in results}
    assert by_id["c1"]["figures"] == {"contracts": 34, "value_eur": 12_300_000.0}
    assert by_id["a1"]["figures"] == {"contracts": 8350, "value_eur": 7.56e10}
    # A company with no contracts has no figures; a contract has its value.
    assert "figures" not in by_id["c2"] and "figures" not in by_id["k1"]
    asked = next(s for s in log if "search.entity_figures" in s)
    assert "ANY(%(figure_ids)s)" in asked


def test_no_figures_table_is_cards_without_figures_not_a_failed_search(client, monkeypatch):
    monkeypatch.setattr(search_lex, "ready", lambda dsn: True)
    script = {"search.entity_lex l\n  WHERE": (
        ROW_COLS, [_row("company", "c1", "Siemens AG", 0.07)])}
    log: list[str] = []

    class _NoTable(_Cursor):
        def execute(self, sql, params=None):
            if "search.entity_figures" in sql:
                raise psycopg.errors.UndefinedTable(
                    'relation "search.entity_figures" does not exist')
            super().execute(sql, params)

    class _Conn2(_Conn):
        def cursor(self):
            return _NoTable(self._script, self._log)

    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: _Conn2(script, log))
    r = client.get("/search/results?q=siemens")
    assert r.status_code == 200, r.text
    assert [x["title"] for x in r.json()["results"]] == ["Siemens AG"]
    assert "figures" not in r.json()["results"][0]


def test_old_query_until_the_table_is_ready(client, monkeypatch):
    monkeypatch.setattr(search_lex, "ready", lambda dsn: False)
    log = _script(monkeypatch, {
        "FROM search.entity_embeddings": (ROW_COLS[:-1], [
            ("company", "c2", "Bank Ltd — ctx", "DEU", None, None, None, None, 1, None, 0.02),
        ]),
    })
    body = client.get("/search/results?q=bank").json()
    assert body["ranked"] is False
    assert body["counts"] == {"company": 1}  # what the page surfaced, as before
    ran = "\n".join(log)
    assert "search.entity_lex" not in ran


def test_candidates_grow_with_the_offset_within_bounds():
    assert search_lex.candidates(0, 20) == search_lex.MIN_CANDIDATES
    assert search_lex.candidates(200, 20) == 442
    assert search_lex.candidates(10_000, 50) == search_lex.MAX_CANDIDATES


def test_ready_is_false_when_the_state_cannot_be_read(monkeypatch):
    search_lex.reset_ready_cache()

    def boom(*a, **k):
        raise psycopg.OperationalError("no database")

    monkeypatch.setattr(psycopg, "connect", boom)
    assert search_lex.ready("postgresql://nowhere") is False


def test_health_reports_readiness_and_rank_age(client, monkeypatch):
    computed = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat(timespec="seconds")
    _script(monkeypatch, {
        "FROM search.lex_state": (["key", "value", "updated_at"], [
            ("backfill", {"done_at": "2026-10-23T02:00:00+00:00", "rows": 9_400_000}, None),
            ("ranks", {"computed_at": computed, "clusters": 120_000}, None),
        ]),
    })
    r = client.get("/search/health")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["lex_ready"] is True
    assert body["ranks_computed_at"] == computed
    assert 4.9 < body["ranks_age_hours"] < 5.1


def test_health_with_nothing_recorded_reads_as_stale(client, monkeypatch):
    _script(monkeypatch, {"FROM search.lex_state": (["key", "value", "updated_at"], [])})
    body = client.get("/search/health").json()
    assert body["lex_ready"] is False
    assert body["ranks_age_hours"] is None


def test_health_without_a_store(monkeypatch):
    monkeypatch.delenv("SEARCH_DATABASE_URL", raising=False)
    monkeypatch.delenv("EVENTS_DATABASE_URL", raising=False)
    body = make_test_client().get("/search/health").json()
    cleanup_dishka()
    assert body["lex_ready"] is False and body["error"]
