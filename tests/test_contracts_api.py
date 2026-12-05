"""Tests for the contracts API router."""
# The two `_run_side(*args, **kwargs)` factories pin the router's call-shape
# (it invokes `session.run(query, **params)`) without binding the values —
# the test asserts which scripted result comes back, not the query text.
# `_neo4j` is the canonical attribute the contracts source mounts; reaching
# into it to swap the session is how the existing mocks pin the wire shape.
# pylint: disable=protected-access,unused-argument
from unittest.mock import MagicMock

import httpx

from src.services import ted_lookup
from src.services.ted_lookup import TedLookupError
from tests.dishka_fixtures import make_test_client, cleanup_dishka


def _mock_contract_source(company_contracts=None, search_companies=None,
                          search_authorities=None):
    """Create a mock ContractDataSource with a mock Neo4j session."""
    source = MagicMock()
    source.get_company_contracts.return_value = company_contracts or {
        "gmr_id": "test-gid",
        "company_name": "Test Corp",
        "country": "DE",
        "total_contract_value_eur": 1000000,
        "contract_count": 2,
        "contracts": [
            {
                "ted_notice_id": "123-2024",
                "title": "IT Services",
                "value_eur": 500000,
                "award_date": "2024-06-15",
                "cpv": "72000000",
                "procedure_type": "open",
                "ted_url": "https://ted.europa.eu/en/notice/123-2024",
                "authority": "Ministry of X",
                "authority_id": "auth-ministry-x",
                "authority_country": "DE",
            },
            {
                "ted_notice_id": "456-2024",
                "title": "Consulting",
                "value_eur": 500000,
                "award_date": "2024-03-01",
                "cpv": "79000000",
                "procedure_type": "negotiated",
                "ted_url": "https://ted.europa.eu/en/notice/456-2024",
                "authority": "City of Y",
                "authority_id": "auth-city-y",
                "authority_country": "DE",
            },
        ],
    }
    source.get_contract_detail.return_value = {
        "ted_notice_id": "123-2024",
        "title": "IT Services",
        "value_eur": 500000,
    }
    source.get_authority_contracts.return_value = {
        "authority_id": "auth-id",
        "authority_name": "Ministry of X",
        "country": "DE",
        "total_spend_eur": 500000,
        "contract_count": 1,
        "contracts": [],
    }
    source.get_stored_publication_number.return_value = None
    source.get_sector_summary.return_value = [
        {"division": "72", "description": "IT services",
         "total_value": 500000, "contract_count": 1},
    ]

    # Mock the _neo4j.session() for unified search
    session = MagicMock()
    session.run.return_value.data.return_value = (
        search_companies or []
    )
    source._neo4j = MagicMock()
    source._neo4j.session.return_value.__enter__ = MagicMock(
        return_value=session
    )
    source._neo4j.session.return_value.__exit__ = MagicMock(
        return_value=False
    )
    # Second call (authorities) returns different data
    if search_authorities is not None:
        call_count = {"n": 0}

        def _run_side(*args, **kwargs):
            call_count["n"] += 1
            result = MagicMock()
            if call_count["n"] == 1:
                result.data.return_value = search_companies or []
            else:
                result.data.return_value = search_authorities
            return result

        session.run = MagicMock(side_effect=_run_side)

    return source


class TestCompanyContracts:
    """Tests for GET /companies/{gmr_id}/contracts."""

    def test_returns_contracts(self):
        """Returns contract list for a known company."""
        mock = _mock_contract_source()
        client = make_test_client(contract_source=mock)
        resp = client.get("/companies/test-gid/contracts")
        cleanup_dishka()
        assert resp.status_code == 200
        data = resp.json()
        assert data["contract_count"] == 2
        assert data["company_name"] == "Test Corp"
        assert len(data["contracts"]) == 2
        assert data["contracts"][0]["ted_notice_id"] == "123-2024"

    def test_empty_for_unknown(self):
        """Returns empty list for unknown company."""
        mock = _mock_contract_source(company_contracts={
            "gmr_id": "unknown", "contracts": [], "contract_count": 0,
        })
        client = make_test_client(contract_source=mock)
        resp = client.get("/companies/unknown/contracts")
        cleanup_dishka()
        assert resp.status_code == 200
        assert resp.json()["contract_count"] == 0

    def test_each_row_carries_authority_id_for_profile_linking(self):
        """Every contract row must carry an `authority_id` so the
        contracts panel can link the authority cell back to its
        profile. Without this the panel could only render the
        authority as plain text.
        """
        mock = _mock_contract_source()
        client = make_test_client(contract_source=mock)
        resp = client.get("/companies/test-gid/contracts")
        cleanup_dishka()
        assert resp.status_code == 200
        contracts = resp.json()["contracts"]
        for row in contracts:
            assert "authority_id" in row, (
                f"authority_id missing from contract row {row.get('ted_notice_id')}"
            )
        assert contracts[0]["authority_id"] == "auth-ministry-x"
        assert contracts[1]["authority_id"] == "auth-city-y"


