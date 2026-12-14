"""Dishka dependency injection providers for the GMR ETL API.

All data sources are APP-scoped singletons sharing a single Neo4jClient.
No per-request scoping is needed — the Neo4j driver manages its own
connection pool internally.
"""
# Each @provide here imports the concrete GraphXSource *inside* the factory:
# this keeps `from src.api.di import resolve_company_id` cheap (a number of
# tests do this) and avoids loading the heavy Neo4j adapters during the
# pre-fork import phase of uvicorn. The recommendations_source and
# ip_to_country forward-ref-then-import dance is the standard dishka pattern
# for breaking a circular import.
# pylint: disable=import-outside-toplevel,redefined-outer-name,reimported
from __future__ import annotations

import os
import re

from dishka import Provider, Scope, provide, make_async_container, AsyncContainer

from src.analysis.contract_data_source import ContractDataSource
from src.analysis.data_quality_source import DataQualitySource
from src.analysis.geo_source import GeoSource
from src.analysis.gmr_data_source import FinancialDataSource
from src.analysis.person_data_source import PersonDataSource
from src.data.graph.graph_parliament_source import GraphParliamentSource
from src.api.listed_companies import ListedCompanies
from src.data.graph.neo4j_client import Neo4jClient
from src.data.graph.graph_recommendations_source import GraphRecommendationsSource
from src.data.linguistics.client import LinguisticsClient
from src.data.sparql.virtuoso_client import VirtuosoClient
from src.atlas_api.sources.fontem_stats import FontemStatsSource
from src.search.datasets import DatasetsEngine
from src.search.graph import GraphEngine
from src.search.service import SearchService
from src.data.sparql.wikidata_mirror import WikidataMirror
from src.services.ip_to_country import IpToCountryService


_UUID_RE = re.compile(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$',
    re.IGNORECASE,
)


class Neo4jProvider(Provider):
    """Single Neo4jClient shared by all data sources."""

    @provide(scope=Scope.APP)
    def neo4j_client(self) -> Neo4jClient:
        return Neo4jClient(
            uri=os.environ.get("NEO4J_URI"),
            user=os.environ.get("NEO4J_USER"),
            password=os.environ.get("NEO4J_PASSWORD"),
        )


class VirtuosoProvider(Provider):
    """Optional read-only SPARQL client for Virtuoso. Returns
    None when VIRTUOSO_SPARQL_URL is unset — callers (data-
    quality source today, future cross-store joins) handle the
    missing-client case as ‘feature unavailable’ rather than a
    boot-time failure.
    """

    @provide(scope=Scope.APP)
    def virtuoso_client(self) -> VirtuosoClient | None:
        return VirtuosoClient.from_env()


class WikidataProvider(Provider):
    """Read-only reader of the Wikidata mirror. Always built: the mirror
    lives in prod Virtuoso and every environment reads it there
    (WIKIDATA_SPARQL_URL overrides). App scope, so its cache is shared."""

    @provide(scope=Scope.APP)
    def wikidata_mirror(self) -> WikidataMirror | None:
        return WikidataMirror.from_env()


class LinguisticsProvider(Provider):
    """Optional keyword-extraction client. None when LINGUISTICS_URL is
    unset — search degrades to naive tokenization instead of failing."""

    @provide(scope=Scope.APP)
    def linguistics_client(self) -> LinguisticsClient | None:
        return LinguisticsClient.from_env()


class ListedCompaniesProvider(Provider):
    """The in-memory directory the header search reads listed companies from.

    One per process, filled by the refresh thread the app starts (see
    src/api/app.py) and empty until its first load, when /search falls back
    to the graph."""

    @provide(scope=Scope.APP)
    def listed_companies(self) -> ListedCompanies:
        return ListedCompanies()


class SearchProvider(Provider):
    """The search over every store (src/search). Built everywhere, asked only
    where SEARCH_ENGINE says so (graph_schema.searches_stores)."""

    @provide(scope=Scope.APP)
    def search_service(self, neo4j: Neo4jClient) -> SearchService:
        stats = FontemStatsSource(os.environ.get("STATS_DATABASE_URL"))
        return SearchService(
            graph=GraphEngine(neo4j),
            datasets=DatasetsEngine(stats.list_datasets if stats.configured else None),
        )


