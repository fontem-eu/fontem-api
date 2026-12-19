"""The graph's shape, served to whoever has to write a query against it.

The assistant guessed all three of: the relationship direction, the country
code convention, and which companies exist. Two of the three guesses were
wrong or wasteful — a Company->Contract pattern that returns zero rows where
Contract-[:AWARDED_TO]->Company holds 188, and 24 name-by-name searches where
one country filter would do. It then created "Schema probe" queries in the
user's own Studio project, because introspection had no other outlet.

This endpoint is that outlet. It is served, not hardcoded, so it cannot rot
when the ontology moves; it is cached because the answer changes on ETL
timescales, not request timescales; and it is annotated as an agent tool so
the assistant can ask for it. The same payload feeds the assistant's system
prompt on models whose context can afford it.
"""
from __future__ import annotations

import time
from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, HTTPException, Query as QueryParam
from neo4j import Query
from neo4j.exceptions import Neo4jError

from src.api.agent_tools import agent_tool
from src.data.graph.neo4j_client import Neo4jClient

router = APIRouter(prefix="/schema", tags=["schema"])

#: The graph changes on ETL cadence (hours), so an answer this expensive to
#: assemble — a query per label and per relationship type — is computed once
#: and reused. Six hours is well inside the staleness a *schema* can afford:
#: labels and edge types change on deploy timescales, only the counts drift.
CACHE_TTL_SECONDS = 6 * 3600

#: How many relationship instances to sample per (label, edge type) when
#: deriving endpoint labels. The labels an edge type leaves from come from
#: the count store first, so every source label is sampled on its own: one
#: sample per edge type (25 edges, until 2026-11) saw only the commonest
#: pair, and the assistant never learned that a Disclosure is FILED_BY its
#: Company because the first 25 FILED_BY edges were a lobbyist's.
_ENDPOINT_SAMPLE = 3

#: A sample that runs longer than this is skipped rather than waited for; the
#: count store already said the pattern exists. The whole pass took 4 s on
#: the shared graph (2026-11-22).
_SAMPLE_TIMEOUT_S = 5.0

#: How many nodes to sample per label for the property-key union.
_KEY_SAMPLE = 5