class TestContractDetail:
    """Tests for GET /contracts/{notice_id}."""

    def test_returns_detail(self):
        """Returns full contract detail."""
        mock = _mock_contract_source()
        client = make_test_client(contract_source=mock)
        resp = client.get("/contracts/123-2024")
        cleanup_dishka()
        assert resp.status_code == 200
        assert resp.json()["ted_notice_id"] == "123-2024"

    def test_404_for_unknown(self):
        """Returns 404 for unknown notice."""
        mock = _mock_contract_source()
        mock.get_contract_detail.return_value = None
        client = make_test_client(contract_source=mock)
        resp = client.get("/contracts/nonexistent")
        cleanup_dishka()
        assert resp.status_code == 404


class TestUnifiedSearch:
    """Tests for GET /search."""

    def test_returns_companies_and_authorities(self):
        """Search returns both entity types."""
        mock = _mock_contract_source()
        # Build a mock Neo4jClient whose session returns scripted query results
        neo4j_mock = MagicMock()
        session = MagicMock()
        call_count = {"n": 0}

        def _run_side(*args, **kwargs):
            # The branches run side by side: answer by query, not by order.
            call_count["n"] += 1
            cypher = args[0]
            result = MagicMock()
            if "LISTED_AS" in cypher:
                result.data.return_value = [
                    {"gmr_id": "gid-1", "name": "SOCOMEC", "country": "FR",
                     "ticker": None, "exchange": None, "currency": None,
                     "is_active": True},
                ]
            elif "authority_name_ft" in cypher:
                result.data.return_value = [
                    {"authority_id": "aid-1", "name": "DB Netz AG",
                     "country": "DE"},
                ]
            else:
                result.data.return_value = []
            return result

        session.run = MagicMock(side_effect=_run_side)
        neo4j_mock.session.return_value.__enter__ = MagicMock(return_value=session)
        neo4j_mock.session.return_value.__exit__ = MagicMock(return_value=False)

        client = make_test_client(contract_source=mock, neo4j_client=neo4j_mock)
        resp = client.get("/search?q=test")
        cleanup_dishka()
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["companies"]) == 1
        assert data["companies"][0]["gmr_id"] == "gid-1"
        assert len(data["authorities"]) == 1
        assert data["authorities"][0]["authority_id"] == "aid-1"

    def test_empty_query_rejected(self):
        """Empty query returns 422."""
        mock = _mock_contract_source()
        client = make_test_client(contract_source=mock)
        resp = client.get("/search?q=")
        cleanup_dishka()
        assert resp.status_code == 422

    def test_listed_query_orders_results_by_rank(self):
        """Smoke SEARCH-04 caught that an exact-name match could surface
        AFTER a CONTAINS-only hit (e.g. searching for "Apple" returned
        PINEAPPL.L before AAPL because Neo4j had no implicit ordering and
        both companies' names matched via CONTAINS). Pin the rank tiers
        and the ORDER BY here so a regression on this query trips a unit
        test instead of a smoke retry.
        """
        # The Cypher must contain the CASE-when rank ladder and an
        # ORDER BY rank DESC before LIMIT — that's the load-bearing fix.
        # We assert the query shape rather than rerunning a real graph.
        from src.api.routers import contracts as contracts_router  # pylint: disable=import-outside-toplevel
        import inspect  # pylint: disable=import-outside-toplevel
        source = inspect.getsource(contracts_router._search_entities)  # pylint: disable=protected-access
        assert "CASE" in source
        assert "STARTS WITH toLower($q)" in source
        assert "ORDER BY rank DESC" in source

    def test_cohesion_filter_uses_valid_cypher_negation(self):
        """Regression: the cohesion branch filtered junk names with
        `<expr> NOT IN [...]`, but Cypher has no `NOT IN` operator (that's
        SQL) — it must be `NOT <expr> IN [...]`. The broken form raised
        CypherSyntaxError, but only when this branch ran (listed+procurement
        < limit), so it slipped past common queries and 500'd on narrower
        ones (smoke MOBILE-2, q="Siemens AG"). The mocked Neo4j can't catch
        invalid Cypher, so guard the query shape here.
        """
        from src.api.routers import contracts as contracts_router  # pylint: disable=import-outside-toplevel
        import inspect  # pylint: disable=import-outside-toplevel
        source = inspect.getsource(contracts_router._search_entities)  # pylint: disable=protected-access
        assert ") NOT IN" not in source, "Cypher has no `NOT IN`; use `NOT <expr> IN`"
        assert "NOT toLower(trim(coalesce(c.name, ''))) IN" in source

    def test_rank_field_not_leaked_to_client(self):
        """`rank` is internal to the Cypher; clients see ordered rows."""
        mock = _mock_contract_source()
        neo4j_mock = MagicMock()
        session = MagicMock()
        call_count = {"n": 0}

        def _run_side(*args, **_kwargs):
            call_count["n"] += 1
            result = MagicMock()
            if "LISTED_AS" in args[0]:
                # Listed companies — Neo4j returns rank=3 for an exact
                # name match. The response must strip it.
                result.data.return_value = [
                    {"gmr_id": "g-1", "name": "Apple Inc.", "country": "USA",
                     "ticker": "AAPL", "exchange": "US", "currency": "USD",
                     "is_active": True, "rank": 3},
                ]
            else:
                result.data.return_value = []
            return result

        session.run = MagicMock(side_effect=_run_side)
        neo4j_mock.session.return_value.__enter__ = MagicMock(return_value=session)
        neo4j_mock.session.return_value.__exit__ = MagicMock(return_value=False)

        client = make_test_client(contract_source=mock, neo4j_client=neo4j_mock)
        resp = client.get("/search?q=Apple")
        cleanup_dishka()
        assert resp.status_code == 200
        company = resp.json()["companies"][0]
        assert company["ticker"] == "AAPL"
        assert "rank" not in company


