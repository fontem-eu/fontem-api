"""EU sanctions regimes and their legal acts, projected from the CELLAR
mirror into Neo4j: the sanctions a country's timeline marks.

Two sources, both published by the EU:

  EU Sanctions Map (European Commission, https://www.sanctionsmap.eu): the
  regimes in force, each with the country it concerns (ISO alpha-2) and
  links to its basic legal acts. Read from the API the map's own page
  uses. It says which acts found a regime and which country the regime
  concerns; nothing else here does.

  The CELLAR mirror (mirror_cellar.py, the Publications Office's metadata
  in its CDM ontology): every act that amends, implements, renews,
  extends or corrects a regime's basic acts, with its date, entry into
  force, type and author, through CDM's own links between acts.

Run daily after the mirror and the legal-act spine (materialize_legal_acts),
writing Neo4j directly like the spine: a projection rebuildable at any
time.

    python -m src.etl.legislative.sanctions_regimes

What it writes:

  (:SanctionsRegime {regime_id})-[:CONCERNS]->(:Country {code})
  (:SanctionsRegime)-[:ESTABLISHED_BY]->(:LegalAct)       basic acts
  (:LegalAct)-[:AMENDS|BASED_ON|EXTENDS_VALIDITY_OF|EXTENDS_APPLICATION_OF
              |CORRECTS]->(:LegalAct)                      from CDM

The basic acts come from the map's links to consolidated texts: a
consolidated CELEX (02014R0833-20260724) or a dated ELI
(.../eli/reg/2017/2063/2025-12-17) names the act it consolidates. Its
links to amendments "not yet included in the consolidated legal act" are
left to CDM, which links every amendment to the act it amends.
"""
from __future__ import annotations

import logging
import os
import re
import sys
from datetime import date
from urllib.parse import unquote

import httpx
from neo4j import GraphDatabase

from src.etl.data_description import DataDescription
from src.etl.legislative.materialize_legal_acts import MIRROR_GRAPH, doc_type, sparql
from src.services.location_service import LocationService

DESCRIPTION = DataDescription(
    producer="sanctions_regimes",
    label="EU Sanctions Regimes",
    theme="influence",
    summary=("The EU's sanctions regimes, the country each concerns, and every "
             "legal act that set up or changed one."),
    entities=("SanctionsRegime", "LegalAct", "Country"),
    coverage=(
        "The regimes the EU Sanctions Map lists as in force, with the "
        "country each concerns, joined to every act CELLAR links to their "
        "founding acts: amendments, implementing acts (listings), renewals "
        "and corrections. Regimes lifted before the map was read are not "
        "included."
    ),
    upstream="European Commission (EU Sanctions Map); Publications Office (CELLAR)",
    update_freq="daily",
    answers=(
        "When the EU adopted each package of sanctions on Russia",
        "Which EU sanctions regimes concern a country",
    ),
    use=(
        "The EU sanctions marked on country timelines, grouped by regime and "
        "day, each act linked to EUR-Lex. The map's regimes are read daily "
        "and joined to their acts in the CELLAR mirror, written straight "
        "into the graph."
    ),
    references=(
        {
            "name": "EU Sanctions Map",
            "publisher": ("European Commission (DG FISMA); created by the Estonian Presidency "
                          "of the Council of the EU in 2017"),
            "url": "https://www.sanctionsmap.eu/",
            "licence": ("European Commission reuse notice (Decision 2011/833/EU), as catalogued"
                        " on data.europa.eu"),
            "licence_url": "https://eur-lex.europa.eu/eli/dec/2011/833/oj",
        },
        {
            "name": "CELLAR SPARQL endpoint (EU law and publications, EUR-Lex)",
            "publisher": "Publications Office of the European Union",
            "url": "https://publications.europa.eu/webapi/rdf/sparql",
            "licence": ("EUR-Lex metadata dedicated to the public domain (CC0 1.0); legal "
                        "documents reusable under Commission Decision 2011/833/EU"),
            "licence_url": "https://eur-lex.europa.eu/content/legal-notice/legal-notice.html",
        },
    ),
)

