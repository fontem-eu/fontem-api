"""The data-quality cache: answers reused for a while, computed once at a time."""
from __future__ import annotations

# pylint: disable=missing-function-docstring

import threading
import time

from src.api.ttl_cache import cached_for
from src.data.graph.graph_data_quality import GraphDataQualitySource


def test_an_answer_is_reused_until_it_expires():
    ttl = {"s": 60.0}
    calls = []

    @cached_for(lambda: ttl["s"])
    def endpoint(source=None):
        calls.append(source)
        return len(calls)

    assert endpoint(source="a") == 1
    assert endpoint(source="b") == 1
    ttl["s"] = 0.0          # off: computed every time
    assert endpoint() == 2
    ttl["s"] = 60.0
    endpoint.cache_clear()
    assert endpoint() == 3


def test_concurrent_misses_compute_once():
    calls = []

    @cached_for(lambda: 60.0)
    def slow():
        calls.append(1)
        time.sleep(0.2)
        return "answer"

    results = []
    threads = [threading.Thread(target=lambda: results.append(slow())) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == ["answer"] * 8
    assert len(calls) == 1


def test_a_failure_is_not_remembered():
    state = {"fail": True}

    @cached_for(lambda: 60.0)
    def flaky():
        if state["fail"]:
            raise RuntimeError("neo4j down")
        return "ok"

    try:
        flaky()
    except RuntimeError:
        pass
    state["fail"] = False
    assert flaky() == "ok"


class _Session:
    """Answers the per-code count, then the label total."""

    def __init__(self):
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def run(self, query, **_):
        self.queries.append(query)
        return self

    def data(self):
        return [{"code": "PT", "n": 5}, {"code": "DEU", "n": 90},
                {"code": "Portugal", "n": 2}]

    def single(self):
        return {"n": 100}


class _Neo4j:
    def __init__(self):
        self.s = _Session()

    def session(self, **_):
        return self.s


def test_country_codes_are_counted_from_the_index():
    """Scanning the Company nodes ran past prod's 90 s transaction limit
    (504); an index scan grouped by code plus the count store is ~1.5 s."""
    neo4j = _Neo4j()
    out = GraphDataQualitySource(neo4j).get_country_code_consistency()
    assert out["alpha2_count"] == 5
    assert out["alpha3_count"] == 90
    assert out["other_count"] == 2
    assert out["no_country_count"] == 3
    assert out["top_alpha2_codes"] == [{"code": "PT", "n": 5}]
    assert len(neo4j.s.queries) == 2
    per_code, total = neo4j.s.queries[0], neo4j.s.queries[1]
    # Index-friendly: an IS NOT NULL predicate and a plain count, no size()
    # over the nodes (which forces a property read per company).
    assert "c.country IS NOT NULL" in per_code
    assert "size(" not in per_code
    assert total.strip() == "MATCH (c:Company) RETURN count(c) AS n"


def test_driver_notifications_stay_out_of_the_log():
    import logging  # pylint: disable=import-outside-toplevel
    from src.logging_config import setup_logging  # pylint: disable=import-outside-toplevel
    setup_logging(3)
    assert not logging.getLogger("neo4j.notifications").isEnabledFor(logging.WARNING)
    setup_logging(4)
    assert logging.getLogger("neo4j.notifications").isEnabledFor(logging.WARNING)


# ── keyed: one answer per argument set (Atlas) ─────────────────────────

def test_keyed_answers_are_kept_per_argument_set():
    from src.api.ttl_cache import cached_by_args  # pylint: disable=import-outside-toplevel
    calls = []

    @cached_by_args(lambda: 60.0)
    def series(dataset, geo=None, dims=None):
        calls.append((dataset, geo, dims))
        return len(calls)

    assert series("crim", geo=["PT", "ES"], dims={"unit": "NR"}) == 1
    # Same arguments, lists and dicts included: reused.
    assert series("crim", geo=["PT", "ES"], dims={"unit": "NR"}) == 1
    # Any argument different: a new answer.
    assert series("crim", geo=["PT"], dims={"unit": "NR"}) == 2
    assert series("gdp", geo=["PT", "ES"], dims={"unit": "NR"}) == 3
    series.cache_clear()
    assert series("crim", geo=["PT", "ES"], dims={"unit": "NR"}) == 4


def test_keyed_cache_keeps_only_the_most_recent_answers():
    from src.api.ttl_cache import cached_by_args  # pylint: disable=import-outside-toplevel
    calls = []

    @cached_by_args(lambda: 60.0, maxsize=2)
    def lookup(key):
        calls.append(key)
        return key

    lookup("a")
    lookup("b")
    lookup("a")          # a is now the most recent
    lookup("c")          # evicts b
    lookup("a")
    lookup("b")
    assert calls == ["a", "b", "c", "b"]


def test_keyed_concurrent_misses_compute_once_per_key():
    from src.api.ttl_cache import cached_by_args  # pylint: disable=import-outside-toplevel
    calls = []

    @cached_by_args(lambda: 60.0)
    def slow(key):
        calls.append(key)
        time.sleep(0.2)
        return key.upper()

    results = []
    threads = [threading.Thread(target=lambda k=k: results.append(slow(k)))
               for k in ("x", "x", "x", "y", "y")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(calls) == ["x", "y"]
    assert sorted(results) == ["X", "X", "X", "Y", "Y"]


def test_keyed_failures_are_not_remembered():
    from src.api.ttl_cache import cached_by_args  # pylint: disable=import-outside-toplevel
    state = {"fail": True}

    @cached_by_args(lambda: 60.0)
    def flaky(key):
        if state["fail"]:
            raise RuntimeError("store down")
        return key

    try:
        flaky("k")
    except RuntimeError:
        pass
    state["fail"] = False
    assert flaky("k") == "k"


def test_keyed_cache_off_computes_every_time():
    from src.api.ttl_cache import cached_by_args  # pylint: disable=import-outside-toplevel
    calls = []

    @cached_by_args(lambda: 0.0)
    def lookup(key):
        calls.append(key)
        return key

    lookup("a")
    lookup("a")
    assert calls == ["a", "a"]


def test_keyed_answers_the_keep_rule_rejects_are_served_not_held():
    from src.api.ttl_cache import cached_by_args  # pylint: disable=import-outside-toplevel
    calls = []

    @cached_by_args(lambda: 60.0, keep=lambda rows: len(rows) <= 2)
    def series(n):
        calls.append(n)
        return list(range(n))

    assert series(2) == [0, 1]
    assert series(2) == [0, 1]          # small: held
    assert series(5) == [0, 1, 2, 3, 4]
    assert series(5) == [0, 1, 2, 3, 4]  # big: served, computed again
    assert calls == [2, 5, 5]


def test_whole_dataset_series_are_never_held(monkeypatch):
    """The Atlas series cache OOM-killed prod fontem-api when it held
    whole-dataset reads; only slice-sized answers are kept."""
    import datetime  # pylint: disable=import-outside-toplevel
    from unittest.mock import patch  # pylint: disable=import-outside-toplevel
    from src.atlas_api.sources import fontem_stats  # pylint: disable=import-outside-toplevel
    monkeypatch.setenv("ATLAS_CACHE_SECONDS", "600")
    src = fontem_stats.FontemStatsSource("postgresql://u:p@h/db")
    fontem_stats.FontemStatsSource.fetch_series.cache_clear()  # pylint: disable=no-member
    rows = {"small": 10, "big": fontem_stats.SERIES_CACHE_MAX_ROWS + 1}
    executed = []

    class _Cur:
        def __init__(self):
            self.n = 0

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, _sql, params):
            self.n = rows[params[0]]
            executed.append(params[0])

        def fetchall(self):
            return [("PT", 2020, datetime.datetime(2020, 1, 1, tzinfo=datetime.UTC),
                     {}, 1.0, None)] * self.n

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def cursor(self):
            return _Cur()

    args = {"geo": None, "nuts_level": 0, "start": None, "end": None,
            "dim_filter": None, "row_limit": 100_000}
    with patch.object(src, "_read", return_value=_Conn()):
        for _ in range(2):
            src.fetch_series(dataset="small", **args)
            src.fetch_series(dataset="big", **args)
    fontem_stats.FontemStatsSource.fetch_series.cache_clear()  # pylint: disable=no-member
    assert executed == ["small", "big", "big"]