class DataSourceProvider(Provider):
    """All data source singletons, sharing the single Neo4jClient."""

    @provide(scope=Scope.APP)
    def financial_data_source(self, neo4j: Neo4jClient) -> FinancialDataSource:
        from src.data.graph.graph_data_source import GraphDataSource
        return GraphDataSource(
            neo4j_client=neo4j,
            price_data_dir=os.environ.get("GMR_PRICE_DATA_DIR", "/edgar-data/prices"),
            edgar_data_dir=os.environ.get("GMR_EDGAR_LOCAL_DATA_DIR", "/edgar-data/full"),
            esef_data_dir=os.environ.get("GMR_ESEF_DATA_DIR", "/esef-data/esef"),
        )

    @provide(scope=Scope.APP)
    def contract_data_source(self, neo4j: Neo4jClient) -> ContractDataSource:
        """Contracts come from Neo4j, aggregated across the identity
        class.

        They were served from Virtuoso for a while, to pick up the
        owl:sameAs closure a company page needs — Neo4j held no
        equivalences, so a page showed one record's contracts and
        silently omitted its duplicates'. The closure was real; the
        store was the wrong place to get it from. Virtuoso can express
        only ONE winner per contract (fontem:awardedTo is single-valued,
        122,863 triples over 122,863 subjects) against Neo4j's 190,123
        AWARDED_TO edges, so serving a company page from the triple
        store lost 41% of company-contract pairs — a bigger hole than
        the one it filled.

        Identity is back in Neo4j as :SAME_AS (fontem-neo4j-sink#148)
        and GraphContractSource resolves the class with
        apoc.path.subgraphNodes, so both halves come from the store that
        holds the edges. See src/data/graph/identity.py for why that is
        traversal rather than reasoning.
        """
        from src.data.graph.graph_contract_source import GraphContractSource
        return GraphContractSource(neo4j_client=neo4j)

    @provide(scope=Scope.APP)
    def data_quality_source(
        self,
        neo4j: Neo4jClient,
        virtuoso: VirtuosoClient | None,
    ) -> DataQualitySource:
        from src.data.graph.graph_data_quality import GraphDataQualitySource
        return GraphDataQualitySource(
            neo4j_client=neo4j, virtuoso_client=virtuoso,
        )

    @provide(scope=Scope.APP)
    def person_data_source(self, neo4j: Neo4jClient) -> PersonDataSource:
        from src.data.graph.graph_person_source import GraphPersonSource
        return GraphPersonSource(neo4j_client=neo4j)

    @provide(scope=Scope.APP)
    def parliament_source(self, neo4j: Neo4jClient) -> GraphParliamentSource:
        """The European Parliament's debates and votes."""
        return GraphParliamentSource(neo4j_client=neo4j)

    @provide(scope=Scope.APP)
    def geo_source(self, neo4j: Neo4jClient) -> GeoSource:
        from src.data.graph.graph_geo_source import GraphGeoSource
        return GraphGeoSource(neo4j_client=neo4j)

    @provide(scope=Scope.APP)
    def recommendations_source(
        self, neo4j: Neo4jClient,
    ) -> "GraphRecommendationsSource":  # noqa: F821 — forward ref imported below
        from src.data.graph.graph_recommendations_source import (
            GraphRecommendationsSource,
        )
        return GraphRecommendationsSource(neo4j_client=neo4j)

    @provide(scope=Scope.APP)
    def ip_to_country(self) -> "IpToCountryService":  # noqa: F821
        from src.services.ip_to_country import IpToCountryService
        return IpToCountryService()


def normalize_company_id(identifier: str) -> str:
    """A gmr_id as the graph keys it (lowercase); anything else as a ticker
    (uppercase). Upper-casing every identifier matched no company by gmr_id,
    and the company page asks by gmr_id: Mota-Engil's financials said "no
    data" with two filed years in the graph (2026-11-23)."""
    return identifier.lower() if _UUID_RE.match(identifier) else identifier.upper()


def resolve_company_id(identifier: str, neo4j: Neo4jClient) -> dict:
    """Resolve a ticker or gmr_id to company info.

    Accepts the injected Neo4jClient instead of reaching into a global.
    """
    fallback = {"gmr_id": None, "ticker": identifier, "name": None}
    try:
        with neo4j.session() as session:
            if _UUID_RE.match(identifier):
                row = session.run(
                    "MATCH (c:Company {gmr_id: $gid}) "
                    "OPTIONAL MATCH (c)-[:LISTED_AS]->(l:Listing) "
                    "RETURN c.gmr_id AS gmr_id, c.name AS name, "
                    "  l.ticker AS ticker LIMIT 1",
                    gid=identifier,
                ).single()
            else:
                row = session.run(
                    "MATCH (l:Listing {ticker: $t})<-[:LISTED_AS]-(c:Company) "
                    "RETURN c.gmr_id AS gmr_id, c.name AS name, "
                    "  l.ticker AS ticker LIMIT 1",
                    t=identifier.upper(),
                ).single()
            if row:
                return {
                    "gmr_id": row["gmr_id"],
                    "ticker": row["ticker"],
                    "name": row["name"],
                }
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    return fallback


def make_container() -> AsyncContainer:
    """Build the full DI container for the GMR ETL API."""
    return make_async_container(
        Neo4jProvider(), VirtuosoProvider(), WikidataProvider(), LinguisticsProvider(),
        SearchProvider(),
        ListedCompaniesProvider(), DataSourceProvider(),
    )