logger = logging.getLogger(__name__)

SANCTIONS_MAP_API = "https://www.sanctionsmap.eu/api/v1/regime"
#: A regime's page on the map (its router uses hash URLs).
SANCTIONS_MAP_PAGE = "https://www.sanctionsmap.eu/#/main/details/{id}"

# CELEX:02014R0833-20260724 (consolidated) or CELEX:32014R0833 (the act).
_CELEX = re.compile(r"CELEX:([03])(\d{4}[A-Z]{1,2}\d{4})(-\d{8})?(R?)")
# http://data.europa.eu/eli/reg/2017/2063/2025-12-17, or .../oj for the act.
_ELI = re.compile(
    r"data\.europa\.eu/eli/([a-z_]+)/(\d{4})/([0-9]+(?:\(\d+\))?)/(\d{4}-\d{2}-\d{2}|oj)")

#: CDM links from an act to the act it acts on, and the edge each becomes.
#: Among the acts that amend a regime's decision, a renewal also carries
#: extends_validity_of (all 22 of Decision 2014/512's).
RELATIONS = {
    "resource_legal_amends_resource_legal": "AMENDS",
    "resource_legal_based_on_resource_legal": "BASED_ON",
    "resource_legal_extends_validity_of_resource_legal": "EXTENDS_VALIDITY_OF",
    "resource_legal_extends_application_resource_legal": "EXTENDS_APPLICATION_OF",
    "resource_legal_corrects_resource_legal": "CORRECTS",
}

_ACT_DETAILS = """
  OPTIONAL {{ ?a cdm:work_date_document ?d }}
  OPTIONAL {{ ?a cdm:resource_legal_date_entry-into-force ?eif }}
  OPTIONAL {{ ?a cdm:work_has_resource-type ?rt }}
  OPTIONAL {{ ?a cdm:work_created_by_agent ?ag }}
  OPTIONAL {{ ?a cdm:resource_legal_eli ?eli }}
  OPTIONAL {{
    ?xe cdm:expression_belongs_to_work ?a ;
        cdm:expression_uses_language
          <http://publications.europa.eu/resource/authority/language/ENG> ;
        cdm:expression_title ?t .
  }}"""

_ACT_COLUMNS = """(SAMPLE(STR(?d)) AS ?date) (SAMPLE(STR(?eif)) AS ?in_force_from)
       (SAMPLE(STR(?rt)) AS ?rtype) (SAMPLE(STR(?ag)) AS ?author)
       (SAMPLE(STR(?eli)) AS ?eli) (SAMPLE(?t) AS ?title)"""

# Typed VALUES, as in materialize_legal_acts: a STR() filter instead
# defeats Virtuoso's index.
_ELI_QUERY = """
PREFIX cdm: <http://publications.europa.eu/ontology/cdm#>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
SELECT (STR(?e) AS ?eli) (STR(?cx) AS ?celex)
WHERE {{ GRAPH <{graph}> {{
  VALUES ?e {{ {values} }}
  ?w cdm:resource_legal_eli ?e ; cdm:resource_legal_id_celex ?cx .
}} }}
"""

_BASIC_QUERY = """
PREFIX cdm: <http://publications.europa.eu/ontology/cdm#>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
SELECT (STR(?cx) AS ?celex) """ + _ACT_COLUMNS + """
WHERE {{ GRAPH <{graph}> {{
  VALUES ?cx {{ {values} }}
  ?a cdm:resource_legal_id_celex ?cx .""" + _ACT_DETAILS + """
}} }}
GROUP BY ?cx
"""

_LINKED_QUERY = """
PREFIX cdm: <http://publications.europa.eu/ontology/cdm#>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
SELECT (STR(?bcx) AS ?target) (STR(?p) AS ?relation) (STR(?acx) AS ?celex)
       """ + _ACT_COLUMNS + """
WHERE {{ GRAPH <{graph}> {{
  VALUES ?bcx {{ {values} }}
  VALUES ?p {{ {relations} }}
  ?b cdm:resource_legal_id_celex ?bcx .
  ?a ?p ?b ; cdm:resource_legal_id_celex ?acx .""" + _ACT_DETAILS + """
}} }}
GROUP BY ?bcx ?p ?acx
"""