class TestDailyFigures:
    """GET /contracts/daily: the home page's figures strip."""

    FIGURES = {
        "days": [
            {"date": "2026-12-04", "contracts": 1657, "value_eur": 7.63e9, "countries": 31},
            {"date": "2026-12-03", "contracts": 1787, "value_eur": 5.34e9, "countries": 29},
        ],
        "biggest": {
            "ted_notice_id": "9a381e41", "contract_key": "fd70b466", "title": "Cable link",
            "title_original": None, "value_eur": 1.483e9, "country": "GRC", "authority": "ADMIE",
        },
    }

    def _client(self):
        # pylint: disable-next=import-outside-toplevel
        from src.api.routers import contracts as router_mod
        router_mod._DAILY_CACHE = router_mod.KeyedStore(maxsize=16)
        mock = _mock_contract_source()
        mock.get_daily_figures.return_value = self.FIGURES
        return make_test_client(contract_source=mock), mock

    def test_answers_the_last_week_by_default_in_the_readers_language(self):
        """Seven days ending today (UTC), today included; lang whitelisted."""
        # pylint: disable-next=import-outside-toplevel
        from datetime import datetime, timedelta, timezone
        client, mock = self._client()
        resp = client.get("/contracts/daily?lang=pt")
        cleanup_dishka()
        assert resp.status_code == 200
        assert resp.json() == self.FIGURES
        until = datetime.now(timezone.utc).date() + timedelta(days=1)
        mock.get_daily_figures.assert_called_once_with(
            (until - timedelta(days=7)).isoformat(), until.isoformat(), lang="pt")
        assert resp.headers["cache-control"] == "public, max-age=300"

    def test_a_second_ask_is_answered_from_the_cache(self):
        client, mock = self._client()
        assert client.get("/contracts/daily?days=3").status_code == 200
        assert client.get("/contracts/daily?days=3").status_code == 200
        cleanup_dishka()
        assert mock.get_daily_figures.call_count == 1

    def test_an_unknown_language_reads_the_originals(self):
        client, mock = self._client()
        client.get("/contracts/daily?lang=xx-evil")
        cleanup_dishka()
        assert mock.get_daily_figures.call_args.kwargs["lang"] is None

    def test_the_window_is_one_to_fourteen_days(self):
        client, _ = self._client()
        bad = [client.get(f"/contracts/daily?days={d}").status_code for d in (0, 15)]
        cleanup_dishka()
        assert bad == [422, 422]

    def test_is_not_taken_for_a_notice_id(self):
        """Declared before /contracts/{notice_id}: 'daily' is not a notice."""
        client, mock = self._client()
        client.get("/contracts/daily")
        cleanup_dishka()
        mock.get_contract_detail.assert_not_called()


class TestSectorSummary:
    """Tests for GET /contracts/sectors."""

    def test_returns_sectors(self):
        """Returns CPV sector aggregation."""
        mock = _mock_contract_source()
        client = make_test_client(contract_source=mock)
        resp = client.get("/contracts/sectors")
        cleanup_dishka()
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["division"] == "72"


