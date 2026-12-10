"""Graph Person Source — the people national company registers name.

People are :Person nodes keyed by gmr_id (Zucman Z2, the owner's decision of
2026-11-25: registers load their people). A person DIRECTS a company (a
board seat: role, dates, current) or OWNS shares in one (a register's count,
value, currency and dates; an AMF declaration's percentages of capital and
votes, as of a date); the dates are the relationship's valid_from / valid_to.

What a register publishes to identify a person -- Latvia's masked personal
code, a birth date -- stays in the graph for telling namesakes apart and is
never served here.
"""
from __future__ import annotations

import logging

from ...analysis.person_data_source import PersonDataSource
from .neo4j_client import Neo4jClient

logger = logging.getLogger(__name__)

#: The node fields a reader is shown. Not id_number, not birth_date.
PUBLIC_FIELDS = ("gmr_id", "name", "first_name", "last_name", "aliases", "nationality",
                 "country", "source_dataset")

#: Board seats and shareholdings at most, per person (a nominee director can
#: hold hundreds).
ROLE_LIMIT = 500


class GraphPersonSource(PersonDataSource):
    """Production person data source backed by Neo4j."""

    def __init__(self, neo4j_client: Neo4jClient) -> None:
        self._neo4j = neo4j_client

    def get_company_directors(
        self, gmr_id: str, include_former: bool = False,
    ) -> list[dict]:
        """The people on a company's board (current ones only by default)."""
        where = "" if include_former else "AND coalesce(r.current, r.valid_to IS NULL) "
        with self._neo4j.session() as session:
            rows = session.run(
                "MATCH (p:Person)-[r:DIRECTS]->(c:Company|InvestmentFund {gmr_id: $gid}) "
                f"WHERE true {where}"
                "RETURN p.gmr_id AS person_id, "
                "  p.name AS name, p.first_name AS first_name, "
                "  p.last_name AS last_name, p.nationality AS nationality, "
                "  r.role AS role, r.valid_from AS start_date, "
                "  r.valid_to AS end_date, r.current AS current, "
                "  r.source_dataset AS source_dataset "
                "ORDER BY r.current DESC, r.valid_from DESC LIMIT 200",
                gid=gmr_id,
            ).data()
        return rows

    def get_person(self, gmr_id: str) -> dict | None:
        """A person's public fields, or None."""
        with self._neo4j.session() as session:
            row = session.run(
                "MATCH (p:Person {gmr_id: $pid}) RETURN p {.*} AS p", pid=gmr_id,
            ).single()
        if not row or not row["p"]:
            return None
        return {k: row["p"][k] for k in PUBLIC_FIELDS if row["p"].get(k) is not None}

    def get_person_roles(self, person_id: str) -> list[dict]:
        """A person's board seats and shareholdings, current first."""
        with self._neo4j.session() as session:
            rows = session.run(
                "MATCH (p:Person {gmr_id: $pid})-[r:DIRECTS|OWNS]->(c) "
                "WHERE c:Company OR c:InvestmentFund "
                "RETURN CASE type(r) WHEN 'DIRECTS' THEN 'director' ELSE 'owner' END AS kind, "
                "  c.gmr_id AS gmr_id, c.name AS company_name, c.country AS country, "
                "  r.role AS role, r.shares_count AS shares_count, "
                "  r.shares_value AS shares_value, r.shares_currency AS shares_currency, "
                "  r.percentage AS percentage, "
                # The canonical ownership vocabulary (docs/ownership-model.md),
                # whichever source wrote the edge: AMF's declared stakes carry
                # pct_capital / pct_votes / shares / votes / as_of.
                "  coalesce(r.pct_capital, r.percentage) AS pct_capital, "
                "  r.pct_votes AS pct_votes, coalesce(r.shares, r.shares_count) AS shares, "
                "  r.votes AS votes, toString(r.as_of) AS as_of, r.notice AS notice, "
                "  toString(r.valid_from) AS start_date, "
                "  toString(r.valid_to) AS end_date, "
                "  coalesce(r.current, r.valid_to IS NULL) AS current, "
                "  r.source_dataset AS source_dataset "
                "ORDER BY current DESC, start_date DESC LIMIT $limit",
                pid=person_id, limit=ROLE_LIMIT,
            ).data()
        return rows

    def search_persons(
        self, name: str, limit: int = 10,
    ) -> list[dict]:
        """People whose name starts with ``name`` (index-backed: the
        name_clean the sink materialises, never a scan of every person)."""
        with self._neo4j.session() as session:
            rows = session.run(
                "MATCH (p:Person) WHERE p.name_clean STARTS WITH apoc.text.clean($q) "
                "WITH p LIMIT $limit "
                "OPTIONAL MATCH (p)-[r:DIRECTS|OWNS]->(c:Company) "
                "RETURN p.gmr_id AS person_id, p.name AS name, p.country AS country, "
                "  collect(DISTINCT c.name)[0..3] AS companies, "
                "  count(DISTINCT c) AS company_count",
                q=name, limit=limit,
            ).data()
        return rows