def _basic_ref(url: str, basic: bool) -> tuple[str, str] | None:
    """('celex', ...) or ('eli', ...) for a link to a basic act, else None.
    ``basic`` is whether the map labels the link a basic legal act."""
    if m := _CELEX.search(url):
        sector, body, consolidated, corrigendum = m.groups()
        if not corrigendum and (sector == "0" and consolidated or basic):
            return "celex", "3" + body
    elif m := _ELI.search(url):
        kind, year, number, version = m.groups()
        if version != "oj" or basic:
            return "eli", f"http://data.europa.eu/eli/{kind}/{year}/{number}/oj"
    return None


def basic_act_refs(regime: dict) -> tuple[set[str], set[str]]:
    """CELEX numbers and ELIs of a regime's basic acts, read from the map's
    links to their consolidated texts. A corrigendum (CELEX ending R) and
    an amendment the map links to directly are not basic acts."""
    refs: dict[str, set[str]] = {"celex": set(), "eli": set()}
    for act in (regime.get("legal_acts") or {}).get("data") or []:
        ref = _basic_ref(unquote(act.get("url") or ""),
                         "basic legal act" in (act.get("number") or "").lower())
        if ref:
            refs[ref[0]].add(ref[1])
    return refs["celex"], refs["eli"]


def _typed(values, xsd_type: str) -> str:
    return " ".join(f'"{v}"^^xsd:{xsd_type}' for v in sorted(values))


def _tail(uri: str | None) -> str | None:
    """The code at the end of an authority URI ('.../resource-type/REG')."""
    return uri.rsplit("/", 1)[-1] if uri else None


def _act_props(row: dict) -> dict:
    return {
        "celex": row["celex"],
        "date_document": row.get("date"),
        "date_entry_into_force": row.get("in_force_from"),
        "resource_type": _tail(row.get("rtype")),
        "author": _tail(row.get("author")),
        "eli": row.get("eli"),
        "title_en": row.get("title"),
        "doc_type": doc_type(row["celex"]),
    }


def regime_props(regime: dict, retrieved: str) -> dict:
    country = ((regime.get("country") or {}).get("data") or {}).get("code")
    return {
        "regime_id": int(regime["id"]),
        "title": regime.get("specification"),
        "acronym": regime.get("acronym"),
        "country": LocationService.alpha2_to_alpha3(country) if country else None,
        "adopted_by": ((regime.get("adopted_by") or {}).get("data") or {}).get("title"),
        "thematic": regime.get("type") == 1,
        "url": SANCTIONS_MAP_PAGE.format(id=int(regime["id"])),
        "source": "eu-sanctions-map",
        "retrieved": retrieved,
    }


def fetch_regimes() -> list[dict]:
    resp = httpx.get(SANCTIONS_MAP_API, timeout=120, follow_redirects=True,
                     headers={"Accept": "application/json"})
    resp.raise_for_status()
    regimes = resp.json().get("data") or []
    if not regimes:
        raise RuntimeError("the Sanctions Map API listed no regimes")
    return regimes


def resolve_basic_acts(endpoint: str, regimes: list[dict]) -> dict[int, set[str]]:
    """regime_id -> CELEX of its basic acts, ELIs resolved in the mirror."""
    refs = {int(r["id"]): basic_act_refs(r) for r in regimes}
    elis = set().union(*(e for _, e in refs.values()))
    by_eli = {}
    if elis:
        by_eli = {row["eli"]: row["celex"] for row in sparql(endpoint, _ELI_QUERY.format(
            graph=MIRROR_GRAPH, values=_typed(elis, "anyURI")))}
    missing = sorted(elis - set(by_eli))
    if missing:
        logger.warning("ELIs not in the mirror: %s", ", ".join(missing))
    return {rid: celexes | {by_eli[e] for e in e_refs if e in by_eli}
            for rid, (celexes, e_refs) in refs.items()}