class TestTedLink:
    """Tests for GET /contracts/{notice_id}/ted-link — the 302
    redirector that translates our eForms UUID to TED's canonical
    publication-number URL."""

    def test_redirects_302_to_canonical_ted_url(self, monkeypatch):
        """Happy path: TED resolves the UUID → publication-number, the
        endpoint 302s to https://ted.europa.eu/en/notice/-/detail/<pub>.
        Pin both the status and Location header so a regression in
        either is loud."""
        ted_lookup.resolve_publication_number.cache_clear()
        monkeypatch.setattr(
            "src.api.routers.contracts.resolve_publication_number",
            lambda _uuid: "295342-2026",
        )
        mock = _mock_contract_source()
        client = make_test_client(contract_source=mock)
        resp = client.get(
            "/contracts/912f1717-1ace-413d-aa61-cd21cd6b95e7/ted-link",
            follow_redirects=False,
        )
        cleanup_dishka()
        assert resp.status_code == 302
        assert resp.headers["location"] == \
            "https://ted.europa.eu/en/notice/-/detail/295342-2026"

    def test_returns_404_when_ted_has_no_match(self, monkeypatch):
        """TedLookupError → 404 with the lookup message verbatim. Pre-
        publication notices and bad UUIDs both hit this path."""

        def _raise(_uuid):
            raise TedLookupError("TED has no published notice for X")
        monkeypatch.setattr(
            "src.api.routers.contracts.resolve_publication_number", _raise,
        )
        mock = _mock_contract_source()
        client = make_test_client(contract_source=mock)
        resp = client.get(
            "/contracts/X/ted-link", follow_redirects=False,
        )
        cleanup_dishka()
        assert resp.status_code == 404
        assert "no published notice" in resp.json()["detail"]

    def test_returns_502_when_ted_api_errors(self, monkeypatch):
        """httpx transport errors (TED outage, DNS, timeout) bubble up
        to the router which maps them to 502 so downstream callers
        can distinguish "TED is down" from "no such notice"."""

        def _raise(_uuid):
            raise httpx.ConnectError("backend down")
        monkeypatch.setattr(
            "src.api.routers.contracts.resolve_publication_number", _raise,
        )
        mock = _mock_contract_source()
        client = make_test_client(contract_source=mock)
        resp = client.get(
            "/contracts/X/ted-link", follow_redirects=False,
        )
        cleanup_dishka()
        assert resp.status_code == 502
        assert "TED search API error" in resp.json()["detail"]


    def test_uses_stored_pub_num_and_skips_live_lookup(self, monkeypatch):
        """When the Contract row already carries a publication-number
        (ETL captured it at ingest time, or backfill landed it),
        the router 302s directly with the stored value and never
        hits TED's search API. Critical for cold-pod performance and
        to keep TED out of the click-path."""
        ted_lookup.resolve_publication_number.cache_clear()
        live_calls = {"n": 0}

        def _live_should_not_run(_uuid):
            live_calls["n"] += 1
            return "live-99999-2026"
        monkeypatch.setattr(
            "src.api.routers.contracts.resolve_publication_number",
            _live_should_not_run,
        )
        mock = _mock_contract_source()
        mock.get_stored_publication_number.return_value = "295342-2026"
        client = make_test_client(contract_source=mock)
        resp = client.get(
            "/contracts/912f1717-1ace-413d-aa61-cd21cd6b95e7/ted-link",
            follow_redirects=False,
        )
        cleanup_dishka()
        assert resp.status_code == 302
        assert resp.headers["location"] == \
            "https://ted.europa.eu/en/notice/-/detail/295342-2026"
        assert live_calls["n"] == 0, (
            "stored pub-num must fully short-circuit the TED v3 search "
            "call — found "
            f"{live_calls['n']} live lookup(s)"
        )

    def test_falls_through_to_live_when_stored_is_empty_string(
        self, monkeypatch,
    ):
        """An empty string is treated the same as None — fall through
        to the live lookup. Prevents a backfill or ETL bug that
        wrote '' instead of leaving the property unset from
        silently breaking the redirect path."""
        ted_lookup.resolve_publication_number.cache_clear()
        monkeypatch.setattr(
            "src.api.routers.contracts.resolve_publication_number",
            lambda _uuid: "295342-2026",
        )
        mock = _mock_contract_source()
        # Defense in depth: even though get_stored_publication_number
        # in the GraphContractSource normalises '' → None, exercise
        # the router's own guard too.
        mock.get_stored_publication_number.return_value = ""
        client = make_test_client(contract_source=mock)
        resp = client.get(
            "/contracts/X/ted-link", follow_redirects=False,
        )
        cleanup_dishka()
        assert resp.status_code == 302
        assert resp.headers["location"].endswith("/295342-2026")