#: What cannot be derived: the conventions a query has to follow to return
#: anything. Each line here earns its place by having actually burned someone.
CONVENTIONS = (
    "Country codes are ISO-3166 alpha-3 in `country` properties: "
    "'RUS', 'FRA', 'DEU' — never 'RU' or 'Russia'.",
    "Monetary values are EUR in `value_eur` properties; dates are "
    "ISO-8601 strings.",
    "Contracts point at their winners: (Contract)-[:AWARDED_TO]->(Company). "
    "Buyers point at contracts: (Authority)-[:AWARDED]->(Contract). "
    "Company->Contract patterns return nothing.",
    "Contracts come from TED (no `source`) and from national registers "
    "(`source`: 'base-pt' is Portugal's BASE, every Portuguese public contract "
    "since 2012; 'decp-fr' is France's essential procurement data, contracts "
    "above 40,000 EUR since 2018; `contract_key` is '<source>:<id>' and there is "
    "no `ted_notice_id`). A DECP framework's amount is its ceiling "
    "(`is_framework`, `framework_max_value_eur`), not what was bought. A "
    "register contract that duplicates a TED one points at it, "
    "(:Contract)-[:COVERED_BY]->(:Contract), and carries "
    "covered = true. Count or sum contracts once with "
    "`WHERE ct.is_current = true AND NOT coalesce(ct.covered, false)`. Where "
    "the register states the price, the site shows the register's: the TED "
    "contract carries it as register_value_eur (signed) and "
    "register_current_value (after modifications), so sum "
    "`coalesce(ct.register_current_value, ct.current_value, ct.value_eur)`.",
    "LISTED_AS, REPORTED and CATEGORIZED_AS are internal bookkeeping "
    "edges, not analytical relationships.",
    "SAME_AS joins records the consolidator has confirmed are the same "
    "real-world entity, so a question about ALL of an entity's contracts "
    "must traverse it first: MATCH (c:Company {gmr_id: $id}) "
    "CALL apoc.path.subgraphNodes(c, {relationshipFilter: 'SAME_AS', "
    "maxLevel: -1}) YIELD node AS m MATCH (ct:Contract)-[:AWARDED_TO]->(m) "
    "RETURN DISTINCT ct. Counting without it under-reports every merged "
    "entity. SAME_AS_CANDIDATE is NOT the same edge: it is mostly "
    "unreviewed proposals and must never be traversed as identity.",
    "Who owns a company: GLEIF parents are (child)-[:SUBSIDIARY_OF]->(parent); "
    "shareholdings are (owner)-[:OWNS]->(owned), the owner a :Company, :InvestmentFund "
    "or :Person (national registers name their shareholders; France's AMF the holders "
    "of declared stakes in listed companies). Ask both, and traverse SAME_AS first: "
    "the same company often holds an LEI node and a register node. Coverage is per "
    "country, so no owner found does not mean the company has none.",
    "CLIENT_OF and SUPPLIER_OF are retired summary edges; any survivors are "
    "stale. Use the per-contract AWARDED / AWARDED_TO edges, which carry a "
    "time dimension.",
    # The three trade lines below each answer a failure from the first
    # assistant run against the trade data (2026-10-27): 'Import' returning
    # nothing, alpha-2 reporters, an 'EU27' reporter that does not exist,
    # sum() over the monthly arrays, unfiltered scans of every flow timing
    # out, and monthly charts that fell to zero after the newest month.
    "Goods trade: one (TradeFlow) per reporter x partner x HS heading x "
    "flow x year. Filter on its own properties, and always on reporter, "
    "partner or product (indexed; without one a query scans millions of "
    "flows and times out): reporter is an EU member state (alpha-3; there "
    "is no 'EU27' reporter, sum the members), partner is any country "
    "(alpha-3) or a Eurostat code such as QZ, product is the 4-digit HS "
    "heading as a string ('2709' crude oil, '2711' petroleum gas; its first "
    "two digits are the chapter), flow is 'import' or 'export' in lower "
    "case, year is an integer.",
    # Summing a member state's flows over every product reads up to
    # 190,000 of them a year; the totals are that sum, stored.
    "For trade over every product, read (TradeTotal) instead: one per "
    "reporter x partner x flow x year, the same properties and "
    "REPORTED_BY / WITH_PARTNER edges as TradeFlow but no product, and "
    "the sum of its flows. 'Germany's imports from Russia in 2014' is one "
    "TradeTotal; a member state's whole year is a few hundred.",
    "TradeFlow value_eur and quantity_kg are the year's totals; "
    "monthly_value_eur and monthly_quantity_kg are 12-number arrays, index "
    "0 = January, which sum() rejects: total the annual field, or UNWIND "
    "range(0, 11) AS m and sum(f.monthly_value_eur[m]). The newest month "
    "is (:TradeWatermark {id: 'comext-products'}).latest_period, e.g. "
    "'2026-08'; the months after it are zeros, not data, so end a monthly "
    "series there: for '2026-08', WHERE f.year * 12 + m < 2026 * 12 + 8.",
    "Only member states report trade, so a non-member's trade with the EU "
    "is the mirror of theirs: China's exports to the EU are flows with "
    "partner 'CHN' and flow 'import'. Product names: (TradeFlow)-"
    "[:OF_PRODUCT]->(HsCode {code, label}); a heading's chapter is "
    "(HsCode)-[:CHILD_OF]->(HsCode).",
    # The history from 1988 changes who reports and what partners are
    # called; a sum across years that ignores it shows breaks that are
    # not trade.
    "Trade years run from 1988. Reporters are the members of the time "
    "until 1998 (BEL includes Luxembourg; DEU is West Germany until 1990), "
    "all 27 of today's members from 1999, and GBR until 2020: for the EU "
    "over time, sum only today's 27 (reporter <> 'GBR'), and note the "
    "jump in 1999. The Soviet Union is partner 'SUN' until 1992, then "
    "'RUS'; other former partners: 'DDR', 'CSK', 'YUG', 'SCG'.",
    # The money that is not a contract. A Disclosure's figures are
    # detail_* properties, not value_eur, and the model looked for value_eur.
    "Public money other than contracts is a (Disclosure {system}) "
    "-[:FILED_BY]->(Company), its figures in detail_* properties: system "
    "'eu-rrf' is the EU Recovery Fund's 100 largest recipients per member "
    "state (amount in detail_amount_eur, country in detail_country, "
    "export date in detail_snapshot_date); 'eu-cohesion' is a Kohesio "
    "cohesion beneficiary. Both reach their fund as (Disclosure)"
    "-[:UNDER_PROGRAMME]->(Programme)-[:FINANCED_BY]->(Fund {label}); "
    "the RRF fund is labelled 'Recovery and Resilience Facility'.",
    "The European Parliament's plenary since July 2021: (Speech)-[:SPOKEN_BY]->"
    "(Politician), (Speech)-[:MADE_IN]->(Debate)-[:ABOUT]->"
    "(LegislativeProcedure)-[:PRODUCED]->(LegalAct), and (ParliamentVote)"
    "-[:ABOUT]->(LegislativeProcedure). A politician has `group` (European "
    "political group), `party` (national party), `country` (alpha-3) and "
    "is_member (false for commissioners and ministers); these are not "
    ":Person nodes. Leave out s.kind = 'chair', the President running the "
    "sitting, when asked what someone said, and take d.kind = "
    "'PLENARY_DEBATE' for debates. Filter on sitting_date, 'YYYY-MM-DD', "
    "which is indexed.",
    "A speech's `text` is in its `language`; `text_en` is the Parliament's "
    "English translation, usually a machine's (text_en_origin). Quote the "
    "original and say when you translate.",
    "How members voted is three lists of person_id on the vote: voters_for, "
    "voters_against, voters_abstention. A final vote (`final` = true, the vote "
    "on the whole text) is also an edge: (Politician)-[:VOTED {position: "
    "'for'|'against'|'abstention'}]->(ParliamentVote), so 'how did X vote on "
    "Y' is a MATCH. Nine in ten votes are on amendments and have no edges: for "
    "one of those use WHERE p.person_id IN v.voters_for. Only roll calls are "
    "recorded, so no vote found does not mean absent. Never read the lists "
    "over all votes: filter on final and sitting_date or on the procedure first.",
)