def linked_acts(endpoint: str, basics: set[str]) -> tuple[list[dict], list[dict]]:
    """The basic acts' own details, and every legal act (CELEX sector 3)
    CDM links to one of them, with the link."""
    if not basics:
        return [], []
    values = _typed(basics, "string")
    own = sparql(endpoint, _BASIC_QUERY.format(graph=MIRROR_GRAPH, values=values))
    relations = " ".join(f"cdm:{p}" for p in RELATIONS)
    linked = [row for row in sparql(endpoint, _LINKED_QUERY.format(
        graph=MIRROR_GRAPH, values=values, relations=relations))
        if row["celex"].startswith("3")]
    return own, linked


def write(driver, regime: dict, basics: set[str], own: list[dict],
          linked: list[dict]) -> int:
    """MERGE the regime, its country and basic acts, and the acts linked to
    them with CDM's link as the edge. Returns the number of linked acts."""
    with driver.session() as session:
        session.run(
            "MERGE (r:SanctionsRegime {regime_id: $p.regime_id}) SET r += $p "
            "WITH r OPTIONAL MATCH (c:Country {code: r.country}) "
            "FOREACH (_ IN CASE WHEN c IS NULL THEN [] ELSE [1] END | "
            "  MERGE (r)-[:CONCERNS]->(c))",
            p={**regime, "basic_acts": sorted(basics)})
        session.run(
            "MATCH (r:SanctionsRegime {regime_id: $rid}) "
            "UNWIND $acts AS act "
            "MERGE (a:LegalAct {celex: act.celex}) "
            "SET a += apoc.map.clean(act, [], [null]), a.source = 'cellar-mirror' "
            "MERGE (r)-[e:ESTABLISHED_BY]->(a) SET e.source = 'eu-sanctions-map'",
            rid=regime["regime_id"], acts=[_act_props(r) for r in own])
        for cdm_name, edge in RELATIONS.items():
            rows = [{"target": r["target"], "act": _act_props(r)}
                    for r in linked if r["relation"].endswith("#" + cdm_name)]
            if rows:
                session.run(
                    "UNWIND $rows AS row "
                    "MERGE (a:LegalAct {celex: row.act.celex}) "
                    "SET a += apoc.map.clean(row.act, [], [null]), "
                    "    a.source = 'cellar-mirror' "
                    "WITH a, row MATCH (b:LegalAct {celex: row.target}) "
                    f"MERGE (a)-[e:{edge}]->(b) SET e.source = 'cellar-mirror'",
                    rows=rows)
    return len({r["celex"] for r in linked})


def materialize_sanctions(endpoint: str, driver) -> dict:
    """Every regime of the Sanctions Map with its acts from the mirror."""
    with driver.session() as session:
        session.run("CREATE CONSTRAINT sanctions_regime_id IF NOT EXISTS "
                    "FOR (r:SanctionsRegime) REQUIRE r.regime_id IS UNIQUE")
    regimes = fetch_regimes()
    retrieved = date.today().isoformat()
    basic = resolve_basic_acts(endpoint, regimes)
    stats = {"regimes": 0, "without_acts": 0, "acts": 0}
    for regime in regimes:
        props = regime_props(regime, retrieved)
        basics = basic[props["regime_id"]]
        own, linked = linked_acts(endpoint, basics)
        stats["acts"] += write(driver, props, basics, own, linked)
        stats["regimes"] += 1
        if not own:
            stats["without_acts"] += 1
            logger.info("regime %s (%s): no basic act in the mirror",
                        props["regime_id"], props["title"])
    return stats


def main(argv=None) -> int:
    """CLI entry point."""
    del argv
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    endpoint = os.environ.get("VIRTUOSO_SPARQL_URL")
    if not endpoint:
        logger.error("VIRTUOSO_SPARQL_URL is required")
        return 1
    driver = GraphDatabase.driver(
        os.environ["NEO4J_URI"],
        auth=(os.environ.get("NEO4J_USER", "neo4j"), os.environ["NEO4J_PASSWORD"]))
    try:
        logger.info("sanctions: %s", materialize_sanctions(endpoint, driver))
    finally:
        driver.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
