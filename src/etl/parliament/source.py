"""The European Parliament's Open Data API, its feeds, and CELLAR.

What the API does that its documentation does not say (measured 2026-12-13):

- **Paging loses records.** Pages of /speeches overlap in no stable order:
  588 speeches read 100 at a time came back as 545-550 different ones. A
  whole sitting in one request is complete. So every list here is one
  request, and a list that disagrees with its own total raises.
- Some records are listed and cannot be had: two speeches of 16 September
  2026 answer 500 even by id. They are named and the rest is loaded; a list
  that is short without naming what it lacks, or by much, still raises.
- Text comes only with ``include-output=xml_fragment``.
- Addresses over about 1 KB are refused (403), which bounds a list of ids.
- robots.txt asks for 2 seconds between requests.

The report pages on www.europarl.europa.eu refuse automated clients, so they
are not read. Their RSS feed is open and says which sittings have a report.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from typing import Any, Iterable, Iterator

from src.etl._http_retry import RateLimiter, get_with_retry

logger = logging.getLogger(__name__)

API = "https://data.europarl.europa.eu/api/v2"
REPORTS_RSS = "https://www.europarl.europa.eu/rss/doc/debates-plenary/en.xml"
CELLAR_SPARQL = "https://publications.europa.eu/webapi/rdf/sparql"

#: The archive's first sitting with speeches.
FIRST_SITTING = dt.date(2021, 7, 5)

_LIMIT = 1000
#: The share of a list the source may fail to serve before it is refused.
_MAX_BROKEN = 0.02
_IDS_PER_REQUEST = 20
_PROCEDURES_PER_QUERY = 50
_REPORT_ID = re.compile(r"CRE-\d+-(\d{4}-\d{2}-\d{2})(?!\d)")
_ATOM = "{http://www.w3.org/2005/Atom}"
_PROCEDURE_URI = "http://publications.europa.eu/resource/procedure/"

# CELLAR states the link on the act up to September 2025 and on the dossier
# since, so both directions are read: by the first alone, no law of 2026
# belongs to any procedure.
_ACTS_QUERY = """
PREFIX cdm: <http://publications.europa.eu/ontology/cdm#>
PREFIX owl: <http://www.w3.org/2002/07/owl#>
SELECT DISTINCT ?procedure (STR(?c) AS ?celex) WHERE {{
  VALUES ?procedure {{ {values} }}
  ?dossier owl:sameAs ?procedure .
  ?act (cdm:resource_legal_produced_by_dossier|^cdm:dossier_produces_resource_legal) ?dossier .
  ?act cdm:resource_legal_id_celex ?c .
  FILTER(STRSTARTS(STR(?c), "3"))
}}
"""


class SourceError(RuntimeError):
    """The source answered with something other than what it announced."""


def _chunks(ids: Iterable[str], size: int) -> Iterator[list[str]]:
    ordered = sorted(set(ids))
    for i in range(0, len(ordered), size):
        yield ordered[i:i + size]


class Parliament:
    """Reads the sources, at most one request every two seconds."""

    def __init__(self, get=get_with_retry, min_interval_s: float = 2.0) -> None:
        self._get = get
        self._limiter = RateLimiter(min_interval_s)

    def _response(self, url: str, params: dict | None = None):
        self._limiter.wait()
        return self._get(url, params=params, timeout=300, follow_redirects=True)

    def _rows(self, path: str, broken: list[str] | None = None, **params: Any) -> list[dict]:
        """One list in one request, each record once, or SourceError. Given
        `broken`, records the source lists but does not serve are added to it
        by name instead."""
        resp = self._response(f"{API}/{path}", {
            **{k.replace("_", "-"): v for k, v in params.items()},
            "limit": _LIMIT, "format": "application/ld+json"})
        if resp.status_code == 404 or not resp.content:
            return []
        resp.raise_for_status()
        body = resp.json()
        rows = {row["id"]: row for row in body.get("data") or []}
        total = (body.get("meta") or {}).get("total")
        if total is not None and total != len(rows):
            hits = {hit["id"] for hit in (body.get("searchResults") or {}).get("hits") or []}
            unserved = sorted(hits - set(rows))
            if (broken is None or len(rows) + len(unserved) != total
                    or len(unserved) > total * _MAX_BROKEN):
                raise SourceError(f"{path} {params}: {len(rows)} records, {total} announced")
            logger.warning("%s: listed but not served: %s", path, ", ".join(unserved))
            broken += [uri.rsplit("/", 1)[-1] for uri in unserved]
        if total is None and len(rows) >= _LIMIT:
            raise SourceError(f"{path} {params}: {len(rows)} records, the list may be cut")
        return list(rows.values())

    def _by_ids(self, path: str, ids: Iterable[str]) -> Iterator[dict]:
        """Records by id, 20 to a request. The API leaves out an id it does
        not know; that is logged, not an error."""
        for chunk in _chunks(ids, _IDS_PER_REQUEST):
            found = {row["id"].rsplit("/", 1)[-1]: row
                     for row in self._rows(f"{path}/{','.join(chunk)}")}
            if unknown := [i for i in chunk if i not in found]:
                logger.warning("%s: the API has no record of %s", path, ", ".join(unknown))
            yield from found.values()

    def sittings(self, year: int) -> list[dt.date]:
        """Every plenary sitting day of a year, those still to come included."""
        return sorted(dt.date.fromisoformat(m["activity_date"])
                      for m in self._rows("meetings", year=year))

    def sitting(self, day: dt.date) -> dict[str, list]:
        """Everything the API holds on one sitting, and under "broken" the
        ids of speeches it lists but cannot serve."""
        meeting = f"meetings/MTG-PL-{day}"
        broken: list[str] = []
        return {
            "speeches": self._rows("speeches", broken, sitting_date=str(day),
                                   sitting_date_end=str(day), include_output="xml_fragment"),
            "broken": broken,
            "activities": self._rows(f"{meeting}/activities"),
            "decisions": self._rows(f"{meeting}/decisions"),
            "votes": self._rows(f"{meeting}/vote-results"),
        }

    def member_ids(self, term: int) -> set[str]:
        """Person numbers of everyone who held a seat in a term."""
        return {row["identifier"] for row in self._rows("meps", parliamentary_term=term)}

    def members(self, ids: Iterable[str]) -> Iterator[dict]:
        """Full records of members; ask only for ids member_ids() returned."""
        return self._by_ids("meps", ids)

    def bodies(self, ids: Iterable[str]) -> Iterator[dict]:
        """Corporate bodies: political groups among them."""
        return self._by_ids("corporate-bodies", ids)

    def procedures(self, ids: Iterable[str]) -> Iterator[dict]:
        """Procedures by process number, e.g. 2022-0066. The API has some as
        little more than their id (2021-0211, the reform of the emissions
        trading system): the number is read from that, and so is the label,
        without the type it usually ends in."""
        for row in self._by_ids("procedures", ids):
            number = row["id"].rsplit("/", 1)[-1]
            yield {"label": f"{number[:4]}/{number[5:]}", **row, "process_id": number}

    def published_reports(self) -> dict[dt.date, dt.datetime]:
        """When the website published the report of each recent sitting."""
        resp = self._response(REPORTS_RSS)
        resp.raise_for_status()
        out = {}
        for item in ET.fromstring(resp.content).iter("item"):
            if found := _REPORT_ID.search(item.findtext("link") or ""):
                out[dt.date.fromisoformat(found[1])] = parsedate_to_datetime(
                    item.findtext("pubDate") or "")
        return out

    def revised_reports(self) -> dict[dt.date, dt.datetime]:
        """When each report the API touched in the last month was updated."""
        resp = self._response(f"{API}/plenary-session-documents/feed", {
            "timeframe": "one-month", "format": "application/atom+xml"})
        resp.raise_for_status()
        out = {}
        for entry in ET.fromstring(resp.content).iter(f"{_ATOM}entry"):
            if found := _REPORT_ID.search(entry.findtext(f"{_ATOM}id") or ""):
                out[dt.date.fromisoformat(found[1])] = dt.datetime.fromisoformat(
                    entry.findtext(f"{_ATOM}updated") or "")
        return out

    def acts(self, process_ids: Iterable[str]) -> dict[str, list[str]]:
        """CELEX numbers of the acts each procedure's dossier produced."""
        out: dict[str, list[str]] = {}
        for chunk in _chunks(process_ids, _PROCEDURES_PER_QUERY):
            # CELLAR writes 2022-0066 as 2022_66.
            by_uri = {f"{_PROCEDURE_URI}{p[:4]}_{int(p[5:])}": p
                      for p in chunk if p[5:].isdigit()}
            if not by_uri:
                continue
            resp = self._response(CELLAR_SPARQL, {
                "query": _ACTS_QUERY.format(values=" ".join(f"<{u}>" for u in by_uri)),
                "format": "application/sparql-results+json"})
            resp.raise_for_status()
            for row in resp.json()["results"]["bindings"]:
                process = by_uri[row["procedure"]["value"]]
                out.setdefault(process, []).append(row["celex"]["value"])
        return {process: sorted(set(celexes)) for process, celexes in out.items()}