class TestSingleBidderEngine:
    """Tests for the SMSB single-bidder-rate endpoints + source methods."""

    def test_single_bidder_rate_endpoint(self):
        """The scoped single-bidder-rate endpoint returns the source result."""
        mock = _mock_contract_source()
        mock.get_single_bidder_stats.return_value = {
            "scope": {"country": "HUN", "cpv": None},
            "total": 100, "single_bidder": 40, "single_bidder_rate": 0.4,
        }
        client = make_test_client(contract_source=mock)
        resp = client.get("/contracts/single-bidder-rate?country=HUN")
        cleanup_dishka()
        assert resp.status_code == 200
        assert resp.json()["single_bidder_rate"] == 0.4
        mock.get_single_bidder_stats.assert_called_once_with(country="HUN", cpv=None)

    def test_single_bidder_by_country_endpoint(self):
        """The per-country benchmark endpoint returns the source result."""
        mock = _mock_contract_source()
        mock.get_single_bidder_by_country.return_value = [
            {"country": "HUN", "total": 200, "single": 90,
             "single_bidder_rate": 0.45},
        ]
        client = make_test_client(contract_source=mock)
        resp = client.get("/contracts/single-bidder-by-country")
        cleanup_dishka()
        assert resp.status_code == 200
        assert resp.json()[0]["country"] == "HUN"

    def test_integrity_block_derives_flags(self):
        """The detail integrity block carries fields + derived red flags."""
        from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
            GraphContractSource)
        src = GraphContractSource(MagicMock())
        block = src._integrity_block({  # pylint: disable=protected-access
            "tenders_received": 1, "procedure_type": "neg-wo-call",
            "award_criterion_type": "price"})
        assert block["tenders_received"] == 1
        assert block["is_single_bidder"] is True
        assert block["is_no_call"] is True
        assert block["integrity_red_flags"] == 4

    def test_get_single_bidder_stats_computes_rate(self):
        """The source computes the single-bidder rate from the count query."""
        from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
            GraphContractSource)
        src = GraphContractSource(MagicMock())
        session = MagicMock()
        session.run.return_value.single.return_value = {"total": 100, "single": 40}
        src._neo4j.session.return_value.__enter__ = MagicMock(  # pylint: disable=protected-access
            return_value=session)
        src._neo4j.session.return_value.__exit__ = MagicMock(  # pylint: disable=protected-access
            return_value=False)
        out = src.get_single_bidder_stats(country="HUN")
        assert out["total"] == 100 and out["single_bidder_rate"] == 0.4


def test_get_single_bidder_by_country_source():
    """The per-country benchmark source method returns the query rows."""
    from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
        GraphContractSource)
    src = GraphContractSource(MagicMock())
    session = MagicMock()
    session.run.return_value.data.return_value = [
        {"country": "HUN", "total": 200, "single": 90,
         "single_bidder_rate": 0.45},
    ]
    src._neo4j.session.return_value.__enter__ = MagicMock(  # pylint: disable=protected-access
        return_value=session)
    src._neo4j.session.return_value.__exit__ = MagicMock(  # pylint: disable=protected-access
        return_value=False)
    rows = src.get_single_bidder_by_country(min_sample=50, limit=10)
    assert rows[0]["country"] == "HUN" and rows[0]["single_bidder_rate"] == 0.45


def test_get_contract_detail_includes_integrity():
    """get_contract_detail returns the integrity block with derived flags."""
    from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
        GraphContractSource)
    src = GraphContractSource(MagicMock())
    session = MagicMock()
    ct = {"ted_notice_id": "n1", "title": "Books", "value_eur": 5000,
          "cpv": "72000000", "procedure_type": "neg-wo-call",
          "publication_date": "2026-01-15", "tenders_received": 1,
          "award_criterion_type": "price"}
    auth = {"name": "Ministry", "country": "HUN"}
    comp = {"gmr_id": "g1", "name": "Acme", "country": "HUN"}
    session.run.return_value.single.return_value = {
        "ct": ct, "a": auth, "c": comp, "cpv": None}
    src._neo4j.session.return_value.__enter__ = MagicMock(  # pylint: disable=protected-access
        return_value=session)
    src._neo4j.session.return_value.__exit__ = MagicMock(  # pylint: disable=protected-access
        return_value=False)
    out = src.get_contract_detail("n1")
    assert out["procedure_type"] == "neg-wo-call"
    integ = out["integrity"]
    assert integ["is_single_bidder"] is True
    assert integ["is_no_call"] is True
    assert integ["integrity_red_flags"] >= 2


def test_get_contract_detail_carries_the_authority_id():
    """The buyer needs an id, or the page can name it but not link to it.

    The supplier beside it has always been clickable; the buyer was not,
    purely because the projection dropped its identifier.

    authority_id, not gmr_id: every one of the 207,002 Authority nodes
    carries the former and none carries the latter.
    """
    from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
        GraphContractSource)
    src = GraphContractSource(MagicMock())
    session = MagicMock()
    ct = {"ted_notice_id": "n1", "title": "Books", "publication_date": "2026-01-15"}
    auth = {"authority_id": "a-77", "name": "Ministry", "country": "HUN"}
    comp = {"gmr_id": "g1", "name": "Acme", "country": "HUN"}
    session.run.return_value.single.return_value = {
        "ct": ct, "a": auth, "c": comp, "cpv": None}
    src._neo4j.session.return_value.__enter__ = MagicMock(  # pylint: disable=protected-access
        return_value=session)
    src._neo4j.session.return_value.__exit__ = MagicMock(  # pylint: disable=protected-access
        return_value=False)
    out = src.get_contract_detail("n1")
    assert out["authority"]["authority_id"] == "a-77"
    assert out["authority"]["name"] == "Ministry"
    # The supplier's own id is untouched.
    assert out["contractor"]["gmr_id"] == "g1"


