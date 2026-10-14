"""End-to-end tests for the Public Spending router."""
from unittest.mock import MagicMock

import pytest

from tests.dishka_fixtures import make_test_client, cleanup_dishka


def _mock_recs(companies=None, authorities=None):
    src = MagicMock()
    src.top_companies_in_country   = MagicMock(return_value=companies   or [])
    src.top_authorities_in_country = MagicMock(return_value=authorities or [])
    src.localise_authorities       = MagicMock(side_effect=lambda rows, lang: rows)
    return src


def test_recommendations_returns_company_and_authority_lists():
    companies = [
        {"id": "c1", "name": "Foo Lda", "total_value_eur": 1.0e6,
         "contract_count": 5},
    ]
    authorities = [
        {"id": "a1", "name": "Município X", "total_value_eur": 5.0e6,
         "contract_count": 12},
    ]
    rec = _mock_recs(companies=companies, authorities=authorities)
    client = make_test_client(recommendations_source=rec)
    try:
        r = client.get("/euro-tracker/recommendations?country=PRT&limit=10")
        assert r.status_code == 200
        body = r.json()
        assert body["country"]    == "PRT"
        assert body["companies"]  == companies
        assert body["authorities"] == authorities
        # Limit was forwarded.
        rec.top_companies_in_country.assert_called_once_with("PRT", limit=10)
        rec.top_authorities_in_country.assert_called_once_with("PRT", limit=10)
        rec.localise_authorities.assert_called_once_with(authorities, None)
    finally:
        cleanup_dishka()


def test_recommendations_uppercases_country_code():
    rec = _mock_recs()
    client = make_test_client(recommendations_source=rec)
    try:
        r = client.get("/euro-tracker/recommendations?country=prt")
        assert r.status_code == 200
        rec.top_companies_in_country.assert_called_once_with("PRT", limit=10)
    finally:
        cleanup_dishka()


def test_recommendations_rejects_non_alpha3():
    client = make_test_client(recommendations_source=_mock_recs())
    try:
        # min_length=3 / max_length=3 enforced by FastAPI Query.
        assert client.get("/euro-tracker/recommendations?country=PT").status_code == 422
        assert client.get("/euro-tracker/recommendations?country=PORT").status_code == 422
    finally:
        cleanup_dishka()


def test_me_country_returns_unknown_when_geoip_db_missing():
    """Default mock service points at /nonexistent.mmdb → unavailable;
    response should report `country: null`, `source: unknown`, and
    surface the reason for debugging."""
    client = make_test_client()
    try:
        r = client.get("/euro-tracker/me/country")
        assert r.status_code == 200
        body = r.json()
        assert body["country"] is None
        assert body["source"]  == "unknown"
        assert body["geoip_unavailable_reason"]
    finally:
        cleanup_dishka()


def test_me_country_with_mock_service_returns_country():
    """When the IP-to-country service yields a country, the endpoint
    surfaces it. Mock the service entirely so we don't depend on
    a real GeoIP DB in CI."""
    fake = MagicMock()
    fake.available = True
    fake.unavailable_reason = None
    fake.lookup = MagicMock(return_value="DEU")
    client = make_test_client(ip_to_country=fake)
    try:
        r = client.get(
            "/euro-tracker/me/country",
            headers={"X-Forwarded-For": "5.6.7.8"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["country"] == "DEU"
        assert body["source"]  == "geoip"
        # Lookup was given the IP from XFF (not the test client's
        # 127.0.0.1).
        fake.lookup.assert_called_once_with("5.6.7.8")
    finally:
        cleanup_dishka()


def test_recommendations_are_ranked_once_per_country_while_cached(monkeypatch):
    """Each list ranks every contract in the country (seconds to a minute on
    prod). The rankings are kept per country and size; the reader's language
    only changes the names, so it shares the ranking."""
    from src.api.routers import euro_tracker  # pylint: disable=import-outside-toplevel
    monkeypatch.setenv("RECOMMENDATIONS_CACHE_SECONDS", "3600")
    euro_tracker._recommendations.clear()  # pylint: disable=protected-access
    rec = _mock_recs(companies=[{"id": "c1"}], authorities=[{"id": "a1"}])
    client = make_test_client(recommendations_source=rec)
    try:
        for _ in range(3):
            r = client.get("/euro-tracker/recommendations?country=prt")
            assert r.status_code == 200
            assert r.json()["companies"] == [{"id": "c1"}]
        assert rec.top_companies_in_country.call_count == 1
        assert rec.top_authorities_in_country.call_count == 1
        # Another country or size: its own ranking. Another language: the same.
        client.get("/euro-tracker/recommendations?country=ESP")
        client.get("/euro-tracker/recommendations?country=PRT&limit=5")
        client.get("/euro-tracker/recommendations?country=PRT&lang=pt")
        assert rec.top_companies_in_country.call_count == 3
        assert rec.top_authorities_in_country.call_count == 3
        # ...but every answer is localised for its own reader.
        assert rec.localise_authorities.call_args.args[1] == "pt"
    finally:
        euro_tracker._recommendations.clear()  # pylint: disable=protected-access
        cleanup_dishka()


def test_recommendations_failures_are_not_kept(monkeypatch):
    from src.api.routers import euro_tracker  # pylint: disable=import-outside-toplevel
    monkeypatch.setenv("RECOMMENDATIONS_CACHE_SECONDS", "3600")
    euro_tracker._recommendations.clear()  # pylint: disable=protected-access
    rec = _mock_recs()
    rec.top_companies_in_country.side_effect = [RuntimeError("neo4j down"), [{"id": "c1"}]]
    client = make_test_client(recommendations_source=rec)
    try:
        with pytest.raises(RuntimeError):   # the test client re-raises it
            client.get("/euro-tracker/recommendations?country=DEU")
        second = client.get("/euro-tracker/recommendations?country=DEU")
        assert second.status_code == 200
        assert second.json()["companies"] == [{"id": "c1"}]
    finally:
        euro_tracker._recommendations.clear()  # pylint: disable=protected-access
        cleanup_dishka()