#: What a relationship type means, where its name alone would mislead. The
#: types and their endpoints are derived live; these say what a match is
#: evidence of. A type without an entry is described by its name.
RELATIONSHIP_NOTES: dict[str, str] = {
    "COVERED_BY": (
        "A national register's contract (Portugal's BASE, France's DECP) that is the same "
        "contract as a TED award: (register)-[:COVERED_BY]->(ted). Several register "
        "contracts (the lots) may point at one TED contract (the procedure). The register "
        "contract carries covered = true; count the TED one, which carries the BASE "
        "contracts' summed price as register_value_eur / register_current_value (DECP's "
        "only where TED states no value it trusts)."),
    "COVERED_BY_CANDIDATE": (
        "A proposed COVERED_BY awaiting review (status 'pending' / 'declined'). Never "
        "treat it as the same contract; until declined, the register contract is kept out "
        "of totals so an uncertain pair does not count twice."),
    "INVITED_TO": (
        "A firm a buyer invited to tender (Portugal's BASE prior consultation): "
        "(company)-[:INVITED_TO]->(contract). An invitation, not a bid nor an award: a "
        "firm that won also has AWARDED_TO. Never count it as a supplier's contract."),
    "SUBCONTRACTOR_ON": (
        "A subcontractor named in a contract modification (Portugal's BASE): "
        "(company)-[:SUBCONTRACTOR_ON]->(contract). Not the contract's winner."),
    "SUBSIDIARY_OF": (
        "Accounting consolidation reported to GLEIF: (child)-[:SUBSIDIARY_OF]->(parent), "
        "consolidation_type 'direct' or 'ultimate'. Only companies with an LEI."),
    "OWNS": (
        "A company, fund or person holds shares in a company: (owner)-[:OWNS]->(owned). "
        "source_dataset says who states it: a national register (lv_business_register: "
        "role, shares_count, shares_value, shares_currency, percentage when given, "
        "valid_from; inpi-rne, France: partners of civil companies and partnerships, "
        "role only, never a percentage) or AMF's threshold declarations "
        "(amf-bdif: pct_capital, pct_votes, "
        "shares, votes, as_of, notice, current). Read a stake as "
        "coalesce(r.pct_capital, r.percentage) and coalesce(r.shares, r.shares_count); "
        "docs/ownership-model.md is the vocabulary new sources write."),
    "CONTROLS": (
        "Control not stated as share ownership (voting agreements, appointment rights): "
        "(controller)-[:CONTROLS]->(controlled), from a national register."),
    "DIRECTOR_OF": (
        "A company holds a board or management seat in another, per a national register: "
        "(company)-[:DIRECTOR_OF]->(company), with role and valid_from. A person's seat "
        "is DIRECTS."),
    "DIRECTS": (
        "A person holds a board or management seat in a company, per a national register: "
        "(:Person)-[:DIRECTS]->(company), with role, valid_from, valid_to and current."),
    "SPOKEN_BY": (
        "Who said a speech in the European Parliament: (:Speech)-[:SPOKEN_BY]->(:Politician)."),
    "MADE_IN": (
        "The plenary agenda item a speech was made under: (:Speech)-[:MADE_IN]->(:Debate)."),
    "PRODUCED": (
        "The law a European Parliament procedure ended in: "
        "(:LegislativeProcedure)-[:PRODUCED]->(:LegalAct). None yet is normal: law is "
        "published months after the vote, and a resolution produces none."),
    "CLASSIFIED_AS": (
        "What a contract buys, as its main CPV code: (:Contract)-[:CLASSIFIED_AS]->(:Cpv "
        "{code, label}); a code's broader code is (:Cpv)-[:CHILD_OF]->(:Cpv)."),
    "PERFORMED_IN": (
        "Where a contract is carried out, as its buyer states it: (:Contract)-[:PERFORMED_IN]"
        "->(:NUTSRegion). Not the buyer's or the winner's address (those are LOCATED_IN); "
        "a contract naming only a country, or an older NUTS code, has none."),
    "TRADED_ON": (
        "The trading venue a listing is on, by MIC: (:Listing)-[:TRADED_ON]->(:Venue)."),
    "OPERATED_BY": (
        "The company that operates a trading venue, by the operator's LEI in ISO 10383: "
        "(:Venue)-[:OPERATED_BY]->(:Company)."),
    "VOTED": (
        "How a member voted in a final vote of the European Parliament (on the whole text): "
        "(:Politician)-[:VOTED {position, corrected_to}]->(:ParliamentVote). corrected_to is "
        "the side the member asked to be recorded afterwards; the official result stays "
        "position. Votes on amendments are not edges."),
    "FOLLOWS": (
        "An EU act or Parliament procedure a registered lobbyist names, by number, among "
        "the files it follows (EU Transparency Register): (:Lobbyist)-[:FOLLOWS]->"
        "(:LegalAct|:LegislativeProcedure). What it declares an interest in, not a meeting "
        "nor a position; a lobbyist naming a file only in words has no edge."),
    "DESIGNATED_BY": (
        "The act that put a person or entity on the EU's sanctions list, from its legal "
        "basis: (:SanctionedEntity)-[:DESIGNATED_BY]->(:LegalAct)."),
    "CONCERNS": (
        "The country a sanctions regime or listing is about: (:SanctionsRegime|"
        ":SanctionedEntity)-[:CONCERNS]->(:Country). For a listing it is the programme's "
        "country (UKR, IRN, SYR...), not the person's nationality; thematic programmes "
        "(terrorism, human rights, cyber) concern none."),
    "REPRESENTATIVE_OF": (
        "A company acts as registered agent or representative of another, per a "
        "national register or leak dataset: (agent)-[:REPRESENTATIVE_OF]->(client). "
        "Not lobbying: lobbyist clients are REPRESENTS."),
}

