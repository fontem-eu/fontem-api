"""The graph indexes the API declares and creates at start (src/api/graph_schema.py).

An index a query depends on belongs next to the query: company_name_ft once
existed in production and nowhere else, created by hand, and the first deploy
that used it returned nothing in every other environment while every health
check stayed green.
"""
# pylint: disable=missing-function-docstring,too-few-public-methods,protected-access
import pathlib

from src.api import graph_schema
from src.api.routers import contracts
from src.search.graph import index_statements


def test_the_name_indexes_the_consolidator_reads_are_still_created():
    """The header search no longer reads them; the consolidator's candidate
    retrieval does, and it creates company_name_ft only."""
    statements = " ".join(graph_schema._STATEMENTS)  # noqa: SLF001
    assert f"FULLTEXT INDEX {graph_schema.COMPANY_NAME_FULLTEXT} IF NOT EXISTS" in statements
    assert f"FULLTEXT INDEX {graph_schema.AUTHORITY_NAME_FULLTEXT} IF NOT EXISTS " \
           "FOR (a:Authority) ON EACH [a.name]" in statements


def test_the_lobbyist_name_index_nothing_reads_is_dropped():
    statements = graph_schema._STATEMENTS  # noqa: SLF001
    assert f"DROP INDEX {graph_schema.RETIRED_LOBBYIST_NAME_FULLTEXT} IF EXISTS" in statements
    assert not [s for s in statements
                if "CREATE" in s and graph_schema.RETIRED_LOBBYIST_NAME_FULLTEXT in s]


def test_the_header_search_asks_no_name_index_of_its_own():
    """It reads the search page's indexes, which src/search declares."""
    body = pathlib.Path(contracts.__file__).read_text("utf-8")
    assert "db.index.fulltext.queryNodes" not in body


def test_ensuring_indexes_never_takes_the_api_down():
    """An API that refuses to start because it could not create an index is
    worse than one that starts and logs."""
    class Broken:
        def session(self):
            raise RuntimeError("neo4j unreachable")

    assert not graph_schema.ensure_indexes(Broken())


def test_every_statement_can_run_again():
    """They run on every start, in environments that already have them."""
    assert all("IF NOT EXISTS" in s or "IF EXISTS" in s
               for s in graph_schema._STATEMENTS)  # noqa: SLF001


def test_the_feed_query_indexes_are_declared_too():
    """A feed asks "what was published since my last visit, in my regions".
    Both halves were unindexed: Contract carried indexes on its identifiers
    only, and Authority none on nuts. An EU-wide seven-day window measured 51
    seconds on prod before these existed — a full scan of 1.65M nodes, past
    the proxy's statement timeout, so the query would simply fail."""
    statements = " ".join(graph_schema._STATEMENTS)  # noqa: SLF001
    assert "(c:Contract) ON (c.publication_date)" in statements
    assert "(a:Authority) ON (a.nuts)" in statements


def test_authorities_are_indexed_by_the_id_the_api_looks_them_up_by():
    """Without it the planner starts authority queries from the far end: the
    map aggregate walked 1.7M companies to find one authority's 66 contracts,
    8.1M db hits, 26-31 s on the shared graph — the PROC-MAP-COLORIZE failure."""
    statements = " ".join(graph_schema._STATEMENTS)  # noqa: SLF001
    assert "FOR (a:Authority) ON (a.authority_id)" in statements


def test_one_refused_statement_does_not_skip_the_rest():
    """They shared one try block, so an early failure silently dropped every
    index declared after it — and new indexes are always appended last."""
    first = graph_schema._STATEMENTS[0]  # noqa: SLF001

    class Session:
        def __init__(self):
            self.ran = []

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def run(self, statement):
            if statement == first:
                raise RuntimeError("refused")
            self.ran.append(statement)

    session = Session()

    class Neo4j:
        def session(self):
            return session

    ran = graph_schema.ensure_indexes(Neo4j())
    assert first not in ran
    assert ran == [*graph_schema._STATEMENTS[1:], *index_statements()]  # noqa: SLF001
