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
    def __init__(self):
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def run(self, query, **_):
        self.queries.append(query)
        return self

    def single(self):
        return {"alpha2": 5, "alpha3": 90, "other": 2, "no_country": 3}

    def data(self):
        return [{"code": "PT", "n": 5}]


class _Neo4j:
    def __init__(self):
        self.s = _Session()

    def session(self, **_):
        return self.s


def test_country_codes_count_in_one_pass_with_valid_cypher():
    neo4j = _Neo4j()
    out = GraphDataQualitySource(neo4j).get_country_code_consistency()
    assert out["alpha2_count"] == 5 and out["alpha3_count"] == 90
    assert out["other_count"] == 2 and out["no_country_count"] == 3
    counting = neo4j.s.queries[0]
    # `x NOT IN [...]` is a syntax error in Cypher 5; `NOT x IN [...]` is not.
    assert "NOT n IN [2, 3]" in counting
    assert " NOT IN " not in counting
    assert len(neo4j.s.queries) == 2


def test_driver_notifications_stay_out_of_the_log():
    import logging  # pylint: disable=import-outside-toplevel
    from src.logging_config import setup_logging  # pylint: disable=import-outside-toplevel
    setup_logging(3)
    assert not logging.getLogger("neo4j.notifications").isEnabledFor(logging.WARNING)
    setup_logging(4)
    assert logging.getLogger("neo4j.notifications").isEnabledFor(logging.WARNING)
