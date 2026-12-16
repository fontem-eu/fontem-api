"""EuroVoc, the EU's thesaurus, as a file the data catalogue's search reads.

The catalogue search (src/catalogue_search) finds data by what a question is
about, not by the words a data set happens to use: "violence" has to find the
offences table, whose label says "Recorded offences by offence category". EuroVoc
is what makes that link without anyone typing it: "violence" is related to
"crime against individuals", whose narrower terms are "homicide", "sexual
offence" and "physical aggression". It is published by the Publications Office of
the EU, in the 24 official languages, under the Commission's reuse policy.

Read from the Publications Office's public SPARQL endpoint (CELLAR) and written
as ``src/data/eurovoc.json.gz``, committed like the other reference files. A new
EuroVoc release is a rerun:

    python -m src.etl.build_eurovoc
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import time
from datetime import date
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

ENDPOINT = "https://publications.europa.eu/webapi/rdf/sparql"
SCHEME = "http://eurovoc.europa.eu/100141"
PREFIX = "http://eurovoc.europa.eu/"
OUT = Path(__file__).resolve().parent.parent / "data" / "eurovoc.json.gz"
#: The EU's official languages, the ones EuroVoc is complete in.
LANGUAGES = ("bg", "cs", "da", "de", "el", "en", "es", "et", "fi", "fr", "ga", "hr", "hu", "it",
             "lt", "lv", "mt", "nl", "pl", "pt", "ro", "sk", "sl", "sv")
PAGE = 10_000
#: The relations kept, by their short name in the file.
RELATIONS = {"bt": "skos:broader", "nt": "skos:narrower", "rt": "skos:related"}

#: The endpoint answers at most 10,000 rows and will not page past them, so each
#: query asks for one language and the concepts whose number starts with one digit
#: (or "c_", the newer concepts), which stays under.
_SHARDS = (*"123456789", "c")
_LABELS = """PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
SELECT ?c ?l WHERE {{ ?c skos:inScheme <{scheme}> ; {prop} ?l .
  FILTER(lang(?l) = "{lang}" && STRSTARTS(STR(?c), "{prefix}{digit}")) }}"""
_LINKS = """PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
SELECT ?c ?o WHERE {{ ?c skos:inScheme <{scheme}> ; {prop} ?o . ?o skos:inScheme <{scheme}> .
  FILTER(STRSTARTS(STR(?c), "{prefix}{digit}")) }}"""
#: The concepts of domain 72, GEOGRAPHY: countries, regions and groups of
#: countries, each in a microthesaurus numbered 72xx ("7206 Europe").
_GEOGRAPHY = """PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
SELECT ?c WHERE {{ ?m a <{prefix}schema#MicroThesaurus> ; skos:prefLabel ?ml .
  FILTER(lang(?ml) = "en" && STRSTARTS(STR(?ml), "72"))
  ?c skos:inScheme ?m ; skos:inScheme <{scheme}> . }}"""


def _rows(client: httpx.Client, template: str, **params) -> list[dict]:
    """Every row of one query, retried on the endpoint's bad moments. A full
    page means rows were cut off, which is an error, not a result."""
    query = template.format(scheme=SCHEME, prefix=PREFIX, **params)
    for attempt in range(5):
        try:
            resp = client.get(ENDPOINT, params={"query": query,
                                                "format": "application/sparql-results+json"})
            resp.raise_for_status()
            rows = resp.json()["results"]["bindings"]
            break
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            logger.warning("eurovoc: %s failed (%s), retrying", params, exc)
            time.sleep(5 * (attempt + 1))
    else:
        raise RuntimeError(f"eurovoc: {params} failed five times")
    if len(rows) >= PAGE:
        raise RuntimeError(f"eurovoc: {params} hit the endpoint's row limit")
    logger.info("eurovoc: %s: %d rows", params, len(rows))
    return rows


def _id(uri: str) -> str:
    return uri.removeprefix(PREFIX)


def build(client: httpx.Client) -> dict:
    """The thesaurus: per concept its labels by language (preferred first), its
    broader, narrower and related concepts, and ``"geo": true`` on a place."""
    concepts: dict[str, dict] = {}
    for prop in ("skos:prefLabel", "skos:altLabel"):
        for lang in LANGUAGES:
            for row in (r for digit in _SHARDS
                        for r in _rows(client, _LABELS, prop=prop, lang=lang, digit=digit)):
                labels = concepts.setdefault(_id(row["c"]["value"]), {"l": {}})["l"]
                text = " ".join(row["l"]["value"].split())
                if text and text not in labels.setdefault(lang, []):
                    labels[lang].append(text)
    for short, prop in RELATIONS.items():
        for digit in _SHARDS:
            for row in _rows(client, _LINKS, prop=prop, digit=digit):
                concept = concepts.get(_id(row["c"]["value"]))
                if concept is not None:
                    concept.setdefault(short, []).append(_id(row["o"]["value"]))
    for row in _rows(client, _GEOGRAPHY):
        concept = concepts.get(_id(row["c"]["value"]))
        if concept is not None:
            concept["geo"] = True
    return {"source": "EuroVoc, Publications Office of the European Union",
            "url": ("https://op.europa.eu/en/web/eu-vocabularies/dataset/-/resource"
                    "?uri=http://publications.europa.eu/resource/dataset/eurovoc"),
            "licence": "Commission Decision 2011/833/EU on the reuse of Commission documents",
            "fetched": date.today().isoformat(), "concepts": concepts}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    with httpx.Client(timeout=180, headers={"User-Agent": "dargle-catalogue/1.0"}) as client:
        thesaurus = build(client)
    with gzip.open(args.out, "wt", encoding="utf-8") as out:
        json.dump(thesaurus, out, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    logger.info("eurovoc: %d concepts written to %s", len(thesaurus["concepts"]), args.out)


if __name__ == "__main__":
    main()