_cache: dict = {"at": 0.0, "payload": None}


def _narrowest(node_labels: list[str], counts: dict[str, int]) -> str:
    """The label that says what a node is: the one held by fewest nodes.

    Taxonomy nodes carry a shared base label first — a Country is
    ['TaxonomyCode', 'Country'] — so the first label named every trade and
    classification edge `->(TaxonomyCode)`, which tells a query writer
    nothing about what to MATCH. A base label always counts at least as many
    nodes as any label it is shared with, so the smallest count is the
    specific one.
    """
    if not node_labels:
        return "?"
    return min(node_labels, key=lambda label: counts.get(label, 0))


def _endpoint_pairs(session, rel: str, labels: list[str],
                    counts: dict[str, int]) -> set[tuple[str, str]]:
    """Every (from, to) label pair the edge type connects, named narrowest.

    The count store says, in O(1), which labels the edge type leaves from.
    Each of those is sampled twice: any node, and nodes carrying only that
    label. The second matters where most nodes of a label also carry a
    narrower one: 280k Disclosures are also CohesionProject or Lobbyist,
    and the 2,678 Recovery Fund disclosures that are only Disclosure never
    came up in a sample of the label.
    """
    pairs: set[tuple[str, str]] = set()
    for label in labels:
        row = session.run(
            f"MATCH (a:`{label}`)-[:`{rel}`]->() RETURN count(*) AS c").single()
        if not row or not row["c"]:
            continue
        for only in ("", "WHERE size(labels(a)) = 1 "):
            query = (f"MATCH (a:`{label}`)-[:`{rel}`]->(b) {only}"
                     f"RETURN labels(a) AS f, labels(b) AS t LIMIT {_ENDPOINT_SAMPLE}")
            try:
                for sample in session.run(Query(query, timeout=_SAMPLE_TIMEOUT_S)):
                    pairs.add((_narrowest(sample["f"], counts),
                               _narrowest(sample["t"], counts)))
            except Neo4jError:
                continue  # too slow to sample; the pattern exists, the pair is unnamed
    return pairs