def test_get_contract_detail_authority_id_is_none_when_absent():
    """An authority without one still renders — as text, not a dead link."""
    from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
        GraphContractSource)
    src = GraphContractSource(MagicMock())
    session = MagicMock()
    session.run.return_value.single.return_value = {
        "ct": {"ted_notice_id": "n1"},
        "a": {"name": "Ministry"},
        "c": {"gmr_id": "g1", "name": "Acme"},
        "cpv": None,
    }
    src._neo4j.session.return_value.__enter__ = MagicMock(  # pylint: disable=protected-access
        return_value=session)
    src._neo4j.session.return_value.__exit__ = MagicMock(  # pylint: disable=protected-access
        return_value=False)
    out = src.get_contract_detail("n1")
    assert out["authority"]["authority_id"] is None


def _detail_source(row):
    from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
        GraphContractSource)
    src = GraphContractSource(MagicMock())
    session = MagicMock()
    session.run.return_value.single.return_value = row
    src._neo4j.session.return_value.__enter__ = MagicMock(return_value=session)
    src._neo4j.session.return_value.__exit__ = MagicMock(return_value=False)
    return src, session


def test_get_contract_detail_resolves_a_superseded_notice_id():
    """A link that names an older notice of the contract still opens it.

    The Contract's ted_notice_id follows its current notice, so a feed card
    made before a republication names a notice the contract no longer
    carries: the shared graph held 30,773 such ids on 2026-09-13, and a
    briefing card for one of them 404'd (BRIEF-LINK-5). There is no graph
    behind this mock, so the query is pinned by its text: the lookup must
    also go through the superseded :Notice's NOTICE_OF edge.
    """
    src, session = _detail_source({
        "ct": {"ted_notice_id": "current", "title": "Los 23"},
        "a": {"name": "Universität"},
        "c": {"gmr_id": "g1", "name": "ASI"},
        "cpv": None,
    })
    out = src.get_contract_detail("superseded")
    cypher = session.run.call_args.args[0]
    assert session.run.call_args.kwargs["nids"] == ["superseded"]
    assert ("MATCH (n:Notice)-[:NOTICE_OF]->(ct:Contract) "
            "WHERE n.ted_notice_id IN $nids") in cypher
    assert out["ted_notice_id"] == "current"


def test_get_contract_detail_without_an_awardee_is_not_a_404():
    """663 current contracts in the shared graph have no AWARDED_TO edge.

    The feed lists them as awarded to "an undisclosed supplier", so the page
    must open, with no contractor rather than none at all.
    """
    src, session = _detail_source({
        "ct": {"ted_notice_id": "n1", "title": "Works"},
        "a": {"name": "Exploateringskontoret"},
        "c": None,
        "cpv": None,
    })
    out = src.get_contract_detail("n1")
    assert out is not None
    assert out["contractor"] is None
    assert "OPTIONAL MATCH (ct)-[:AWARDED_TO]->(c:Company)" in session.run.call_args.args[0]


def test_get_contract_detail_missing_returns_none():
    """A missing contract row yields None (404 path)."""
    from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
        GraphContractSource)
    src = GraphContractSource(MagicMock())
    session = MagicMock()
    session.run.return_value.single.return_value = None
    src._neo4j.session.return_value.__enter__ = MagicMock(  # pylint: disable=protected-access
        return_value=session)
    src._neo4j.session.return_value.__exit__ = MagicMock(  # pylint: disable=protected-access
        return_value=False)
    assert src.get_contract_detail("nope") is None


def test_get_company_cohesion_grants_source():
    """The source returns a company's cohesion grants + summary."""
    from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
        GraphContractSource)
    src = GraphContractSource(MagicMock())
    session = MagicMock()
    company = {"name": "Acme Sp. z o.o.", "country": "POL"}
    grants = [{"title": "Digitalisation", "eu_contribution": 59877.7,
               "total_budget": 93925.81, "fund": "ERDF",
               "programme": "Competitiveness PL", "start_date": "2024-03-01",
               "end_date": None, "nuts": "PL21", "year": 2024}]
    summary = {"grant_count": 1, "total_eu": 59877.7}
    calls = [MagicMock(), MagicMock(), MagicMock()]
    calls[0].single.return_value = company
    calls[1].data.return_value = grants
    calls[2].single.return_value = summary
    session.run.side_effect = calls
    src._neo4j.session.return_value.__enter__ = MagicMock(return_value=session)  # pylint: disable=protected-access
    src._neo4j.session.return_value.__exit__ = MagicMock(return_value=False)  # pylint: disable=protected-access
    out = src.get_company_cohesion_grants("g1")
    assert out["grant_count"] == 1
    assert out["total_eu_contribution"] == 59877.7
    assert out["grants"][0]["fund"] == "ERDF"
    assert out["name"] == "Acme Sp. z o.o."