def _relationships(session, rel_types: list[str], labels: list[str],
                   counts: dict[str, int]) -> list[dict]:
    """One entry per (from, to) pattern of each edge type, with its note."""
    relationships = []
    for rel in rel_types:
        count = session.run(
            f"MATCH ()-[r:`{rel}`]->() RETURN count(r) AS c"
        ).single()["c"]
        for f, t in sorted(_endpoint_pairs(session, rel, labels, counts)):
            entry = {
                "pattern": f"({f})-[:{rel}]->({t})",
                "type": rel, "from": f, "to": t, "count": count,
            }
            if rel in RELATIONSHIP_NOTES:
                entry["description"] = RELATIONSHIP_NOTES[rel]
            relationships.append(entry)
    return relationships


def _derive(client: Neo4jClient) -> dict:
    """One pass over the graph's metadata, all queries bounded.

    Counts come from Neo4j's count store (O(1)); label pairs and property
    keys come from LIMIT-bounded samples. Nothing here scans an edge type in
    full — that is exactly the mistake this endpoint exists to prevent.
    """
    with client.session() as session:
        labels = [r["label"] for r in session.run(
            "CALL db.labels() YIELD label RETURN label ORDER BY label")]
        rel_types = [r["relationshipType"] for r in session.run(
            "CALL db.relationshipTypes() YIELD relationshipType "
            "RETURN relationshipType ORDER BY relationshipType")]

        nodes = []
        for label in labels:
            count = session.run(
                f"MATCH (n:`{label}`) RETURN count(n) AS c").single()["c"]
            keys: set[str] = set()
            for row in session.run(
                    f"MATCH (n:`{label}`) RETURN keys(n) AS k "
                    f"LIMIT {_KEY_SAMPLE}"):
                keys.update(row["k"])
            # Capped: the inventory exists for orientation, and an
            # exhaustive property list is bulk that pushes everything
            # after it toward whatever cap a consumer applies.
            nodes.append({"label": label, "count": count,
                          "keys": sorted(keys)[:12]})

        counts = {n["label"]: n["count"] for n in nodes}
        relationships = _relationships(session, rel_types, labels, counts)

    # Order is prompt design. Models weight what comes first, and the
    # first contrast run proved it the hard way: a 30B called this tool,
    # received the conventions at the tail of a JSON wall, and still wrote
    # 'RU' with invented relationship types. Conventions lead; every
    # relationship carries a copy-pastable pattern with the arrow in it;
    # the label/property inventory comes last, where truncation — if a
    # cap ever shrinks — eats the least load-bearing part.
    return {
        "conventions": list(CONVENTIONS),
        "relationships": relationships,
        "node_labels": nodes,
    }