def test_get_company_cohesion_grants_unknown_company():
    """Unknown company → empty grants, count 0."""
    from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
        GraphContractSource)
    src = GraphContractSource(MagicMock())
    session = MagicMock()
    session.run.return_value.single.return_value = None
    src._neo4j.session.return_value.__enter__ = MagicMock(return_value=session)  # pylint: disable=protected-access
    src._neo4j.session.return_value.__exit__ = MagicMock(return_value=False)  # pylint: disable=protected-access
    out = src.get_company_cohesion_grants("nope")
    assert out["grant_count"] == 0 and out["grants"] == []


def test_cohesion_grants_endpoint():
    """GET /companies/{id}/cohesion-grants returns the source result."""
    mock = _mock_contract_source()
    mock.get_company_cohesion_grants.return_value = {
        "gmr_id": "g1", "name": "Acme", "country": "POL",
        "grants": [{"title": "X", "fund": "ERDF"}],
        "grant_count": 1, "total_eu_contribution": 59877.7,
    }
    client = make_test_client(contract_source=mock)
    resp = client.get("/companies/g1/cohesion-grants")
    cleanup_dishka()
    assert resp.status_code == 200
    assert resp.json()["grant_count"] == 1
    assert resp.json()["grants"][0]["fund"] == "ERDF"


# ─────────────────────────────────────────────────────────────────────
# Modification (errata) fields flow through the real Cypher->dict mapping
# so the contracts panel can show an errata icon + before→after modal.
# ─────────────────────────────────────────────────────────────────────
def _run_result(single=None, data=None):
    r = MagicMock()
    r.single.return_value = single
    r.data.return_value = data or []
    return r


def _source_returning_row(row):
    from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
        GraphContractSource)
    neo4j = MagicMock()
    session = MagicMock()
    session.run.side_effect = [
        _run_result(single={"name": "ACME", "country": "FR"}),
        _run_result(data=[row]),
        _run_result(single={"total": row["value_eur"], "cnt": 1}),
    ]
    neo4j.session.return_value.__enter__ = MagicMock(return_value=session)
    neo4j.session.return_value.__exit__ = MagicMock(return_value=False)
    return GraphContractSource(neo4j)


def test_company_contracts_expose_modification_fields():
    """A can-modif row's before→after values + modifies ref reach the
    response so the UI can render the errata icon/modal."""
    row = {
        "notice_id": "24082-2024", "publication_number": "24082-2024",
        "title": "Modif", "value_eur": 2184.6, "award_date": "2024-01-15",
        "cpv": "33760000", "value_low_confidence": False,
        "value_quality_flag": "ok", "value_payable_discrepancy": False,
        "estimated_value_eur": None, "procedure_type": "open", "ted_url": None,
        "authority": "Ayto", "authority_country": "ES", "authority_id": "a1",
        "cpv_description": None,
        "notice_type": "can-modif", "value_currency": "EUR",
        "value_original": 2184.6, "value_before_eur": 1092.3,
        "value_before_original": 1092.3,
        "modifies_publication_number": "061165-2023",
    }
    out = _source_returning_row(row).get_company_contracts("gmr-1")
    c = out["contracts"][0]
    assert c["notice_type"] == "can-modif"
    assert c["value_before_eur"] == 1092.3
    assert c["value_before_original"] == 1092.3
    assert c["value_eur"] == 2184.6
    assert c["value_currency"] == "EUR"
    assert c["modifies_publication_number"] == "061165-2023"


def test_plain_contract_has_no_before_value():
    """A normal award row carries null modification fields (no icon)."""
    row = {
        "notice_id": "1-2026", "publication_number": "1-2026", "title": "Award",
        "value_eur": 1000.0, "award_date": "2026-01-01", "cpv": "72000000",
        "value_low_confidence": False, "value_quality_flag": "ok",
        "value_payable_discrepancy": False, "estimated_value_eur": None,
        "procedure_type": "open", "ted_url": None, "authority": "A",
        "authority_country": "FR", "authority_id": "a1", "cpv_description": None,
        "notice_type": "can-standard", "value_currency": "EUR",
        "value_original": 1000.0, "value_before_eur": None,
        "value_before_original": None, "modifies_publication_number": None,
    }
    out = _source_returning_row(row).get_company_contracts("gmr-1")
    assert out["contracts"][0]["value_before_eur"] is None


class TestContractListSorting:
    """A contract list is ordered by the database, before LIMIT.

    Sorting a page the client already holds cannot be right: the page is
    the arbitrary slice the database happened to return, so "highest
    value first" only ranks that slice. These tests pin the ordering
    where it belongs — in the query — and pin the three properties that
    made the lists look shuffled: missing data last, a tie-break, and
    ordering by the projected aliases (RETURN DISTINCT refuses anything
    else).
    """

    @staticmethod
    def _capture(method, **kwargs):
        """Run a source list method against a mock session; return the query."""
        from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
            GraphContractSource)
        src = GraphContractSource(MagicMock())
        session = MagicMock()
        session.run.return_value.single.return_value = {
            "name": "X", "country": "DE", "total": 0, "cnt": 0}
        session.run.return_value.data.return_value = []
        src._neo4j.session.return_value.__enter__ = MagicMock(return_value=session)
        src._neo4j.session.return_value.__exit__ = MagicMock(return_value=False)
        getattr(src, method)("some-id", **kwargs)
        return [c.args[0] for c in session.run.call_args_list if "LIMIT" in c.args[0]][0]

    def test_both_endpoints_default_to_most_recent_first(self):
        """No `sort` means newest award date first — the default the lists
        are read with."""
        mock = _mock_contract_source()
        client = make_test_client(contract_source=mock)
        assert client.get("/companies/abc/contracts").status_code == 200
        assert client.get("/authorities/abc/contracts").status_code == 200
        cleanup_dishka()
        assert mock.get_company_contracts.call_args.kwargs["sort"] == "recent"
        assert mock.get_authority_contracts.call_args.kwargs["sort"] == "recent"

    def test_the_requested_sort_reaches_the_source(self):
        mock = _mock_contract_source()
        client = make_test_client(contract_source=mock)
        for sort in ("recent", "oldest", "value_desc", "value_asc"):
            assert client.get(
                f"/companies/abc/contracts?sort={sort}").status_code == 200
            assert mock.get_company_contracts.call_args.kwargs["sort"] == sort
            assert client.get(
                f"/authorities/abc/contracts?sort={sort}").status_code == 200
            assert mock.get_authority_contracts.call_args.kwargs["sort"] == sort
        cleanup_dishka()

    def test_an_unknown_sort_is_refused(self):
        """Rejected at the edge rather than silently falling back: a caller
        asking for an ordering we do not have should hear so."""
        mock = _mock_contract_source()
        client = make_test_client(contract_source=mock)
        resp = client.get("/companies/abc/contracts?sort=cheapest")
        auth = client.get("/authorities/abc/contracts?sort=cheapest")
        cleanup_dishka()
        assert resp.status_code == 422 and auth.status_code == 422

    def test_the_ordering_is_in_the_query_and_precedes_the_limit(self):
        """Not sorted after the fact: LIMIT must take the top of the
        ordering, or the page is an arbitrary slice."""
        for method, key in (("get_company_contracts", "gmr_id"),
                            ("get_authority_contracts", "authority_id")):
            for sort in ("recent", "oldest", "value_desc", "value_asc"):
                query = self._capture(method, sort=sort)
                assert "ORDER BY" in query, (method, sort)
                assert query.index("ORDER BY") < query.index("LIMIT"), (method, sort)
            del key

    def test_every_ordering_puts_missing_data_last(self):
        """81 of 100 contracts on a real authority carry no value. Nulls
        first would fill the top of "highest value" with blanks."""
        from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
            CONTRACT_SORTS)
        for sort, clause in CONTRACT_SORTS.items():
            field = "value_eur" if sort.startswith("value") else "award_date"
            assert clause.startswith(f"ORDER BY {field} IS NULL,"), sort

    def test_every_ordering_ends_in_a_tie_break(self):
        """Without it, equal rows come back in whatever order the database
        produced them — the same page, shuffled between loads."""
        from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
            CONTRACT_SORTS)
        for sort, clause in CONTRACT_SORTS.items():
            assert clause.endswith("notice_id"), sort

    def test_the_orderings_name_projected_aliases_only(self):
        """`RETURN DISTINCT` refuses to order by a property that is not
        projected, so every clause has to use the aliases."""
        from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
            CONTRACT_SORTS)
        allowed = {"award_date", "value_eur", "notice_id"}
        for sort, clause in CONTRACT_SORTS.items():
            names = {w for w in clause.replace(",", " ").split()
                     if w not in {"ORDER", "BY", "IS", "NULL", "DESC", "ASC"}}
            assert names <= allowed, (sort, names - allowed)
            assert "ct." not in clause, sort

    def test_an_unknown_sort_falls_back_inside_the_source(self):
        """The API validates; the source still must not 500 on a typo from
        an internal caller."""
        from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
            CONTRACT_SORTS, contract_order_by)
        assert contract_order_by("nonsense") == CONTRACT_SORTS["recent"]
        assert contract_order_by(None) == CONTRACT_SORTS["recent"]

    def test_value_orderings_break_ties_by_date(self):
        """Two contracts of the same value read best newest-first."""
        from src.data.graph.graph_contract_source import (  # pylint: disable=import-outside-toplevel
            CONTRACT_SORTS)
        for sort in ("value_desc", "value_asc"):
            assert "award_date DESC" in CONTRACT_SORTS[sort]