@router.get(
    "/graph",
    responses={503: {"description": "The graph store did not answer; "
                                    "retry after a moment."}},
    openapi_extra=agent_tool(
        name="get_schema",
        when=(
            "you need a record type's properties, its links WITH their direction, "
            "and the query conventions (country code format, value units) before "
            "writing a graph query. Name the record types you need in `labels` "
            "(e.g. 'Politician,ParliamentVote'): the whole schema is long"
        ),
        group="docs",
        core=True,
    ),
)
@inject
async def graph_schema(
    client: FromDishka[Neo4jClient],
    labels: Annotated[str | None, QueryParam(
        max_length=500,
        description="Record types to describe, comma-separated; all when absent")] = None,
) -> dict:
    """The live graph schema, cached server-side; with `labels`, only those
    record types, the links that touch them and the conventions about them."""
    payload = _whole(client)
    wanted = {w.strip() for w in (labels or "").split(",") if w.strip()}
    return schema_of(payload, wanted) if wanted else payload


def schema_of(payload: dict, wanted: set[str]) -> dict:
    """The schema cut to some record types. A convention naming no record type
    at all (country codes, units) is about every query and stays."""
    known = {n["label"] for n in payload.get("node_labels", [])}
    asked = {label for label in known if label.lower() in {w.lower() for w in wanted}}

    def names(text: str) -> set[str]:
        return {label for label in known if label in text}
    return {
        "conventions": [c for c in payload.get("conventions", [])
                        if not names(c) or names(c) & asked],
        "relationships": [r for r in payload.get("relationships", [])
                          if r.get("from") in asked or r.get("to") in asked],
        "node_labels": [n for n in payload.get("node_labels", []) if n["label"] in asked],
        "unknown": sorted(w for w in wanted if w.lower() not in {a.lower() for a in asked}),
        "cached_at": payload.get("cached_at"),
    }


def _whole(client: Neo4jClient) -> dict:
    """The whole schema, derived at most once per CACHE_TTL_SECONDS."""
    now = time.time()
    if _cache["payload"] is not None and now - _cache["at"] < CACHE_TTL_SECONDS:
        return _cache["payload"]
    try:
        payload = _derive(client)
    except Exception as exc:  # pylint: disable=broad-except
        # A stale schema beats no schema: keep serving the previous payload
        # past its TTL rather than failing the caller on a graph hiccup.
        if _cache["payload"] is not None:
            return _cache["payload"]
        raise HTTPException(
            status_code=503,
            detail=f"graph store unavailable: {exc}") from exc
    payload["cached_at"] = now
    _cache["payload"] = payload
    _cache["at"] = now
    return payload
